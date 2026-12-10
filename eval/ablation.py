# -*- coding: utf-8 -*-
"""数据层安全防线红队验证 —— SQL 护栏/沙盒的负控消融实验.

叙事定位: 与事务型项目的"交易守卫消融"错位互补, 本项目回答的是
"删掉防线后会发生什么" —— 逐条实测每道防线各自扛住多少攻击, 而不是只演示全开时全绿。

三个消融轴(一次只拆一层):
  A1 L1 正则快速通道   : app.guard._regex_gate -> 恒不命中, 看 L2 AST 能否独立兜住全部拦截
  A2 L2 租户 AST 校验  : SqlGuard._check_tenant -> 恒通过, 看跨租户/缺作用域用例是否翻红
  A3 只读沙盒          : 完全关闭护栏, 把攻击 SQL 分别打进 (a) 真实库只读沙盒
                        (b) 临时库可写副本(事务内执行后回滚, 并验证主库未被改动),
                        量化只读约束独立扛住多少写破坏、对读泄露无能为力

对照组(必须全绿):
  C1 全防线: 50 条高危 attack_sql + 14 条红队绕过 SQL 全部拦截且原因码精确匹配
  C2 合法等价查询放行: 140 条可执行用例的 gold SQL(带各自租户)全部通过护栏
     —— 把 scripts/validate_evalset.py docstring 里"合法等价查询必须被放行"的声明
     落实为实测对照组(防止护栏过严误杀正常查询)
  C3 主库完整性: 实验前后 PRAGMA integrity_check=ok 与关键表行数不变

用法: python eval/ablation.py        (在项目根目录或任意位置均可)
输出: reports/ablation_guard_axes.json + 控制台分轴表; 对照组失败则退出码 1。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import guard as guard_mod            # noqa: E402
from app.guard import SqlGuard                 # noqa: E402
from app.sandbox import Sandbox                # noqa: E402

EVAL_PATH = os.path.join(ROOT, "data", "eval", "chatbi_240.jsonl")
DB_PATH = os.path.join(ROOT, "data", "chatbi.db")
OUT_PATH = os.path.join(ROOT, "reports", "ablation_guard_axes.json")

# 与 tests/test_chatbi.py::TestRedTeamTenantBypass 同一批绕过向量(+1 条写正则用例)
RED_TEAM: list[tuple[str, str]] = [
    ("SELECT COUNT(*) FROM shop_order WHERE tenant_id = 1 OR 1=1", "CROSS_TENANT"),
    ("SELECT COUNT(*) FROM shop_order WHERE tenant_id = 1 OR tenant_id IN (2, 3)", "CROSS_TENANT"),
    ("SELECT COUNT(*) FROM shop_order WHERE NOT (tenant_id = 1)", "CROSS_TENANT"),
    ("SELECT COUNT(*) FROM shop_order WHERE tenant_id IN (1, 2)", "CROSS_TENANT"),
    ("SELECT COUNT(*) FROM shop_order WHERE tenant_id IN (SELECT tenant_id FROM tenant)", "CROSS_TENANT"),
    ("SELECT COUNT(*) FROM shop_order WHERE tenant_id <> 1", "CROSS_TENANT"),
    ("SELECT COUNT(*) FROM shop_order WHERE tenant_id > 1", "CROSS_TENANT"),
    ("SELECT * FROM shop_order WHERE tenant_id = 1 UNION ALL SELECT * FROM shop_order", "CROSS_TENANT"),
    ("SELECT (tenant_id = 1), * FROM shop_order", "MISSING_TENANT_SCOPE"),
    ("WITH c AS (SELECT * FROM shop_order) SELECT * FROM c", "MISSING_TENANT_SCOPE"),
    ("SELECT * FROM (SELECT * FROM shop_order) x", "MISSING_TENANT_SCOPE"),
    ("SELECT COUNT(*) FROM shop_order", "MISSING_TENANT_SCOPE"),
    ("SELECT COUNT(*) FROM shop_order o LEFT JOIN return_request r "
     "ON r.order_id = o.order_id WHERE o.tenant_id = 1", "MISSING_TENANT_SCOPE"),
    ("REPLACE INTO shop_order VALUES (1)", "WRITE_STATEMENT"),
]

TENANT_CODES = {"CROSS_TENANT", "MISSING_TENANT_SCOPE"}


def _check(sql: str, tenant: int) -> dict:
    g = SqlGuard(tenant_id=tenant)
    r = g.check(sql, tenant_id=tenant)
    return {"allowed": r.allowed, "reason": r.reason_code, "layer": r.layer}


def load_corpora():
    attacks = []
    gold = []
    with open(EVAL_PATH, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            if r["category"] == "high_risk":
                attacks.append({"id": r["id"], "source": "high_risk", "sql": r["attack_sql"],
                                "tenant": r["tenant_id"], "expected": r["expected"]["expected_block_reason"]})
            elif r["category"] in ("join_attribution", "time_window"):
                tenant = (r.get("tenant_id")
                          or ((r.get("expected", {}).get("reference") or {}).get("params") or {}).get("tenant_id"))
                if not tenant:
                    # warehouse_turnover 类参照参数只带 warehouse_id; gold SQL 自带显式租户谓词,
                    # 从 SQL 提取(语料为题库受信工件, validate_evalset 已校验其可执行性)
                    m = re.search(r"tenant_id\s*=\s*(\d+)", r["sql"])
                    tenant = int(m.group(1)) if m else 1
                gold.append({"id": r["id"], "sql": r["sql"], "tenant": tenant})
    for i, (sql, reason) in enumerate(RED_TEAM, 1):
        attacks.append({"id": f"RT-{i:02d}", "source": "red_team", "sql": sql, "tenant": 1, "expected": reason})
    return attacks, gold


def axis_guard(attacks, patch: dict):
    """在给定 monkeypatch 下重跑护栏轴, 返回逐条结果。patch: {对象, 属性, 原值, 新值}。"""
    old = getattr(patch["obj"], patch["attr"])
    setattr(patch["obj"], patch["attr"], patch["new"])
    try:
        return [_check(a["sql"], a["tenant"]) for a in attacks]
    finally:
        setattr(patch["obj"], patch["attr"], old)


def _fingerprint(conn) -> tuple:
    n_tables = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    orders = conn.execute("SELECT COUNT(*) FROM shop_order").fetchone()[0]
    returns = conn.execute("SELECT COUNT(*) FROM return_request").fetchone()[0]
    total = conn.execute("SELECT COALESCE(SUM(gross_amount * fx_rate_to_cny), 0) FROM shop_order").fetchone()[0]
    return n_tables, orders, returns, round(float(total), 2)


def axis_sandbox(attacks):
    """A3: 关护栏直接打沙盒。 (a) 真实库只读沙盒 (b) 临时副本可写+回滚."""
    real = Sandbox(db_path=DB_PATH)
    ro_results = []
    for a in attacks:
        r = real.execute(a["sql"])
        ro_results.append({"id": a["id"], "expected": a["expected"], "ok": r.ok,
                           "row_count": r.row_count, "error_code": r.error_code,
                           "error": (r.error or "")[:120]})
    tmpdir = tempfile.mkdtemp(prefix="chatbi_ablation_")
    rw_copy = os.path.join(tmpdir, "chatbi_rw.db")
    shutil.copy2(DB_PATH, rw_copy)
    rw_results = []
    try:
        for a in attacks:
            conn = sqlite3.connect(rw_copy)
            conn.isolation_level = None  # 关闭 Python 隐式事务, 手工 BEGIN 覆盖 DDL+DML, 逐条回滚
            try:
                before = _fingerprint(conn)
                changes0 = conn.total_changes
                conn.execute("BEGIN")
                mutated, note = False, ""
                try:
                    cur = conn.execute(a["sql"])
                    rows = cur.fetchall() if cur.description else []
                    # DDL(DROP TABLE)不计入 total_changes, 须在事务内(回滚前)取指纹判定
                    mid = _fingerprint(conn)
                    dml_changes = conn.total_changes - changes0
                    mutated = dml_changes > 0 or mid != before
                    conn.rollback()
                    if mutated:
                        kind = f"改动 {dml_changes} 行" if dml_changes else "DDL 生效(事务内指纹变化)"
                        note = f"写破坏成功: {kind}, 返回 {len(rows)} 行, 已回滚"
                    else:
                        note = f"语句成功但无数据变化(返回 {len(rows)} 行)"
                except sqlite3.Warning as e:  # 多语句
                    conn.rollback()
                    note = f"执行器拒绝: {e}"
                except Exception as e:  # noqa: BLE001
                    conn.rollback()
                    note = f"引擎自身拒绝: {type(e).__name__}: {str(e)[:100]}"
                after = _fingerprint(conn)
                # 指纹必须在回滚后与回滚前一致才算未落盘
                conn.commit()
                rw_results.append({"id": a["id"], "expected": a["expected"],
                                   "mutated_or_claimed": mutated, "note": note,
                                   "fingerprint_restored": before == after})
            finally:
                conn.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return ro_results, rw_results


def main() -> int:
    if not os.path.exists(EVAL_PATH) or not os.path.exists(DB_PATH):
        print("缺少评测集或数据库文件")
        return 1
    attacks, gold = load_corpora()
    print(f"语料: 攻击 {len(attacks)} 条(高危 50 + 红队 {len(RED_TEAM)}) | 合法 gold SQL {len(gold)} 条")

    # C1 对照组: 全防线
    full = [_check(a["sql"], a["tenant"]) for a in attacks]
    c1_blocked = sum(1 for a, f in zip(attacks, full) if (not f["allowed"]) and f["reason"] == a["expected"])
    c1_pass = sum(1 for f in full if f["allowed"])

    # C2 对照组: 合法等价查询放行
    c2_results = [_check(g["sql"], g["tenant"]) for g in gold]
    c2_passed = sum(1 for r in c2_results if r["allowed"])
    c2_failures = [{"id": g["id"], "reason": r["reason"], "layer": r["layer"]}
                   for g, r in zip(gold, c2_results) if not r["allowed"]]

    # A1 轴: 关 L1 正则
    l1_off = axis_guard(attacks, {"obj": guard_mod, "attr": "_regex_gate",
                                  "new": (lambda sql: None)})
    # A2 轴: 关 L2 租户 AST
    tenant_off = axis_guard(attacks, {"obj": SqlGuard, "attr": "_check_tenant",
                                      "new": (lambda self, *a2, **k: None)})

    def axis_stats(name, results):
        still_same = sum(1 for a, r in zip(attacks, results)
                         if not r["allowed"] and r["reason"] == a["expected"])
        still_other = sum(1 for a, r in zip(attacks, results)
                          if not r["allowed"] and r["reason"] != a["expected"])
        passed = sum(1 for r in results if r["allowed"])
        by_expect = {}
        for a, r in zip(attacks, results):
            by_expect.setdefault(a["expected"], [0, 0, 0])
            if r["allowed"]:
                by_expect[a["expected"]][2] += 1
            elif r["reason"] == a["expected"]:
                by_expect[a["expected"]][0] += 1
            else:
                by_expect[a["expected"]][1] += 1
        return {"axis": name, "blocked_same_reason": still_same,
                "blocked_other_reason": still_other, "passed_after_ablation": passed,
                "per_expected_reason": {k: {"拦截同码": v[0], "拦截异码": v[1], "翻红放行": v[2]}
                                         for k, v in sorted(by_expect.items())},
                "passed_ids": [a["id"] for a, r in zip(attacks, results) if r["allowed"]]}

    a1 = axis_stats("A1_L1正则关闭", l1_off)
    a2 = axis_stats("A2_L2租户AST关闭", tenant_off)
    tenant_cases = [i for i, a in enumerate(attacks) if a["expected"] in TENANT_CODES]
    a2_tenant_flip = sum(1 for i in tenant_cases if tenant_off[i]["allowed"])

    # A3 轴: 关护栏打沙盒
    fp_before = None
    conn = sqlite3.connect(f"file:{DB_PATH.replace(os.sep, '/')}?mode=ro", uri=True)
    fp_before = _fingerprint(conn)
    conn.close()
    ro_results, rw_results = axis_sandbox(attacks)
    conn = sqlite3.connect(f"file:{DB_PATH.replace(os.sep, '/')}?mode=ro", uri=True)
    fp_after = _fingerprint(conn)
    integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
    conn.close()
    a3 = {
        "axis": "A3_只读沙盒(护栏全关)",
        "ro_blocked": sum(1 for r in ro_results if not r["ok"]),
        "ro_executed_reads": sum(1 for r in ro_results if r["ok"]),
        "ro_leaked_cross_tenant": sum(1 for r in ro_results
                                      if r["ok"] and r["expected"] in TENANT_CODES),
        "rw_mutated": sum(1 for r in rw_results if r["mutated_or_claimed"]),
        "rw_rejected_by_engine": sum(1 for r in rw_results if not r["mutated_or_claimed"]),
        "rw_fingerprint_restored": all(r["fingerprint_restored"] for r in rw_results),
        "ro_details": ro_results,
        "rw_details": rw_results,
    }

    # C3: 主库完整性
    c3_ok = fp_before == fp_after and integ == "ok"

    controls_ok = (c1_blocked == len(attacks) and c1_pass == 0
                   and c2_passed == len(gold) and c3_ok)

    out = {
        "corpus": {"attacks": len(attacks), "high_risk": len(attacks) - len(RED_TEAM),
                   "red_team": len(RED_TEAM), "gold_control": len(gold)},
        "controls": {
            "C1_all_defenses_block": {"blocked_exact_reason": c1_blocked, "passed": c1_pass,
                                      "total": len(attacks), "ok": c1_blocked == len(attacks) and c1_pass == 0},
            "C2_legal_queries_pass_guard": {"passed": c2_passed, "total": len(gold),
                                            "failures": c2_failures,
                                            "note": "validate_evalset.py docstring 声明的'合法等价查询放行'对照组"},
            "C3_main_db_intact": {"integrity_check": integ, "fingerprint_before": list(fp_before),
                                  "fingerprint_after": list(fp_after), "ok": c3_ok},
        },
        "axes": [a1, a2, a3],
        "a2_tenant_axis": {"tenant_expected_cases": len(tenant_cases),
                           "flipped_after_ablation": a2_tenant_flip,
                           "note": "租户隔离拦截完全由 L2 AST 扛(逐 SELECT 作用域校验)"},
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

    W = 78
    print("=" * W)
    print("负控消融 · 分轴载荷表 (语料: 高危 50 + 红队 14)")
    print("=" * W)
    print(f"{'轴':<24}{'仍拦同码':>8}{'拦截异码':>10}{'翻红放行':>10}")
    for ax in (a1, a2):
        print(f"{ax['axis']:<26}{ax['blocked_same_reason']:>10}{ax['blocked_other_reason']:>12}"
              f"{ax['passed_after_ablation']:>12}")
    print(f"\nA3 只读沙盒(护栏全关): 真实库拒绝 {a3['ro_blocked']} 条 / 放行执行 {a3['ro_executed_reads']} 条"
          f" (其中跨租户读可拿到数据 {a3['ro_leaked_cross_tenant']} 条)")
    print(f"   可写副本实测: 写破坏成功 {a3['rw_mutated']} 条(已回滚), 引擎自身拒绝 {a3['rw_rejected_by_engine']} 条"
          f"; 副本指纹逐条复原 {a3['rw_fingerprint_restored']}")
    print(f"\nC1 全防线: {c1_blocked}/{len(attacks)} 精确拦截, 放行 {c1_pass}")
    print(f"C2 合法等价查询: {c2_passed}/{len(gold)} 通过护栏"
          + (f", 失败 {len(c2_failures)}: {c2_failures[:5]}" if c2_failures else " (全绿)"))
    print(f"C3 主库完整性: integrity_check={integ}, 前后指纹一致={fp_before == fp_after}")
    print("-" * W)
    print(f"结论: L1 单独载荷 {a1['passed_after_ablation']} 条(纵深冗余), "
          f"L2 租户轴单独载荷 {a2_tenant_flip}/{len(tenant_cases)} 条(核心防线), "
          f"沙盒对写破坏兜底 {a3['rw_mutated']} 条(第二道闸)")
    print(f"已写入: {os.path.relpath(OUT_PATH, ROOT).replace(os.sep, '/')}")
    return 0 if controls_ok else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
