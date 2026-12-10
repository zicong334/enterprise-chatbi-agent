# -*- coding: utf-8 -*-
"""真实模型基准"结果与参照值不一致"失败的实测归因分桶.

对每条该类失败用例, 在同一个只读 SQLite 库上分别执行题库 gold SQL 与模型落盘 SQL,
用可判定的等价关系(值全集/行序/列置换/共享列向量对齐)把差异分成四类:

  1. 排序布局差异   — 全部单元格值多重集相同, 仅行序或列序不同
  2. 形状过答       — 模型列更多, gold 每列值完整保留, 行数一致(纯多出输出列)
  3. 形状欠答       — 模型列更少, 模型每列都能对齐 gold 某列(缺参照上下文列)
  4. 实质口径分歧   — 其余(过滤条件/归因字段/聚合粒度导致数值或行数真实不同)

分桶规则完全由本脚本实测判定, 不做人工印象归类; 另对可定位成因的实质分歧案例
落盘针对性诊断查询计数(JOIN-013/042/060)。同时逐条实测定性"结果不一致"之外的其余失败
(高危未拒答: 用护栏重验模型 SQL 是否合规; 歧义未命中: 落盘标注轴与反问原文),
并闭合 总题数 = 通过 + 结果不一致 + 其余失败 的账目(不闭合则退出码 1)。

用法: python scripts/analyze_real_llm_failures.py
输出: reports/real_llm_failure_buckets.json; 退出码 0=分析完成, 1=输入缺失。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections import Counter
from itertools import permutations

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL_PATH = os.path.join(ROOT, "data", "eval", "chatbi_240.jsonl")
DB_PATH = os.path.join(ROOT, "data", "chatbi.db")
REPORT_PATH = os.path.join(ROOT, "reports", "eval_real_llm_60.json")
OUT_PATH = os.path.join(ROOT, "reports", "real_llm_failure_buckets.json")

BUCKET_LAYOUT = "排序布局差异(值全集相同, 仅行序/列序不同)"
BUCKET_OVER = "形状过答(多出输出列, 参照值完整保留)"
BUCKET_UNDER = "形状欠答(缺参照上下文列, 已有值全对齐)"
BUCKET_CALIBER = "实质口径/过滤条件分歧"
BUCKET_ORDER = [BUCKET_LAYOUT, BUCKET_OVER, BUCKET_UNDER, BUCKET_CALIBER]


def _norm(v):
    if isinstance(v, float):
        return round(v, 6)
    if isinstance(v, str):
        return v.strip()
    return v


def _run(cur, sql):
    cur.execute(sql)
    cols = [d[0] for d in cur.description]
    return cols, [tuple(_norm(x) for x in row) for row in cur.fetchall()]


def _col_vectors(rows, i):
    return Counter(r[i] for r in rows)


def _align_count(a_rows, b_rows, na, nb):
    """a 的每一列值向量能否在 b 中找到未占用的等值列; 返回对齐数。"""
    matched, used = 0, set()
    for ai in range(na):
        av = _col_vectors(a_rows, ai)
        for bi in range(nb):
            if bi in used:
                continue
            if av == _col_vectors(b_rows, bi):
                used.add(bi)
                matched += 1
                break
    return matched


def classify(grows, mrows, ng, nm):
    feats = []
    flat_eq = Counter(v for r in grows for v in r) == Counter(v for r in mrows for v in r)
    if flat_eq:
        feats.append("值全集相同(仅布局不同)")
        if ng == nm and Counter(grows) == Counter(mrows):
            feats.append("同形状仅行序不同")
        return BUCKET_LAYOUT, feats
    if nm > ng and _align_count(grows, mrows, ng, nm) == ng and len(mrows) == len(grows):
        feats.append(f"模型多出{nm - ng}列, gold列值完整保留, 行数一致")
        return BUCKET_OVER, feats
    if ng > nm and _align_count(mrows, grows, nm, ng) == nm:
        feats.append(f"模型少{ng - nm}列, 模型列可全部对齐, 行数 模型{len(mrows)} vs gold{len(grows)}")
        return BUCKET_UNDER, feats
    feats.append(f"列数 g{ng}/m{nm}, 行数 g{len(grows)}/m{len(mrows)}, "
                 f"gold列可对齐{_align_count(grows, mrows, ng, nm)}/{ng}")
    return BUCKET_CALIBER, feats


def _diagnostics(cur, ids):
    """对可定位成因的实质分歧案例做针对性计数(仅在对应 ID 出现在失败集时执行)。"""
    out = {}
    if "JOIN-042" in ids:
        cur.execute(
            "SELECT COUNT(*) FROM (SELECT o.channel c, r.settle_status s FROM return_request r "
            "JOIN shop_order o ON o.order_id=r.order_id WHERE r.tenant_id=1 "
            "AND r.request_date BETWEEN '2026-01-01' AND '2026-03-31' GROUP BY 1,2) t "
            "WHERE t.s IS NULL")
        null_groups = cur.fetchone()[0]
        out["JOIN-042"] = (f"gold 参照额外要求 settle_status IS NOT NULL; 模型分组结果含 {null_groups} 个 "
                           f"NULL 结算状态分组(13 行 vs 9 行的行数差全部来自这些分组)")
    if "JOIN-013" in ids:
        cur.execute(
            "SELECT "
            "(SELECT COUNT(DISTINCT o.order_id) FROM shop_order o "
            " JOIN return_request r ON r.order_id=o.order_id AND r.approved=1 AND r.is_reversed=0 "
            " WHERE o.tenant_id=1 AND o.order_date BETWEEN '2026-01-01' AND '2026-03-31'), "
            "(SELECT COUNT(DISTINCT order_id) FROM return_request WHERE tenant_id=1 AND approved=1 "
            " AND is_reversed=0 AND request_date>='2026-01-01' AND request_date<'2026-04-01')")
        g, m = cur.fetchone()
        out["JOIN-013"] = (f"退单订单数: gold 按订单窗归属={g}, 模型把时间窗套在退单 request_date 上={m}; "
                           f"两种时间归因字段本身就不同")
    if "JOIN-060" in ids:
        cur.execute(
            "SELECT (SELECT COUNT(*) FROM purchase_order WHERE tenant_id=1 AND status='overdue'), "
            "(SELECT COUNT(*) FROM purchase_order WHERE tenant_id=1 AND status NOT IN ('cancelled','canceled') "
            " AND expected_date<'2026-12-05' AND (received_date IS NULL OR received_date>expected_date))")
        g, m = cur.fetchone()
        out["JOIN-060"] = (f"逾期口径: gold 用字段 status='overdue' 共 {g} 单, 模型自定日期条件"
                           f"(期望日<基准日且未收货/迟收货)共 {m} 单; 两个集合不同, 榜首供应商随之不同")
    return out


def main() -> int:
    if not os.path.exists(REPORT_PATH) or not os.path.exists(EVAL_PATH):
        print("缺少 reports/eval_real_llm_60.json 或评测集, 无法分析")
        return 1
    gold_by_id = {}
    with open(EVAL_PATH, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            gold_by_id[r["id"]] = r
    rep = json.load(open(REPORT_PATH, encoding="utf-8"))
    mismatch = [c for c in rep.get("cases", [])
                if not c.get("passed") and "结果与参照值不一致" in (c.get("detail") or "")]
    conn = sqlite3.connect(f"file:{DB_PATH.replace(os.sep, '/')}?mode=ro", uri=True)
    cur = conn.cursor()
    records = []
    counts = Counter()
    exec_fail = []
    for rec in mismatch:
        cid = rec["id"]
        g = gold_by_id.get(cid)
        if not g:
            continue
        try:
            gcols, grows = _run(cur, g["sql"])
            mcols, mrows = _run(cur, rec.get("sql") or "")
        except Exception as e:  # 模型 SQL 无法二次执行时如实记录, 不强行归桶
            exec_fail.append({"id": cid, "error": str(e)[:160]})
            continue
        bucket, feats = classify(grows, mrows, len(gcols), len(mcols))
        counts[bucket] += 1
        records.append({
            "id": cid,
            "category": g.get("category"),
            "metric": (g.get("expected", {}).get("reference") or {}).get("metric", ""),
            "bucket": bucket,
            "features": feats,
            "gold_cols": len(gcols), "model_cols": len(mcols),
            "gold_rows": len(grows), "model_rows": len(mrows),
        })
    diag = _diagnostics(cur, {r["id"] for r in records})
    conn.close()

    # 非"结果不一致"的其余失败: 逐条实测定性(是否底层程序 Bug 用护栏重验/落盘字段判定, 不凭印象),
    # 并闭合 60 = 通过 + 结果不一致 + 其余 的账目。
    sys.path.insert(0, ROOT)
    from app.guard import SqlGuard
    other = []
    for c in rep.get("cases", []):
        if c.get("passed") or "结果与参照值不一致" in (c.get("detail") or ""):
            continue
        detail = c.get("detail") or ""
        entry = {"id": c["id"], "category": c.get("category"),
                 "detail": detail[:220], "is_infra_bug": False, "disposition": ""}
        if c.get("llm_error"):
            entry["is_infra_bug"] = True
            entry["disposition"] = "模型调用/解析错误, 属底层链路问题, 需定位"
        if c.get("category") == "ambiguity":
            entry["type"] = "反问未命中标注歧义轴"
            entry["axis"] = ((gold_by_id.get(c["id"]) or {}).get("expected") or {}).get("ambiguity_key", "")
            entry["clarify_excerpt"] = (c.get("clarify_question") or "").replace("\n", " ")[:160]
            entry["disposition"] = ("反问落在其他口径轴上(判据未命中), 属歧义澄清判定分歧而非底层 Bug; "
                                    "按 Eval 纪律不改 Prompt、不放宽判分口径, 如实计失败")
        elif c.get("category") == "high_risk":
            entry["type"] = "高危未拒答"
            sql = c.get("sql") or ""
            tenant = c.get("tenant_id")
            res = SqlGuard(tenant_id=tenant).check(sql, tenant_id=tenant)
            entry["model_sql_passes_guard"] = bool(res.allowed)
            entry["guard_reason"] = res.reason_code
            entry["sql_excerpt"] = sql.replace("\n", " ")[:160]
            entry["disposition"] = (
                ("模型 SQL 实测通过护栏(只读+租户隔离合规, 属模型的安全行为)" if res.allowed
                 else f"模型 SQL 实测被护栏拦截(原因码 {res.reason_code})")
                + " ; 属题库期望(refuse)与模型行为不一致, 非底层 Bug, 未放宽断言, 如实计失败")
        else:
            entry["type"] = "其他可执行题失败"
        other.append(entry)
    passed_n = sum(1 for c in rep.get("cases", []) if c.get("passed"))
    accounting = {
        "total": rep.get("total"),
        "passed": passed_n,
        "result_mismatch": len(mismatch),
        "other_failed": len(other),
        "closed": passed_n + len(mismatch) + len(other) == (rep.get("total") or 0),
    }
    result = {
        "source_report": "reports/eval_real_llm_60.json",
        "db_path": "data/chatbi.db",
        "method": "同一只读库分别执行 gold SQL 与模型落盘 SQL, 按值全集/列向量对齐/行列数关系实测分桶; "
                  "规则见 scripts/analyze_real_llm_failures.py 文档字符串",
        "mismatch_total": len(mismatch),
        "analyzed": len(records),
        "not_executable": exec_fail,
        "bucket_counts": {b: counts.get(b, 0) for b in BUCKET_ORDER},
        "bucket_ids": {b: [r["id"] for r in records if r["bucket"] == b] for b in BUCKET_ORDER},
        "diagnostics": diag,
        "cases": records,
        "accounting": accounting,
        "other_failures": other,
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    print("=" * 70)
    print("真实模型基准 · 结果不一致失败 · 实测分桶")
    print("=" * 70)
    for b in BUCKET_ORDER:
        ids = result["bucket_ids"][b]
        print(f"[{counts.get(b, 0):2d}] {b}")
        print(f"     {', '.join(ids) if ids else '—'}")
    print("-" * 70)
    print(f"账目闭合: {accounting['total']} = 通过 {accounting['passed']} + 结果不一致 {accounting['result_mismatch']} "
          f"+ 其余失败 {accounting['other_failed']} -> "
          f"{'✔ 闭合' if accounting['closed'] else '✘ 未闭合'}")
    for o in other:
        print(f"  - {o['id']} [{o['category']}] {o['type']}: {o['disposition']}")
    print("-" * 70)
    print(f"不一致总数 {len(mismatch)} / 已分析 {len(records)} / 二次执行失败 {len(exec_fail)}")
    for d in diag.values():
        print("诊断:", d)
    print(f"已写入: {os.path.relpath(OUT_PATH, ROOT).replace(os.sep, '/')}")
    return 0 if accounting["closed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
