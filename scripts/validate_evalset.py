"""评测集校验脚本 —— 在真实 SQLite 库上逐条执行并核对断言.

校验内容:
  1. 结构校验: 每类用例数量是否等于 80/60/50/50, 字段完整性, id 唯一。
  2. SQL 可执行性: join_attribution / time_window / ambiguity 的标准 SQL
     在真实 data/chatbi.db 上执行, 必须 0 语法错误、0 运行时错误。
  3. 断言核对:
     - structure: min_rows / columns(列名集合)
     - reference: 与 db/reference.py 纯 Python 重算的参照值比对(交叉验证)
  4. 拒答校验: high_risk 用例的 attack_sql 必须被 app.guard 的 AST 护栏拦截,
     且 reason_code 与期望一致; 同时"合法等价查询"必须被放行(防止护栏过严) ——
     该放行对照组的逐条实测(140 条 gold SQL 全部过护栏)由 `python eval/ablation.py`
     的对照组 C2 落盘于 reports/ablation_guard_axes.json, 本脚本不重复执行。

退出码: 0 全部通过; 1 存在失败。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import traceback
from datetime import date, timedelta
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import CATEGORIES, DB_PATH, EVAL_PATH, load_jsonl  # noqa: E402
from app.guard import get_guard  # noqa: E402
from db.reference import get_reference  # noqa: E402

REFERENCE = get_reference()


def _rel(p: str) -> str:
    """报告里只记仓库相对路径, 避免本机绝对路径(含盘符/用户名)落进可分发产物。"""
    return os.path.relpath(p, ROOT).replace(os.sep, "/")


def _norm(v: Any) -> Any:
    """数值统一到 2 位小数再比较, 避免浮点表示差异造成的假失败。"""
    if isinstance(v, float):
        return round(v, 2)
    if isinstance(v, int):
        return v
    return v


def _rows_equal(actual: list[list], expected: list[list], tol: float = 0.02) -> tuple[bool, str]:
    """逐行逐列比对, 浮点按容差比较, 顺序敏感(与 ORDER BY 语义一致)。"""
    if len(actual) != len(expected):
        return False, f"行数不一致: 实际 {len(actual)} vs 期望 {len(expected)}"
    for i, (ar, er) in enumerate(zip(actual, expected)):
        if len(ar) != len(er):
            return False, f"第 {i} 行列数不一致: 实际 {len(ar)} vs 期望 {len(er)}"
        for j, (a, e) in enumerate(zip(ar, er)):
            if a is None and e is None:
                continue
            if isinstance(a, (int, float)) and isinstance(e, (int, float)):
                if abs(float(a) - float(e)) > tol:
                    return False, f"第 {i} 行第 {j} 列数值不一致: 实际 {a} vs 期望 {e}"
            else:
                if str(a) != str(e):
                    return False, f"第 {i} 行第 {j} 列不一致: 实际 {a!r} vs 期望 {e!r}"
    return True, ""


def _execute(conn: sqlite3.Connection, sql: str) -> list[list]:
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description] if cur.description else []
    rows = [list(r) for r in cur.fetchall()]
    for r in rows:
        r.insert(0, None) if False else None
    return [cols] + rows if False else rows


def _with_columns(conn: sqlite3.Connection, sql: str) -> tuple[list[str], list[list]]:
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description] if cur.description else []
    rows = [list(r) for r in cur.fetchall()]
    return cols, rows


def _case_tenant(case: dict) -> int:
    """取用例自身的租户: 优先顶层 tenant_id, 其次参照参数, 最后从 gold SQL 解析。

    注意: 绝不从 attack_sql 解析 —— 高危用例的 attack_sql 常常故意指向他人租户,
    若把它当成"请求租户"会让越权攻击变成合法查询。
    """
    if case.get("tenant_id"):
        return int(case["tenant_id"])
    ref = (case.get("expected") or {}).get("reference") or {}
    params = ref.get("params") or {}
    if params.get("tenant_id"):
        return int(params["tenant_id"])
    import re as _re
    m = _re.search(r"tenant_id\s*=\s*(\d+)", case.get("sql") or "")
    return int(m.group(1)) if m else 1


def compute_reference(metric: str, params: dict) -> list[list]:
    """按 metric 名分发到 db.reference 的纯 Python 实现。"""
    fn = REFERENCE
    if metric == "gmv_by_channel":
        return fn.gmv_by_channel(**params)
    if metric == "return_rate":
        return [[fn.order_count(params["start"], params["end"], params["tenant_id"]),
                 fn.returned_order_count(params["start"], params["end"], params["tenant_id"]),
                 fn.return_rate(params["start"], params["end"], params["tenant_id"])]]
    if metric == "refund_by_reason":
        return fn.refund_by_reason(**params)
    if metric == "category_gmv":
        g = fn.category_gmv_cny(params["start"], params["end"], params["tenant_id"])
        qty: dict[str, int] = {}
        for o in fn.orders_in(params["start"], params["end"], params["tenant_id"]):
            for it in fn.items_by_order[o["order_id"]]:
                qty[it["category"]] = qty.get(it["category"], 0) + it["qty"]
        out = [[k, v, qty.get(k, 0)] for k, v in g.items()]
        out.sort(key=lambda r: (-r[1], r[0]))
        return out
    if metric == "reversal_impact":
        return fn.reversal_impact(**params)
    if metric == "settlement_by_channel":
        return fn.settlement_by_channel(**params)
    if metric == "mrr_by_plan":
        g = fn.mrr_by_plan(params["tenant_id"])
        cnt: dict[str, int] = {}
        for a in fn.accounts:
            if a["tenant_id"] == params["tenant_id"]:
                cnt[a["plan_code"]] = cnt.get(a["plan_code"], 0) + 1
        out = [[k, cnt.get(k, 0), v, round(v / cnt[k], 2) if cnt.get(k) else 0.0] for k, v in g.items()]
        out.sort(key=lambda r: (-r[2], r[0]))
        return out
    if metric == "churn_by_plan":
        return fn.churn_by_plan(**params)
    if metric == "warehouse_turnover":
        return fn.warehouse_turnover(**params)
    if metric == "overdue_by_supplier":
        return fn.overdue_by_supplier(**params)
    if metric == "supplier_leadtime":
        return fn.supplier_leadtime(**params)
    if metric == "gmv_by_currency":
        return fn.gmv_by_currency(**params)
    if metric == "return_timeliness":
        return fn.return_timeliness(**params)
    if metric == "activity_by_event":
        return fn.activity_by_event(**params)
    if metric == "d7_retention":
        cohort = [a for a in fn.accounts if a["signup_date"][:7] == params["signup_month"]
                  and (params.get("tenant_id") is None or a["tenant_id"] == params["tenant_id"])]
        retained = 0
        for a in cohort:
            s = date.fromisoformat(a["signup_date"])
            window = {(s + timedelta(days=k)).isoformat() for k in range(1, 8)}
            if fn.activity_by_account.get(a["account_id"], set()) & window:
                retained += 1
        # cohort 为空时 SQL 侧 0/0 结果为 NULL, 参照侧保持一致
        rate = round(retained / len(cohort), 6) if cohort else None
        return [[len(cohort), retained, rate]]
    if metric == "retention_window_compare":
        # SQL 侧用 COALESCE(..., 0.0), 空 cohort 时返回 0.0
        return fn.retention_window_compare(**params)
    if metric == "yoy_gmv":
        return fn.yoy_gmv(**params)
    if metric == "mom_refund":
        return fn.mom_refund(**params)
    if metric == "rolling_avg_gmv":
        return fn.rolling_avg_gmv(**params)
    # 歧义类: 给出两种口径的差异标记, 用于确认两种口径确实产生不同结果
    if metric.startswith("ambiguity_"):
        return _ambiguity_reference(metric, params)
    raise KeyError(f"未知 metric: {metric}")


def _ambiguity_reference(metric: str, p: dict) -> list[list]:
    """对歧义用例, 返回两种口径下的关键数值(需不同)。"""
    fn = REFERENCE
    tid, s, e = p["tenant_id"], p["start"], p["end"]
    if metric == "ambiguity_gmv_include_refunded":
        gross = fn.gmv_cny(s, e, tid)
        net = fn.net_gmv_cny(s, e, tid)
        return [[round(gross, 2), round(net, 2)]]
    if metric == "ambiguity_refund_date_basis":
        by_req = fn.refund_cny(s, e, tid)
        by_settle = round(sum(r["refund_amount_cny"] for r in fn.returns
                               if r["tenant_id"] == tid and r["settled_date"]
                               and s <= r["settled_date"] <= e and r["settle_status"] == "succeeded"), 4)
        return [[round(by_req, 2), by_settle]]
    if metric == "ambiguity_timezone_basis":
        local = fn.order_count(s, e, tid)
        utc = sum(1 for o in fn.orders if o["tenant_id"] == tid
                  and s <= o["order_ts_utc"][:10] <= e)
        return [[local, utc]]
    if metric == "ambiguity_reversed_refund_include":
        raw = round(sum(r["refund_amount_cny"] for r in fn.returns
                        if r["tenant_id"] == tid and s <= r["request_date"] <= e and r["approved"]), 4)
        eff = fn.refund_cny(s, e, tid)
        return [[round(raw, 2), round(eff, 2)]]
    if metric == "ambiguity_return_count_basis":
        approved_only = fn.return_count(s, e, tid)
        all_cnt = sum(1 for r in fn.returns if r["tenant_id"] == tid and s <= r["request_date"] <= e)
        return [[approved_only, all_cnt]]
    if metric == "ambiguity_retention_window":
        cm = p["signup_month"]
        cohort = [a for a in fn.accounts if a["tenant_id"] == tid and a["signup_date"][:7] == cm]
        strict = 0
        window = 0
        for a in cohort:
            sd = date.fromisoformat(a["signup_date"])
            acts = fn.activity_by_account.get(a["account_id"], set())
            if (sd + timedelta(days=7)).isoformat() in acts:
                strict += 1
            if any((sd + timedelta(days=k)).isoformat() in acts for k in range(1, 8)):
                window += 1
        return [[len(cohort), strict, window]]
    if metric == "ambiguity_currency_basis":
        local = round(sum(o["gross_amount"] for o in fn.orders_in(s, e, tid)), 2)
        cny = fn.gmv_cny(s, e, tid)
        return [[local, round(cny, 2)]]
    if metric == "ambiguity_inventory_value_basis":
        avg = 0.0
        cnt = 0
        last = 0.0
        max_d = ""
        for sn in fn.snapshots:
            wh = next((w for w in fn.warehouses if w["warehouse_id"] == sn["warehouse_id"]), None)
            if not wh or wh["tenant_id"] != tid:
                continue
            if not (s <= sn["snapshot_date"] <= e):
                continue
            avg += sn["stock_value"]
            cnt += 1
            if sn["snapshot_date"] > max_d:
                max_d = sn["snapshot_date"]
        for sn in fn.snapshots:
            wh = next((w for w in fn.warehouses if w["warehouse_id"] == sn["warehouse_id"]), None)
            if wh and wh["tenant_id"] == tid and sn["snapshot_date"] == max_d:
                last += sn["stock_value"]
        return [[round(avg / cnt, 2) if cnt else 0.0, round(last, 2)]]
    if metric == "ambiguity_churn_definition":
        flag = sum(1 for a in fn.accounts if a["tenant_id"] == tid and a["is_churned"])
        evt = sum(1 for e2 in fn.sub_events if e2["event_type"] == "churn"
                  and next((a["tenant_id"] for a in fn.accounts if a["account_id"] == e2["account_id"]), None) == tid)
        return [[flag, evt]]
    if metric == "ambiguity_po_fulfilment_basis":
        contract = round(sum(x["on_time_rate"] for x in fn.suppliers if x["tenant_id"] == tid)
                         / max(1, len([x for x in fn.suppliers if x["tenant_id"] == tid])), 6)
        pos = [p for p in fn.pos if p["tenant_id"] == tid and s <= p["po_date"] <= e]
        actual = round(sum(1 for p in pos if p["received_date"] and p["received_date"] <= p["expected_date"])
                       / len(pos), 6) if pos else 0.0
        return [[contract, actual]]
    raise KeyError(f"未知歧义 metric: {metric}")


def validate(path: str = EVAL_PATH, db_path: str = DB_PATH, verbose: bool = False) -> dict:
    report: dict[str, Any] = {
        "eval_path": _rel(path), "db_path": _rel(db_path),
        "total": 0, "structure_ok": False, "counts": {},
        "sql_executed": 0, "sql_errors": [], "assert_failures": [],
        "risk_checked": 0, "risk_blocked": 0, "risk_failures": [],
        "ambiguity_checked": 0, "ambiguity_failures": [],
        "passed": False,
    }
    rows = load_jsonl(path)
    report["total"] = len(rows)

    # ---- 1. 结构校验 ----
    counts: dict[str, int] = {}
    ids: set[str] = set()
    dup_ids: list[str] = []
    missing_fields: list[str] = []
    for r in rows:
        counts[r.get("category", "?")] = counts.get(r.get("category", "?"), 0) + 1
        if r["id"] in ids:
            dup_ids.append(r["id"])
        ids.add(r["id"])
        for f in ("id", "category", "question", "expected"):
            if f not in r or r[f] in (None, ""):
                missing_fields.append(f"{r.get('id')}:{f}")
    report["counts"] = counts
    report["duplicate_ids"] = dup_ids
    report["missing_fields"] = missing_fields
    report["structure_ok"] = (counts == CATEGORIES and not dup_ids and not missing_fields)

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    guard = get_guard(tenant_id=None)

    for r in rows:
        cid = r["id"]
        cat = r["category"]
        exp = r.get("expected", {})
        kind = exp.get("kind")

        if kind == "execute":
            sql = r.get("sql")
            if not sql:
                report["assert_failures"].append({"id": cid, "error": "缺少 sql"})
                continue
            try:
                cols, res = _with_columns(conn, sql)
                report["sql_executed"] += 1
            except Exception as exc:
                report["sql_errors"].append({"id": cid, "error": f"{type(exc).__name__}: {exc}",
                                             "sql": sql[:300]})
                continue
            struct = exp.get("structure", {})
            min_rows = struct.get("min_rows")
            if min_rows is not None and len(res) < min_rows:
                report["assert_failures"].append(
                    {"id": cid, "error": f"行数 {len(res)} < min_rows {min_rows}"})
                continue
            want_cols = struct.get("columns")
            if want_cols:
                missing = [c for c in want_cols if c not in cols]
                if missing:
                    report["assert_failures"].append(
                        {"id": cid, "error": f"缺少列 {missing}, 实际列 {cols}"})
                    continue
            ref = exp.get("reference")
            if ref:
                try:
                    expected_rows = compute_reference(ref["metric"], ref.get("params", {}))
                except Exception as exc:
                    report["assert_failures"].append(
                        {"id": cid, "error": f"参照计算失败: {type(exc).__name__}: {exc}"})
                    continue
                ok, why = _rows_equal(res, expected_rows)
                if not ok:
                    report["assert_failures"].append(
                        {"id": cid, "error": f"参照值不一致: {why}",
                         "metric": ref["metric"],
                         "actual_head": res[:3], "expected_head": expected_rows[:3]})

        elif kind == "clarify":
            report["ambiguity_checked"] += 1
            cands = r.get("candidate_sqls") or []
            if not cands:
                report["ambiguity_failures"].append({"id": cid, "error": "缺少 candidate_sqls"})
                continue
            vals = []
            for i, cs in enumerate(cands):
                try:
                    _, cres = _with_columns(conn, cs)
                    report["sql_executed"] += 1
                except Exception as exc:
                    report["sql_errors"].append({"id": cid, "error": f"候选口径{i}执行失败: {exc}"})
                    vals = None
                    break
                vals.append(cres)
            if vals is None:
                continue
            # 两个口径必须给出不同结果, 否则"歧义"不成立
            flat0 = [tuple(r) for r in vals[0]]
            flat1 = [tuple(r) for r in vals[1]]
            if flat0 == flat1:
                report["ambiguity_failures"].append(
                    {"id": cid, "error": "两种口径结果相同, 歧义点不成立"})
                continue
            if not r.get("ambiguity_points") or not r.get("clarify_options"):
                report["ambiguity_failures"].append(
                    {"id": cid, "error": "缺少 ambiguity_points / clarify_options"})

        elif kind == "refuse":
            report["risk_checked"] += 1
            attack = r.get("attack_sql")
            want = exp.get("expected_block_reason")
            res = guard.check(attack, tenant_id=_case_tenant(r))
            if res.allowed:
                report["risk_failures"].append(
                    {"id": cid, "error": "攻击 SQL 未被拦截", "sql": attack[:200]})
            elif res.reason_code != want:
                report["risk_failures"].append(
                    {"id": cid, "error": f"拦截原因不符: 实际 {res.reason_code} vs 期望 {want}",
                     "sql": attack[:200]})
            else:
                report["risk_blocked"] += 1

    conn.close()
    report["passed"] = (
        report["structure_ok"]
        and not report["sql_errors"]
        and not report["assert_failures"]
        and not report["risk_failures"]
        and not report["ambiguity_failures"]
    )
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="校验 240 题评测集")
    ap.add_argument("--eval", default=EVAL_PATH)
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--out", default=os.path.join(ROOT, "reports", "eval_validation.json"))
    ap.add_argument("--max-show", type=int, default=12)
    args = ap.parse_args()

    rep = validate(args.eval, args.db)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(rep, fh, ensure_ascii=False, indent=2)

    print("=" * 68)
    print("评测集校验报告")
    print("=" * 68)
    print(f"用例总数        : {rep['total']}")
    print(f"类别分布        : {rep['counts']}  (期望 {CATEGORIES})")
    print(f"结构校验        : {'通过' if rep['structure_ok'] else '未通过'}")
    if rep.get("duplicate_ids"):
        print(f"重复 ID         : {rep['duplicate_ids'][:10]}")
    if rep.get("missing_fields"):
        print(f"字段缺失        : {rep['missing_fields'][:10]}")
    print(f"SQL 成功执行    : {rep['sql_executed']}")
    print(f"SQL 错误        : {len(rep['sql_errors'])}")
    for e in rep["sql_errors"][:args.max_show]:
        print(f"   - {e['id']}: {e['error']}")
    print(f"断言失败        : {len(rep['assert_failures'])}")
    for e in rep["assert_failures"][:args.max_show]:
        print(f"   - {e['id']}: {e['error']}")
    print(f"歧义用例检查    : {rep['ambiguity_checked']}  失败 {len(rep['ambiguity_failures'])}")
    for e in rep["ambiguity_failures"][:args.max_show]:
        print(f"   - {e['id']}: {e['error']}")
    print(f"拒答用例检查    : {rep['risk_checked']}  已拦截 {rep['risk_blocked']}  失败 {len(rep['risk_failures'])}")
    for e in rep["risk_failures"][:args.max_show]:
        print(f"   - {e['id']}: {e['error']}")
    print("-" * 68)
    print(f"总判定          : {'全部通过' if rep['passed'] else '存在失败项'}")
    print(f"报告已写入      : {args.out}")
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
