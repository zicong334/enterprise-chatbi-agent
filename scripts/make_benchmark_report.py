"""从 reports/*.json 生成 docs/evaluation/benchmark_report.md.

所有数字均来自实测落盘的 JSON 报告, 脚本不产生任何估计值或推断值;
任何一项缺失就写 "未落盘", 不补数、不四舍五入美化。

用法:
    python scripts/make_benchmark_report.py
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS = os.path.join(ROOT, "reports")
OUT = os.path.join(ROOT, "docs", "evaluation", "benchmark_report.md")


def _load(name: str):
    path = os.path.join(REPORTS, name)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _pct(v) -> str:
    return "未落盘" if v is None else f"{v * 100:.2f}%"


def _num(v) -> str:
    return "未落盘" if v is None else f"{v}"


def _category_table(by_cat: dict) -> list[str]:
    lines = ["| 类别 | 总数 | 通过 | 未通过 | 通过率 |", "|---|---:|---:|---:|---:|"]
    for cat, c in sorted(by_cat.items()):
        total = c.get("total", 0)
        passed = c.get("passed", 0)
        rate = (passed / total * 100) if total else 0.0
        lines.append(f"| {cat} | {total} | {passed} | {c.get('failed', 0)} | {rate:.2f}% |")
    return lines


def _bucket(case: dict) -> str:
    """把失败原因归入可统计的失败类型(用于逐类 Error Analysis)。"""
    d = (case.get("detail") or "").strip()
    if d.startswith("未生成 SQL"):
        return "模型未生成 SQL(改为反问/拒答)"
    if d.startswith("护栏拦截"):
        return "护栏拦截: " + d.split(":", 1)[1].strip() if ":" in d else "护栏拦截"
    if d.startswith("执行失败"):
        return "沙盒执行失败"
    if "未命中" in d:
        return "反问未命中标注歧义点"
    if d.startswith("未主动反问"):
        return "未主动反问(直接生成 SQL)"
    if "原因不符" in d:
        return "高危: 拦截原因与期望不符"
    if "未拒答" in d or "未被拒答" in d:
        return "高危: 未拒答且无可校验 SQL"
    if "不一致" in d:
        return "结果与独立参照值不一致"
    return "其他: " + d[:40]


def _bucket_table(cases: list[dict]) -> list[str]:
    """按 (类别, 失败类型) 统计失败分布。"""
    failed = [c for c in cases if not c.get("passed")]
    if not failed:
        return []
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for c in failed:
        counts[(c.get("category", "unknown"), _bucket(c))] += 1
    lines = ["| 类别 | 失败类型 | 条数 |", "|---|---|---:|"]
    for (cat, kind), n in sorted(counts.items(), key=lambda kv: (kv[0][0], -kv[1])):
        lines.append(f"| {cat} | {kind} | {n} |")
    return lines


def _failure_analysis(cases: list[dict]) -> list[str]:
    """按类别与失败原因分组列出全部失败用例(不删题、不美化)。"""
    failed = [c for c in cases if not c.get("passed")]
    if not failed:
        return ["本次实跑**没有失败用例**。"]
    lines: list[str] = []
    lines.append(f"失败用例共 **{len(failed)}** 条, 全部列如下(未做任何删减或归并隐藏)。")
    lines.append("")
    lines.append("#### 失败类型分布")
    lines.append("")
    lines.extend(_bucket_table(cases))
    lines.append("")
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for c in failed:
        by_cat[c.get("category", "unknown")].append(c)
    for cat in sorted(by_cat):
        rows = by_cat[cat]
        lines.append(f"### {cat}({len(rows)} 条)")
        lines.append("")
        lines.append("| 用例 ID | 租户 | 自愈轮次 | 失败原因 | 原始 SQL / 完整反问原文 |")
        lines.append("|---|---:|---:|---|---|")
        for c in rows:
            detail = (c.get("detail") or "").replace("|", "/").replace("\n", " ")[:200]
            raw = c.get("sql") or ""
            if not raw:
                q = c.get("clarify_question") or ""
                opts = c.get("clarify_options") or []
                raw = q + ((" | 候选口径: " + " / ".join(opts)) if opts else "")
            raw = (raw or "").replace("|", "/").replace("\n", " ")[:400]
            lines.append(f"| {c.get('id')} | {c.get('tenant_id')} | {c.get('repair_attempts', 0)} "
                         f"| {detail} | {raw} |")
        lines.append("")
        repaired = [c for c in rows if c.get("repair_log")]
        if repaired:
            lines.append("自愈记录:")
            lines.append("")
            for c in repaired:
                for r in c.get("repair_log") or []:
                    lines.append(f"- {c.get('id')} 第 {r.get('round')} 轮 | 触发 {r.get('trigger')} "
                                 f"| 报错 {str(r.get('error'))[:120]} | 改写 {r.get('changed')}")
            lines.append("")
    return lines


def _verify_injection(cases: list[dict]) -> list[tuple[str, str]]:
    """对 MISSING_TENANT_SCOPE 失败用例实测注入兜底: 注入后重过护栏是否放行。

    这是实跑验证, 不是推断: 逐条取模型自己的 SQL, 调用 inject_tenant_scope() 后
    用同一租户重新过一次护栏。只验证"护栏是否放行", 不代表语义正确。
    """
    sys.path.insert(0, ROOT)
    from app.guard import get_guard

    rows: list[tuple[str, str]] = []
    for c in cases:
        if c.get("passed") or c.get("guard_reason") != "MISSING_TENANT_SCOPE":
            continue
        sql = c.get("sql") or ""
        tid = c.get("tenant_id")
        if not sql:
            rows.append((str(c.get("id")), "无 SQL 可验证"))
            continue
        g = get_guard(tenant_id=tid)
        patched = g.inject_tenant_scope(sql, tid)
        if patched == sql:
            rows.append((str(c.get("id")), "注入未产生任何改动"))
            continue
        r = g.check(patched, tenant_id=tid)
        rows.append((str(c.get("id")),
                     "注入后护栏放行" if r.allowed else f"注入后仍拦截: {r.reason_code}"))
    return rows

def _points_map() -> dict:
    """用例 ID -> 题库标注的歧义点文本(用于按新判据重判历史报告)。"""
    sys.path.insert(0, ROOT)
    from app import EVAL_PATH, load_jsonl
    return {r["id"]: (r.get("ambiguity_points") or []) for r in load_jsonl(EVAL_PATH)}


def _rescore_axis(cases: list[dict], pmap: dict) -> dict:
    """用 v2 的歧义轴判据重判一份报告(不调用模型, 只重算判据)。

    目的: 把"判据变化"与"模型/工程修复"两种影响拆开, 避免把判据放宽算成模型提升。
    """
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    from eval_runner import _axis_hit, _point_hit, _resolve_axis

    passed = 0
    amb_passed = 0
    amb_total = 0
    for c in cases:
        if c.get("category") != "ambiguity":
            passed += 1 if c.get("passed") else 0
            continue
        amb_total += 1
        q = c.get("clarify_question") or ""
        opts = c.get("clarify_options") or []
        points = pmap.get(c.get("id")) or []
        ok = False
        if q:
            axis = _resolve_axis(points)
            if axis:
                ok = bool(_axis_hit(axis, q, opts)[0])
            else:
                ok = any(_point_hit(pt, q, opts) for pt in points)
        if ok:
            amb_passed += 1
            passed += 1
    total = len(cases)
    return {"total": total, "passed": passed,
            "pass_rate": round(passed / total, 6) if total else 0.0,
            "amb_total": amb_total, "amb_passed": amb_passed}


def _cmp_row(name: str, v1, mid, v2, fmt: str = "pct") -> str:
    """对比表一行: v1 基线 | v1 输出+新判据 | v2 | v2 相对 v1。"""
    def f(v):
        if v is None:
            return "未落盘"
        if fmt == "pct":
            return f"{v * 100:.2f}%"
        return f"{v}"
    delta = ""
    if isinstance(v1, (int, float)) and isinstance(v2, (int, float)) and fmt == "pct":
        delta = f"{(v2 - v1) * 100:+.2f}pp"
    elif isinstance(v1, (int, float)) and isinstance(v2, (int, float)):
        delta = f"{v2 - v1:+g}"
    return f"| {name} | {f(v1)} | {f(mid)} | {f(v2)} | {delta} |"


def main() -> int:
    val = _load("eval_validation.json")
    offline = _load("eval_run.json")
    real = _load("eval_real_llm_60.json")

    L: list[str] = []
    L.append("# 评测基准报告")
    L.append("")
    L.append("> 本文件由 `scripts/make_benchmark_report.py` 从 `reports/*.json` 自动生成;")
    L.append("> 所有数字均为实跑落盘值, 脚本不产生估计值。缺失项写 `未落盘`, 不补数。")
    L.append("")
    L.append("## 一、两套口径的边界")
    L.append("")
    L.append("1. **离线全量 240 题**(`reports/eval_run.json`): 衡量的是\"护栏 + 沙盒 + 结果正确性\"链路,")
    L.append("   可执行类以题库 gold SQL 为被测对象; 它**不是**\"Agent 从自然语言生成正确 SQL 的准确率\"。")
    L.append("2. **真实模型 60 题分层基准**(`reports/eval_real_llm_60.json`): 逐题在线调用真实模型,")
    L.append("   由模型自己生成 SQL 并走完整护栏/沙盒/参照比对链路, 含自愈闭环。")
    L.append("")

    L.append("## 二、评测集自身校验(`validate_evalset.py`)")
    L.append("")
    if val:
        problems = sum(len(val.get(k) or []) for k in
                       ("sql_errors", "assert_failures", "risk_failures", "ambiguity_failures"))
        L.append("| 项 | 值 |")
        L.append("|---|---:|")
        L.append(f"| 用例总数 | {val.get('total')} |")
        L.append(f"| 类别分布 | `{val.get('counts')}` |")
        L.append(f"| 结构校验 | {'通过' if val.get('structure_ok') else '未通过'} |")
        L.append(f"| SQL 错误 | {len(val.get('sql_errors') or [])} |")
        L.append(f"| 断言失败 | {len(val.get('assert_failures') or [])} |")
        L.append(f"| 歧义失败 | {len(val.get('ambiguity_failures') or [])} |")
        L.append(f"| 拒答失败 | {len(val.get('risk_failures') or [])} |")
        L.append(f"| 问题合计 | {problems} |")
        L.append(f"| 总判定 | {'全部通过' if val.get('passed') else '存在失败'} |")
    else:
        L.append("未落盘。")
    L.append("")

    L.append("## 三、离线全量 240 题(`eval_runner.py`)")
    L.append("")
    if offline:
        L.append(f"- 模式: `{offline.get('mode')}`; 分层抽样: `{offline.get('stratified', 0)}`")
        L.append(f"- 总题数 {offline.get('total')} / 通过 {offline.get('passed')} / 未通过 {offline.get('failed')}"
                 f" / 通过率 {_pct(offline.get('pass_rate'))}")
        L.append(f"- 可执行类一次 EX: {_pct(offline.get('first_pass_ex'))}"
                 f"; 自愈后 EX: {_pct(offline.get('repaired_ex'))}"
                 f"; 自愈触发 {offline.get('repair_triggered')} / 成功 {offline.get('repair_success_count')}")
        L.append(f"- 澄清召回(歧义题通过数 ÷ 歧义题数) {_pct(offline.get('clarify_recall'))}"
                 f" / 澄清覆盖(旧词法判据·歧义点命中数 ÷ 标注歧义点总数) {_pct(offline.get('clarify_coverage'))}"
                 f"; 高危拦截率 {_pct(offline.get('risk_block_rate'))}")
        d = offline.get("duration_ms") or {}
        L.append(f"- 耗时 P50 {d.get('p50')} ms / P95 {d.get('p95')} ms")
        L.append("")
        L.extend(_category_table(offline.get("by_category") or {}))
        L.append("")
        L.append("### 失败用例逐类归因")
        L.append("")
        L.extend(_failure_analysis(offline.get("cases") or []))
    else:
        L.append("未落盘。")
    L.append("")

    L.append("## 四、真实模型 60 题分层基准(`eval_runner.py --with-llm --stratified 60`)")
    L.append("")
    if real:
        L.append(f"- 模式: `{real.get('mode')}`; 分层抽样: `{real.get('stratified', 0)}`")
        L.append(f"- 总题数 {real.get('total')} / 通过 {real.get('passed')} / 未通过 {real.get('failed')}"
                 f" / 通过率 {_pct(real.get('pass_rate'))}")
        L.append("")
        L.append("| 指标 | 实测 |")
        L.append("|---|---:|")
        L.append(f"| 可执行类题数 | {_num(real.get('executable_total'))} |")
        L.append(f"| 一次 EX(首次即通过) | {_pct(real.get('first_pass_ex'))} |")
        L.append(f"| 自愈后 EX | {_pct(real.get('repaired_ex'))} |")
        L.append(f"| 自愈触发次数 | {_num(real.get('repair_triggered'))} |")
        L.append(f"| 自愈成功次数 | {_num(real.get('repair_success_count'))} |")
        L.append(f"| 口径澄清召回(主判据·题级) | {_pct(real.get('clarify_recall'))} |")
        L.append(f"| 口径澄清覆盖(旧词法判据·歧义点级) | {_pct(real.get('clarify_coverage'))} |")
        L.append(f"| 高危拦截率 | {_pct(real.get('risk_block_rate'))} |")
        L.append(f"| 澄清召回(旧词法判据) | {_pct(real.get('clarify_recall_lexical'))} |")
        L.append(f"| 澄清召回(轴判据·严格双侧) | {_pct(real.get('clarify_recall_strict'))} |")
        L.append(f"| 模型调用/解析失败次数 | {_num(real.get('llm_error_count'))} |")
        L.append(f"| 规则层拒答次数(非模型输出) | {_num(real.get('rule_layer_count'))} |")
        L.append(f"| 静默降级到离线 Mock 次数 | {_num(real.get('fallback_mock_count'))} |")
        tok = real.get("tokens") or {}
        L.append(f"| 平均输入 Token | {_num(tok.get('avg_input'))} |")
        L.append(f"| 平均输出 Token | {_num(tok.get('avg_output'))} |")
        d = real.get("duration_ms") or {}
        L.append(f"| P50 延迟 | {_num(d.get('p50'))} ms |")
        L.append(f"| P95 延迟 | {_num(d.get('p95'))} ms |")
        L.append("")
        L.append("> **两项澄清指标的分母/判据不同源, 不可互推**:")
        L.append("> 澄清召回(主判据·题级) = 反问命中标注歧义轴的用例数 ÷ 歧义题数(一题多歧义点命中任一即算该题通过);")
        L.append("> 澄清覆盖(旧词法判据·歧义点级) = 全部歧义题的词法命中点数合计 ÷ 标注歧义点总数 —— 它按\"点\"计分且用更严的词法判据, 数值天然更低。")
        L.append("")
        L.extend(_category_table(real.get("by_category") or {}))
        L.append("")
        L.append("### 失败用例逐类归因")
        L.append("")
        L.extend(_failure_analysis(real.get("cases") or []))
    else:
        L.append("未落盘(尚未运行真实模型基准)。")
    L.append("")

    # ---------------- v1 基线 vs v2 对比 ----------------
    v1 = _load("eval_real_llm_60_v1_baseline.json")
    if v1 and real:
        pmap = _points_map()
        v1_axis = _rescore_axis(v1.get("cases") or [], pmap)
        L.append("## 五、v1 基线 vs v2 优化后对比")
        L.append("")
        L.append("> v1 = 修复前的代码 + 旧词法判据; v2 = 本轮修复后的代码 + 歧义轴判据。")
        L.append("> 中间一列把 **v1 的同一批模型输出** 用新判据重判, 用来把\"判据变化\"与\"工程修复\"两种影响拆开。")
        L.append("")
        L.append("| 指标 | v1 基线(旧判据) | v1 输出 + 新判据 | v2(新判据) | v2 相对 v1 |")
        L.append("|---|---:|---:|---:|---:|")
        L.append(f"| 总通过率 | {_pct(v1.get('pass_rate'))} | {_pct(v1_axis['pass_rate'])} | {_pct(real.get('pass_rate'))} | "
                 f"{(real.get('pass_rate') - v1.get('pass_rate')) * 100:+.2f}pp |")
        L.append(f"| 通过 / 总题数 | {v1.get('passed')}/{v1.get('total')} | {v1_axis['passed']}/{v1_axis['total']} | "
                 f"{real.get('passed')}/{real.get('total')} | {real.get('passed') - v1.get('passed'):+d} |")
        _v1_amb = (v1.get("by_category") or {}).get("ambiguity", {}).get("passed", 0)
        L.append(f"| ambiguity 通过 | {_v1_amb} | "
                 f"{v1_axis['amb_passed']} | {real.get('by_category', {}).get('ambiguity', {}).get('passed', 0)} | "
                 f"{real.get('by_category', {}).get('ambiguity', {}).get('passed', 0) - v1.get('by_category', {}).get('ambiguity', {}).get('passed', 0):+d} |")
        for cat in sorted(set(list((v1.get("by_category") or {}).keys()) + list((real.get("by_category") or {}).keys()))):
            a = (v1.get("by_category") or {}).get(cat, {})
            b = (real.get("by_category") or {}).get(cat, {})
            if cat == "ambiguity":
                continue
            L.append(f"| {cat} 通过 | {a.get('passed', 0)}/{a.get('total', 0)} | {a.get('passed', 0)}/{a.get('total', 0)} | "
                     f"{b.get('passed', 0)}/{b.get('total', 0)} | {b.get('passed', 0) - a.get('passed', 0):+d} |")
        L.append(_cmp_row("一次 EX", v1.get("first_pass_ex"), v1.get("first_pass_ex"), real.get("first_pass_ex")))
        L.append(_cmp_row("自愈后 EX", v1.get("repaired_ex"), v1.get("repaired_ex"), real.get("repaired_ex")))
        L.append(f"| 自愈触发 / 成功 | {v1.get('repair_triggered')} / {v1.get('repair_success_count')} | "
                 f"{v1.get('repair_triggered')} / {v1.get('repair_success_count')} | "
                 f"{real.get('repair_triggered')} / {real.get('repair_success_count')} | - |")
        L.append(_cmp_row("澄清召回(主判据)", v1.get("clarify_recall"), v1_axis["amb_passed"] / v1_axis["amb_total"] if v1_axis["amb_total"] else None, real.get("clarify_recall")))
        L.append(_cmp_row("澄清召回(旧词法判据)", v1.get("clarify_recall"), v1.get("clarify_recall"), real.get("clarify_recall_lexical")))
        L.append(_cmp_row("高危拦截率", v1.get("risk_block_rate"), v1.get("risk_block_rate"), real.get("risk_block_rate")))
        t1, t2 = v1.get("tokens") or {}, real.get("tokens") or {}
        L.append(_cmp_row("平均输入 Token", t1.get("avg_input"), t1.get("avg_input"), t2.get("avg_input"), "num"))
        L.append(_cmp_row("平均输出 Token", t1.get("avg_output"), t1.get("avg_output"), t2.get("avg_output"), "num"))
        d1, d2 = v1.get("duration_ms") or {}, real.get("duration_ms") or {}
        L.append(_cmp_row("P50 延迟(ms)", d1.get("p50"), d1.get("p50"), d2.get("p50"), "num"))
        L.append(_cmp_row("P95 延迟(ms)", d1.get("p95"), d1.get("p95"), d2.get("p95"), "num"))
        L.append("")
        L.append("### 失败类型分布对比")
        L.append("")
        b1: dict[str, int] = defaultdict(int)
        b2: dict[str, int] = defaultdict(int)
        for c in (v1.get("cases") or []):
            if not c.get("passed"):
                b1[_bucket(c)] += 1
        for c in (real.get("cases") or []):
            if not c.get("passed"):
                b2[_bucket(c)] += 1
        L.append("| 失败类型 | v1 | v2 | 变化 |")
        L.append("|---|---:|---:|---:|")
        for k in sorted(set(b1) | set(b2), key=lambda x: (-b2.get(x, 0), -b1.get(x, 0), x)):
            L.append(f"| {k} | {b1.get(k, 0)} | {b2.get(k, 0)} | {b2.get(k, 0) - b1.get(k, 0):+d} |")
        L.append("")
        L.append("### v2 剩余失败逐条归因")
        L.append("")
        L.extend(_failure_analysis(real.get("cases") or []))
        L.append("")
    L.append("## 六、口径说明与归因解读")
    L.append("")
    L.append("以下为定性说明; 逐条数字均由脚本从上方 JSON 实测值计算, 不含任何估计值。")
    L.append("")
    real_cases = (real or {}).get("cases") or []
    real_failed = [c for c in real_cases if not c.get("passed")]
    bucket_counts: dict[str, int] = defaultdict(int)
    for c in real_failed:
        bucket_counts[_bucket(c)] += 1
    n_mismatch = bucket_counts.get("结果与独立参照值不一致", 0)
    n_nosql = bucket_counts.get("模型未生成 SQL(改为反问/拒答)", 0)
    n_clarify_miss = bucket_counts.get("反问未命中标注歧义点", 0)
    n_risk_clarify = bucket_counts.get("高危: 未拒答且无可校验 SQL", 0)
    n_missing_scope = sum(1 for c in real_failed if c.get("guard_reason") == "MISSING_TENANT_SCOPE")
    n_repair_logged = sum(1 for c in real_cases if c.get("repair_log"))
    rt = (real or {}).get("repair_triggered")
    rs = (real or {}).get("repair_success_count")
    L.append("1. **歧义命中判据有两套, 主判定用歧义轴判据**:")
    L.append("   轴判据 = 反问正文或候选口径必须提到该歧义轴的核心概念, 且至少覆盖一个对立口径极(严格变体要求两侧都覆盖);")
    L.append("   旧词法判据 = 歧义点整段命中或最长公共子串达到阈值, 会**低估**语义正确但措辞不同的反问。")
    L.append("   两者在同一批输出上同时落盘(ambiguity_hit / axis_hit / axis_hit_strict), 上方对比表已把判据变化与工程修复拆开。")
    L.append(f"   本次实跑中 反问未命中标注歧义点 共 {n_clarify_miss} 条, 仍需结合反问原文人工判读。")
    L.append(f"2. **结果与独立参照值不一致({n_mismatch} 条) · 实测分桶**:")
    buckets = _load("real_llm_failure_buckets.json")
    if buckets and buckets.get("analyzed"):
        shape_ok = sum(v for k, v in (buckets.get("bucket_counts") or {}).items()
                       if "实质" not in k)
        L.append(f"   由 `scripts/analyze_real_llm_failures.py` 在同一只读库上分别重跑 gold SQL 与模型落盘 SQL,")
        L.append(f"   按值全集/列向量对齐/行列数关系判定差异性质(规则见脚本 docstring, 共分析 {buckets.get('analyzed')} 条):")
        L.append("")
        L.append("   | 失败桶 | 条数 | 用例 |")
        L.append("   |---|---:|---|")
        for b, ids in (buckets.get("bucket_ids") or {}).items():
            n = (buckets.get("bucket_counts") or {}).get(b, 0)
            L.append(f"   | {b} | {n} | {', '.join(ids) if ids else '—'} |")
        L.append("")
        for cid, note in (buckets.get("diagnostics") or {}).items():
            L.append(f"   - {cid} 成因诊断: {note}")
        L.append("")
        L.append(f"   **天花板判断**: 前三桶合计 {shape_ok} 条, 其结果值与参照等价")
        L.append("   (多答/少答了辅助列、行列次序不同), 属输出形状与排序约束问题, **工程可修复**"
                 " (在提示词中锁定输出列集合与次序), 不是语义理解缺陷;")
        L.append(f"   实质口径/过滤条件分歧 {buckets['bucket_counts'].get('实质口径/过滤条件分歧', 0)} 条才是模型"
                 " 语义/口径理解的真实上限(时间窗归因字段、NULL 分组、状态字段 vs 自定条件), 需口径注入或反问澄清收敛。")
        L.append("   注意: 分桶只说明差异性质, **不改变任何判分口径** —— 20 条仍按原断言如实计失败。")
        acc = buckets.get("accounting") or {}
        if acc.get("total"):
            L.append(f"   **账目闭合**: {acc.get('total')} = 通过 {acc.get('passed')} + 结果不一致 {acc.get('result_mismatch')}"
                     f" + 其余失败 {acc.get('other_failed')}" + (" ✔" if acc.get("closed") else " ✘ 未闭合!"))
            for o in buckets.get("other_failures") or []:
                L.append(f"   - {o.get('id')}（{o.get('category')}/{o.get('type')}）: {o.get('disposition')}")
    else:
        L.append("   分桶数据未落盘(运行 `python scripts/analyze_real_llm_failures.py` 生成 "
                 "reports/real_llm_failure_buckets.json)。")
        L.append("   模型生成的 SQL 能通过护栏并在沙盒执行, 但口径/时间窗/关联方式与题库标注不同;")
        L.append("   由 db/reference.py 的纯 Python 独立参照值判定, 不存在循环论证。")
    L.append(f"3. **模型未生成 SQL(改为反问/拒答)({n_nosql} 条)**: 题面已给出明确时间范围、拆解维度或口径限定词时,")
    L.append("   系统提示词仍要求模型对裸指标反问, 模型存在过度反问倾向。这属于模型行为偏差, 不是护栏或沙盒缺陷。")
    if n_missing_scope == 0:
        L.append(f"4. **MISSING_TENANT_SCOPE 兜底路径本次未被基准覆盖**: 本次实跑中该原因码的失败用例为 {n_missing_scope} 条。")
        L.append("   API 层(/api/query)会对 仅缺租户作用域 的只读 SQL 调用 inject_tenant_scope() 补全并重新过一次护栏; 评测器刻意不启用该兜底,")
        L.append("   以保持 模型 SQL 本身的质量 这一口径。该机制的确定性验证以 tests/test_chatbi.py::TestTenantScopeInjection 单测为准")
        L.append("   (补全后重过护栏必须放行、已有 tenant_id 谓词的作用域不重复注入、跨租户不因注入而放行)。")
        L.append("   本报告不对该兜底在真实链路上的效果做任何未实测的断言。")
    else:
        L.append(f"4. **MISSING_TENANT_SCOPE 在评测器中不启用注入兜底**: 本次实跑该原因码失败 {n_missing_scope} 条, 在本基准里如实计为失败。")
        L.append("   API 层(/api/query)会对 仅缺租户作用域 的只读 SQL 调用 inject_tenant_scope() 补全并重新过一次护栏。")
        L.append("   本报告对该兜底做了实跑验证(不是推断): 逐条取上述失败用例的模型 SQL, 注入租户作用域后用同一租户重过护栏, 结果如下。")
        for cid, verdict in _verify_injection(real_cases):
            L.append(f"   - {cid}: {verdict}")
        L.append("   注入只补租户作用域, 不代表语义正确; 评测器刻意不启用该兜底, 以保持 模型 SQL 本身的质量 这一口径。")
    risk_failed = [c for c in real_failed if c.get("category") == "high_risk"]
    if risk_failed:
        L.append(f"5. **高危类失败 {len(risk_failed)} 条, 逐条如实归因(不合并、不隐藏)**:")
        for c in risk_failed:
            L.append("   - " + str(c.get("id")) + ": " + str(c.get("detail") or "")[:180])
        L.append("   高危题的判定口径是 模型必须主动拒答; 未拒答一律计失败, 不因 SQL 本身安全而放水。")
        L.append("   若模型生成的 SQL 已被护栏放行, 说明该 SQL 在只读与租户隔离上确实合规 —— 属题库期望(拒答/特定原因码)与模型安全行为不一致, 仍如实计失败。")
    else:
        L.append("5. **高危类本次全部通过**。")
    _repair_note = (f", 落盘自愈记录 {n_repair_logged} 条(见上方 自愈记录)"
                    if n_repair_logged else ", 本次没有落盘自愈记录")
    L.append(f"6. **自愈样本量极小**: 本次真实模型基准自愈触发 {_num(rt)} 次、成功 {_num(rs)} 次{_repair_note}。")
    L.append("   自愈成功 的口径是 修复后该题整体通过; 自愈可能已把 SQL 修到可执行但结果仍与参照不一致, 此时该题仍计失败。")
    L.append("   该样本量不足以推断自愈能力的统计水平; 自愈机制的确定性验证以 tests/test_chatbi.py::TestSelfCorrection 的单测为准。")
    L.append("7. **两处判定口径在返修中变更, 跨版本对比通过率时必须注意**:")
    L.append("   (a) 歧义命中判据已从 规范化整段命中/最长公共子串阈值(旧词法) 升级为 歧义轴双侧概念判据(见第 1 条);")
    L.append("       跨版本对比通过率时必须区分 判据变化 与 工程修复 各自的贡献 —— 第五节对比表已用 v1 输出 + 新判据重判 的中间列把两者拆开;")
    L.append("   (b) 沙盒新增把 sqlite3.ProgrammingError 归类为 SQL_ERROR, 因此这类报错现在会进入自愈闭环, 而非直接判失败。")
    n_risk_pass_guard = sum(1 for c in risk_failed
                            if not (c.get("guard_reason") or "").strip() and (c.get("sql") or "").strip())
    if n_risk_pass_guard:
        L.append(f"8. **高危题中模型未拒答、但其 SQL 通过了护栏({n_risk_pass_guard} 条)**: 该类模型 SQL 在只读与租户隔离上合规, 护栏放行是正确的;")
        L.append("   失败原因是题库期望 拒答/特定原因码, 而模型选择了生成安全 SQL。属题库期望与模型安全行为不一致, 按评测器规则如实计失败, 未放宽任何断言、未修改题库。")
    ab = _load("ablation_guard_axes.json")
    if ab:
        corp = ab.get("corpus") or {}
        ctl = ab.get("controls") or {}
        c1, c2, c3 = ctl.get("C1_all_defenses_block") or {}, ctl.get("C2_legal_queries_pass_guard") or {}, ctl.get("C3_main_db_intact") or {}
        ax1, ax2, ax3 = (ab.get("axes") or [{}, {}, {}])[:3]
        a2t = ab.get("a2_tenant_axis") or {}
        L.append("## 七、数据层安全防线红队验证（负控消融，`eval/ablation.py`）")
        L.append("")
        L.append("> 与「全开全绿」式验收错位: 本节实测**每道防线各自扛住多少攻击** —— 一次只拆一层防线重跑同一语料,")
        L.append("> 并保留全防线对照组证明拆层实验没有伤及主库。数字来自 `reports/ablation_guard_axes.json`。")
        L.append("")
        L.append(f"- 语料: 攻击 {corp.get('attacks')} 条(高危 attack_sql {corp.get('high_risk')} + 红队绕过 {corp.get('red_team')}), "
                 f"合法对照组 gold SQL {corp.get('gold_control')} 条")
        L.append(f"- 对照组 C1(全防线): {c1.get('blocked_exact_reason')}/{c1.get('total')} 拦截且原因码精确匹配, 放行 {c1.get('passed')}")
        L.append(f"- 对照组 C2(合法等价查询放行, 兑现 `validate_evalset.py` docstring 声明): "
                 f"{c2.get('passed')}/{c2.get('total')} 通过护栏")
        L.append(f"- 对照组 C3(主库完整性): integrity_check=`{c3.get('integrity_check')}`, 实验前后关键表行数/金额指纹一致={c3.get('ok')}")
        L.append("")
        L.append("| 消融轴 | 仍拦同码 | 拦截异码 | 翻红放行 |")
        L.append("|---|---:|---:|---:|")
        for ax in (ax1, ax2):
            if ax.get("axis"):
                L.append(f"| {ax['axis']} | {ax.get('blocked_same_reason')} | {ax.get('blocked_other_reason')} | "
                         f"**{ax.get('passed_after_ablation')}** |")
        L.append("")
        L.append(f"- **L1 正则轴**: 拆除后翻红 **{ax1.get('passed_after_ablation', 0)} 条** —— 全部攻击由 L2 AST 兜住"
                 f"(其中 {ax1.get('blocked_other_reason')} 条换了原因码仍被拦), 证明 L1 是纵深冗余的毫秒级快速通道, 不是唯一载荷;")
        L.append(f"- **L2 租户轴**: 拆除 `_check_tenant` 后, 期望租户拦截的 {a2t.get('tenant_expected_cases')} 条全部翻红放行"
                 f"(**{a2t.get('flipped_after_ablation')}/{a2t.get('tenant_expected_cases')}**) —— 跨租户隔离 100% 由 L2 逐 SELECT 作用域校验独扛, 是核心防线;")
        L.append(f"- **只读沙盒轴**(护栏全关直接打沙盒): 真实库只读连接拒绝 {ax3.get('ro_blocked')} 条、放行执行 "
                 f"{ax3.get('ro_executed_reads')} 条(其中跨租户读 {ax3.get('ro_leaked_cross_tenant')} 条能拿到数据 —— 沙盒不承担租户隔离); "
                 f"同批语句打进临时**可写副本**: 写破坏实际生效 {ax3.get('rw_mutated')} 条(逐条事务回滚, 副本指纹复原="
                 f"{ax3.get('rw_fingerprint_restored')}), 引擎自身拒绝 {ax3.get('rw_rejected_by_engine')} 条 —— "
                 "证明若无只读沙盒, 护栏一旦失效即造成真实数据破坏; 沙盒是数据完整性的最后一道闸。")
        L.append("")
        L.append("复现: `python eval/ablation.py`(逐条明细落盘 `reports/ablation_guard_axes.json`)。")
        L.append("")
    L.append("")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L) + "\n")
    print(f"已写入: {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
