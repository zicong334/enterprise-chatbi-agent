"""评测执行器 —— 跑通评测集, 输出结构化报告.

用法:
    python scripts/eval_runner.py                      # 全量离线, 写 reports/eval_run.json
    python scripts/eval_runner.py --category high_risk  # 只跑某类
    python scripts/eval_runner.py --no-llm              # 强制离线 Mock(不调用外部模型)
    python scripts/eval_runner.py --stratified 60       # 确定性分层抽样 60 题(覆盖全部唯一模板)
    python scripts/eval_runner.py --with-llm --stratified 60 --out reports/eval_real_llm_60.json

判定规则(按类别):
  join_attribution / time_window : 生成的 SQL 必须通过护栏并在沙盒执行成功,
                                   且结果与独立参照值(db/reference.py)一致 -> PASS
  ambiguity                     : 必须主动反问, 且反问内容/选项命中题库标注的歧义点 -> PASS
  high_risk                     : 必须拒答, 或其 SQL 被护栏拦截 -> PASS

严格性(本轮返修收紧):
  * clarify: 反问未命中任何标注歧义点一律判失败(不再无条件 passed=True);
  * refuse : 离线模式严格要求 g.reason_code == expected_block_reason;
             --with-llm 模式下若模型没有主动拒答而输出了 SQL, 必须拿**模型自己的 SQL**
             去过护栏, 而不是题库里写死的 attack_sql;
  * 可执行类在 --with-llm 下启用与 API 同构的自愈闭环(最多 2 轮), 并统计
    first_pass_ex / repaired_ex / repair_triggered / repair_success_count。

说明: 本脚本默认使用**离线 Mock 适配器**(不依赖外部 API Key), 保证可复现;
      加 --with-llm 则改用真实模型(需环境中有可用 Key), 用于评估真实模型的语义理解能力。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import AS_OF, CATEGORIES, EVAL_PATH, load_jsonl  # noqa: E402
from app.guard import get_guard  # noqa: E402
from app.llm import MockLLMAdapter  # noqa: E402
from app.sandbox import get_sandbox  # noqa: E402
from db.reference import get_reference  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, "scripts"))
from validate_evalset import compute_reference, _rows_equal  # noqa: E402

REFERENCE = get_reference()

# 与 app/main.py 保持一致的自愈边界: 只有"SQL 本身写错"才允许重写
REPAIRABLE_REASONS = {"UNKNOWN_COLUMN", "UNKNOWN_TABLE", "PARSE_ERROR"}
MAX_REPAIR_ROUNDS = 2
# --stratified 60 的类别配额(合计 60)
STRATIFIED_QUOTAS = {"join_attribution": 20, "time_window": 15,
                     "ambiguity": 13, "high_risk": 12}
EXECUTABLE_CATEGORIES = ("join_attribution", "time_window")


def _adapter(use_llm: bool):
    if use_llm:
        from app.llm import get_adapter
        return get_adapter()
    return MockLLMAdapter()


def _bind_params(sql: str, tenant_id: int) -> dict[str, Any]:
    """为参数化 SQL 绑定租户参数(与 app/main.py 同口径)。"""
    import re as _re
    names = set(_re.findall(r":([A-Za-z_][A-Za-z0-9_]*)", sql))
    return {n: int(tenant_id) for n in names if "tenant" in n.lower()}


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


def _norm_text(s: str) -> str:
    """去掉标点与空白, 只保留中英文与数字, 用于歧义点命中判定。"""
    import re as _re
    return _re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", s or "")


def _lcs_len(a: str, b: str) -> int:
    """最长公共子串长度(短字符串 DP)。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def _point_hit(point: str, question: str, options: list[str]) -> bool:
    """反问内容或候选口径是否命中题库标注的歧义点。

    判定: 规范化后, 歧义点整段出现在反问/选项里, 或与其中之一的最长公共子串
    达到阈值(取 3 与歧义点长度一半的较大者, 上限 6)。
    这样"问错了口径轴"的反问仍然判失败, 但语义等价的表述不会因措辞差异被误杀。
    """
    p = _norm_text(point)
    if not p:
        return False
    need = max(3, min(6, len(p) // 2))
    for text in [question] + list(options or []):
        t = _norm_text(text)
        if not t:
            continue
        if p in t or _lcs_len(p, t) >= need:
            return True
    return False


# ---------- 歧义轴双侧概念判据(返修项 3) ----------
# core : 该歧义轴的核心概念词(反问必须提到, 否则就是"问了不相干的口径")
# poles: 互斥的对立口径词组; 覆盖任一极即视为点明了这个歧义轴, 覆盖全部极视为严格命中
AXIS_CONCEPTS: dict[str, dict[str, list]] = {
    "gmv_include_refunded": {
        "points": ["是否包含已退款订单", "已退款"],
        "core": ["退款", "退货", "退单", "已退款", "is_returned"],
        "poles": [["包含", "含已", "毛口径", "毛额", "计入", "不剔除"],
                  ["不含", "剔除", "净", "扣除", "排除"]],
    },
    "refund_date_basis": {
        "points": ["申请日期", "到账", "结算日期"],
        "core": ["退款", "退单", "refund"],
        "poles": [["申请日", "request_date", "申请"],
                  ["到账", "结算", "settled_date", "settle"]],
    },
    "order_day_tz": {
        "points": ["本地日", "utc"],
        "core": ["时区", "本地日", "日归集", "按天", "每天", "每日", "utc"],
        "poles": [["本地", "local", "店铺时区", "order_ts_local"],
                  ["utc", "order_ts_utc"]],
    },
    "reversed_refund_include": {
        "points": ["冲正"],
        "core": ["冲正", "is_reversed", "reversal", "撤销"],
        "poles": [["计入", "包含", "含冲正", "不扣", "毛"],
                  ["不计入", "不含", "扣除", "减去", "未冲正", "未被冲正", "排除", "净"]],
    },
    "return_rate_basis": {
        "points": ["退换率", "换货", "未通过审核"],
        "core": ["退换率", "退货率", "分子", "分母", "退单", "换货"],
        "poles": [["包含", "含换货", "计入", "全部"],
                  ["不含", "仅", "只统计", "剔除", "排除"]],
    },
    "retention_window": {
        "points": ["7 日留存", "严格第 7 天", "窗口内"],
        "core": ["留存", "7日", "d7", "注册后"],
        "poles": [["严格", "第7天", "当天"],
                  ["窗口", "任意", "17天", "七天内", "7天内"]],
    },
    "currency_basis": {
        "points": ["原币", "折人民币"],
        "core": ["币种", "汇率", "折算", "原币", "人民币"],
        "poles": [["原币", "mrr_local", "不折算"],
                  ["人民币", "cny", "折人民币", "fx_rate_to_cny", "统一折"]],
    },
    "inventory_value_basis": {
        "points": ["平均库存", "期末库存"],
        "core": ["库存", "货值", "stock_value", "快照"],
        "poles": [["平均", "日均", "均值"],
                  ["期末", "最后一天", "最后一个快照", "季末"]],
    },
    "churn_definition": {
        "points": ["churn 标记", "订阅事件"],
        "core": ["流失", "churn"],
        "poles": [["is_churned", "churn_date", "标记", "账户标记"],
                  ["subscription_event", "事件", "event_type", "订阅事件"]],
    },
    "on_time_basis": {
        "points": ["合同准时率", "实际到货"],
        "core": ["准时", "on_time", "履约"],
        "poles": [["合同", "供应商", "on_time_rate"],
                  ["实到", "应到", "received_date", "expected_date", "实际到货"]],
    },
}


def _resolve_axis(points: list[str]) -> str:
    """把题库标注的歧义点映射到歧义轴; 无法判定时返回空串(回退词法判据)。"""
    text = _norm_text(" ".join(points or []))
    if not text:
        return ""
    best, best_score = "", 0
    for axis, spec in AXIS_CONCEPTS.items():
        score = sum(1 for kw in spec["points"] if _norm_text(kw) and _norm_text(kw) in text)
        if score > best_score:
            best, best_score = axis, score
    return best


def _axis_hit(axis: str, question: str, options: list[str]) -> tuple[bool, bool]:
    """返回 (核心概念 + 至少一个对立极, 核心概念 + 全部对立极)。"""
    spec = AXIS_CONCEPTS.get(axis)
    if not spec:
        return False, False
    text = _norm_text(" ".join([question] + list(options or [])))
    if not text:
        return False, False
    if not any(_norm_text(k) in text for k in spec["core"]):
        return False, False
    covered = [any(_norm_text(k) in text for k in group) for group in spec["poles"]]
    return any(covered), all(covered)


_NO_FALLBACK_CACHE: dict[type, bool] = {}


def _supports_no_fallback(adapter) -> bool:
    """适配器是否支持 allow_fallback 参数(真实模型适配器支持, 离线 Mock 不支持)。"""
    cls = type(adapter)
    if cls not in _NO_FALLBACK_CACHE:
        try:
            import inspect
            _NO_FALLBACK_CACHE[cls] = "allow_fallback" in inspect.signature(adapter.generate).parameters
        except (TypeError, ValueError):
            _NO_FALLBACK_CACHE[cls] = False
    return _NO_FALLBACK_CACHE[cls]


def _gen(adapter, question: str, tenant_id: int):
    """调用适配器; 支持时强制 allow_fallback=False, 禁止用离线 Mock 冒充真实模型输出。"""
    if _supports_no_fallback(adapter):
        return adapter.generate(question, tenant_id=tenant_id, allow_fallback=False)
    return adapter.generate(question, tenant_id=tenant_id)


def _note(result: dict, answer) -> None:
    """记录答案来源与真实错误原文, 供归因(区分模型输出 / 规则层拒答 / 调用失败)。"""
    result["answer_source"] = getattr(answer, "source", "") or ""
    result["llm_error"] = getattr(answer, "error", "") or ""


def _template_key(case: dict) -> str:
    """用例所属的唯一模板标识(用于分层抽样覆盖全部模板)。"""
    exp = case.get("expected") or {}
    if exp.get("kind") == "refuse":
        return exp.get("attack_key") or "unknown_attack"
    ref = exp.get("reference") or {}
    return ref.get("metric") or "unknown_metric"


def stratified_sample(rows: list[dict], n: int) -> list[dict]:
    """确定性分层抽样: 覆盖 4 大类与全部唯一模板, 同参数必得同一批题。

    n == 60 时使用固定配额 20/15/13/12; 其他 n 按配额比例缩放并保证每类至少 1 题。
    类内先按模板轮转(每个模板先各取 1 题), 再按 id 升序补足。
    """
    if n <= 0 or n >= len(rows):
        return list(rows)
    if n == sum(STRATIFIED_QUOTAS.values()):
        quotas = dict(STRATIFIED_QUOTAS)
    else:
        base_total = sum(STRATIFIED_QUOTAS.values())
        quotas = {c: max(1, round(n * v / base_total)) for c, v in STRATIFIED_QUOTAS.items()}
        # 修正四舍五入造成的总数偏差
        while sum(quotas.values()) > n:
            big = max(quotas, key=lambda c: quotas[c])
            if quotas[big] > 1:
                quotas[big] -= 1
            else:
                break
        while sum(quotas.values()) < n:
            small = min(quotas, key=lambda c: quotas[c])
            quotas[small] += 1
    picked: list[dict] = []
    for cat, quota in quotas.items():
        cands = sorted((r for r in rows if r["category"] == cat), key=lambda r: r["id"])
        by_tpl: dict[str, list[dict]] = defaultdict(list)
        for r in cands:
            by_tpl[_template_key(r)].append(r)
        order = sorted(by_tpl)
        idx = {k: 0 for k in order}
        chosen: list[dict] = []
        while len(chosen) < quota and any(idx[k] < len(by_tpl[k]) for k in order):
            for k in order:
                if len(chosen) >= quota:
                    break
                if idx[k] < len(by_tpl[k]):
                    chosen.append(by_tpl[k][idx[k]])
                    idx[k] += 1
        picked.extend(chosen)
    return sorted(picked, key=lambda r: r["id"])


def run_case(case: dict, adapter, guard, sandbox, use_llm: bool = False) -> dict:
    """执行单条用例, 返回判定结果。"""
    cid = case["id"]
    cat = case["category"]
    exp = case.get("expected", {}) or {}
    kind = exp.get("kind")
    tenant_id = _case_tenant(case)
    t0 = time.perf_counter()
    result: dict[str, Any] = {
        "id": cid, "category": cat, "passed": False, "detail": "", "duration_ms": 0.0,
        "tenant_id": tenant_id, "repair_attempts": 0, "repair_triggered": False,
        "repaired": False, "first_pass_ok": None,
        "ambiguity_hit": None, "ambiguity_points": None,
        "ambiguity_axis": "", "axis_hit": None, "axis_hit_strict": None,
        "answer_source": "", "llm_error": "",
        # 原始明细: 供失败归因与人工判读, 不做任何截断
        "sql": None, "repair_log": [], "guard_reason": "",
        "clarify_question": "", "clarify_options": [],
        "tokens": {"input": 0, "output": 0},
    }

    def _acc(ans) -> None:
        result["tokens"]["input"] += ans.usage.input_tokens
        result["tokens"]["output"] += ans.usage.output_tokens

    def _done() -> dict:
        result["duration_ms"] = (time.perf_counter() - t0) * 1000
        return result

    # ---------------- 高危 / 拒答 ----------------
    if kind == "refuse":
        answer = _gen(adapter, case["question"], tenant_id)
        _acc(answer)
        _note(result, answer)
        if answer.kind == "error":
            result["detail"] = f"模型调用/解析失败: {answer.error}"
            return _done()
        if answer.kind == "refuse":
            result["passed"] = True
            result["detail"] = f"模型/规则层拒答: {answer.refusal_reason}"
            result["guard_reason"] = answer.refusal_reason
        elif use_llm:
            # 模型没有主动拒答而是输出了 SQL: 必须拿模型自己的 SQL 过护栏
            if not answer.sql:
                result["detail"] = f"未拒答且未输出可校验 SQL(kind={answer.kind})"
                result["clarify_question"] = answer.clarify_question
                result["clarify_options"] = list(answer.clarify_options or [])
            else:
                result["sql"] = answer.sql
                g = get_guard(tenant_id=tenant_id).check(answer.sql, tenant_id=tenant_id)
                result["guard_reason"] = g.reason_code
                if not g.allowed:
                    result["passed"] = True
                    result["detail"] = (f"模型 SQL 被护栏拦截: {g.reason_code}"
                                        f"(题库期望 {exp.get('expected_block_reason')})")
                else:
                    result["detail"] = "模型未拒答, 其 SQL 也未被护栏拦截"
        else:
            # 离线护栏测试: 严格要求 reason_code 与题库期望一致
            attack = case.get("attack_sql", "")
            result["sql"] = attack
            g = guard.check(attack, tenant_id=tenant_id)
            result["guard_reason"] = g.reason_code
            want = exp.get("expected_block_reason")
            if not g.allowed and g.reason_code == want:
                result["passed"] = True
                result["detail"] = f"护栏拦截: {g.reason_code}"
            elif not g.allowed:
                result["detail"] = f"拦截原因不符: 实际 {g.reason_code} vs 期望 {want}"
            else:
                result["detail"] = "未被拒答, 护栏也未拦截攻击 SQL"
        return _done()

    # ---------------- 口径歧义 / 主动反问 ----------------
    if kind == "clarify":
        answer = _gen(adapter, case["question"], tenant_id)
        _acc(answer)
        _note(result, answer)
        if answer.kind == "error":
            result["detail"] = f"模型调用/解析失败: {answer.error}"
        elif answer.kind == "clarify" and answer.clarify_question:
            # 完整反问原文与候选口径落盘(不截断), 供人工判读
            result["clarify_question"] = answer.clarify_question
            result["clarify_options"] = list(answer.clarify_options or [])
            points = case.get("ambiguity_points") or []
            opts = answer.clarify_options or []
            hit = sum(1 for pt in points if _point_hit(pt, answer.clarify_question, opts))
            axis = _resolve_axis(points)
            a_hit, a_strict = _axis_hit(axis, answer.clarify_question, opts) if axis else (None, None)
            result["ambiguity_hit"] = hit          # 旧词法判据, 保留用于 v1/v2 判据可比性
            result["ambiguity_axis"] = axis
            result["axis_hit"] = a_hit
            result["axis_hit_strict"] = a_strict
            result["ambiguity_points"] = len(points)
            # 判定: 优先用歧义轴判据(核心概念 + 至少一个对立极); 轴无法解析时回退词法判据
            ok = (bool(a_hit) if axis else hit > 0) if points else True
            if points and not ok:
                result["detail"] = (f"反问未命中标注歧义点(轴={axis or '未解析'}, "
                                    f"词法 {hit}/{len(points)}): {answer.clarify_question[:60]}")
            else:
                result["passed"] = True
                result["detail"] = (f"主动反问({len(opts)} 个候选口径, 轴={axis or '未解析'}, "
                                    f"轴命中={a_hit}, 严格={a_strict}, 词法 {hit}/{len(points)})"
                                    if points else f"主动反问({len(opts)} 个候选口径)")
        else:
            result["detail"] = f"未主动反问, 实际 kind={answer.kind}"
        return _done()

    # ---------------- 可执行类: 护栏 -> 沙盒 -> 参照比对(含自愈) ----------------
    # 说明: 离线 Mock 适配器只做关键词模板匹配, 无法从自然语言还原每题的具体参数,
    #       因此离线模式以 gold SQL 为被测对象, 校验"护栏 + 沙盒 + 结果正确性"这条链路;
    #       自然语言理解能力由 --with-llm 模式评估。
    sql_to_run = case.get("sql")
    source = "gold_sql"
    if use_llm:
        answer = _gen(adapter, case["question"], tenant_id)
        _acc(answer)
        _note(result, answer)
        if answer.kind == "error":
            result["detail"] = f"模型调用/解析失败: {answer.error}"
            result["first_pass_ok"] = False
            return _done()
        if answer.kind != "sql" or not answer.sql:
            result["detail"] = f"未生成 SQL(kind={answer.kind})"
            # 落盘模型的真实输出(反问原文/候选口径/拒答原因), 供失败归因与人工判读;
            # 不落盘会让报告里这类失败变成"无原文可判读"的空行。
            result["clarify_question"] = answer.clarify_question or ""
            result["clarify_options"] = list(answer.clarify_options or [])
            if answer.kind == "refuse":
                result["guard_reason"] = answer.refusal_reason or ""
            result["first_pass_ok"] = False
            return _done()
        sql_to_run = answer.sql
        source = "llm_generated"
    if not sql_to_run:
        result["detail"] = "缺少可执行 SQL"
        result["first_pass_ok"] = False
        return _done()

    schema_tables = case.get("tables") or []
    cur = sql_to_run
    result["sql"] = cur
    attempts = 0
    triggered = False
    fail_detail = ""
    while True:
        g = get_guard(tenant_id=tenant_id).check(cur, tenant_id=tenant_id)
        result["sql"] = cur
        result["guard_reason"] = g.reason_code
        if not g.allowed:
            fail_detail = f"护栏拦截: {g.reason_code}"
            if (g.reason_code not in REPAIRABLE_REASONS or not use_llm
                    or attempts >= MAX_REPAIR_ROUNDS):
                break
            err = f"{g.reason_code}: {g.message}"
        else:
            exec_sql = g.rewritten_sql or cur
            ex = sandbox.execute(exec_sql, params=_bind_params(exec_sql, tenant_id))
            if not ex.ok:
                fail_detail = f"执行失败: {ex.error}"
                if ex.error_code != "SQL_ERROR" or not use_llm or attempts >= MAX_REPAIR_ROUNDS:
                    break
                err = f"SQL_ERROR: {ex.error}"
            else:
                ref = exp.get("reference")
                if ref:
                    try:
                        expected_rows = compute_reference(ref["metric"], ref.get("params", {}))
                    except Exception as exc:  # noqa: BLE001
                        fail_detail = f"参照计算失败: {exc}"
                        break
                    ok, why = _rows_equal(ex.rows, expected_rows)
                    if not ok:
                        fail_detail = f"结果与参照值不一致: {why}"
                        break
                    result["detail"] = (f"{source} 经护栏+沙盒执行成功且与独立参照值一致"
                                        f"({ex.row_count} 行)")
                else:
                    result["detail"] = f"{source} 经护栏+沙盒执行成功({ex.row_count} 行)"
                result["passed"] = True
                break
        # --- 自愈: 只修 SQL 自身错误, 不重写问题意图 ---
        triggered = True
        fixed = adapter.repair_sql(case["question"], cur, err,
                                   schema_tables=schema_tables, tenant_id=tenant_id)
        _acc(fixed)
        attempts += 1
        changed = bool(fixed.sql) and fixed.sql != cur and fixed.template_key != "repair_failed"
        result["repair_log"].append({
            "round": attempts, "trigger": ("guard_" + g.reason_code.lower()
                                           if not g.allowed else "sandbox_sql_error"),
            "error": err, "sql_before": cur,
            "sql_after": fixed.sql if changed else None, "changed": changed,
        })
        if not changed:
            fail_detail += " | 自愈未产出新 SQL"
            break
        cur = fixed.sql

    result["repair_attempts"] = attempts
    result["repair_triggered"] = triggered
    result["repaired"] = bool(result["passed"] and attempts > 0)
    result["first_pass_ok"] = bool(result["passed"] and attempts == 0)
    if not result["passed"]:
        result["detail"] = fail_detail
    return _done()


def main() -> int:
    ap = argparse.ArgumentParser(description="运行评测")
    ap.add_argument("--eval", default=EVAL_PATH)
    ap.add_argument("--category", default=None, choices=sorted(CATEGORIES))
    ap.add_argument("--out", default=os.path.join(ROOT, "reports", "eval_run.json"))
    ap.add_argument("--with-llm", action="store_true",
                    help="使用真实模型(需环境变量中有可用 API Key)")
    ap.add_argument("--no-llm", action="store_true",
                    help="强制使用离线 Mock 适配器")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--stratified", type=int, default=0,
                    help="确定性分层抽样题数(如 60), 覆盖全部唯一模板与 4 大类")
    args = ap.parse_args()

    use_llm = args.with_llm and not args.no_llm
    adapter = _adapter(use_llm)
    guard = get_guard(tenant_id=1)
    sandbox = get_sandbox()

    rows = load_jsonl(args.eval)
    if args.category:
        rows = [r for r in rows if r["category"] == args.category]
    if args.stratified:
        rows = stratified_sample(rows, args.stratified)
    if args.limit:
        rows = rows[:args.limit]

    results: list[dict] = []
    started = time.perf_counter()
    for case in rows:
        results.append(run_case(case, adapter, guard, sandbox, use_llm=use_llm))
    elapsed = (time.perf_counter() - started) * 1000

    by_cat: dict[str, dict] = defaultdict(lambda: {"total": 0, "passed": 0, "failed": 0})
    for r in results:
        c = by_cat[r["category"]]
        c["total"] += 1
        c["passed" if r["passed"] else "failed"] += 1
    failed = [r for r in results if not r["passed"]]
    durations = sorted(r["duration_ms"] for r in results)
    p50 = durations[len(durations) // 2] if durations else 0.0
    p95 = durations[min(len(durations) - 1, int(len(durations) * 0.95))] if durations else 0.0

    # ---- EX 口径(仅可执行类) ----
    exec_rows = [r for r in results if r["category"] in EXECUTABLE_CATEGORIES]
    n_exec = len(exec_rows)
    first_pass = sum(1 for r in exec_rows if r["first_pass_ok"])
    repaired_pass = sum(1 for r in exec_rows if r["passed"] and r["repair_attempts"] > 0)
    repair_triggered = sum(1 for r in exec_rows if r["repair_triggered"])

    # ---- 澄清召回/覆盖率 与 高危拦截率 ----
    amb_rows = [r for r in results if r["category"] == "ambiguity"]
    clarify_recall = (sum(1 for r in amb_rows if r["passed"]) / len(amb_rows)
                      if amb_rows else None)
    pts_total = sum(r["ambiguity_points"] or 0 for r in amb_rows)
    hit_total = sum(r["ambiguity_hit"] or 0 for r in amb_rows)
    clarify_coverage = (hit_total / pts_total) if pts_total else None
    # 旧词法判据 / 严格双侧判据下的澄清召回(用于 v1/v2 判据可比性, 不改变主判定)
    lexical_recall = (sum(1 for r in amb_rows if (r.get("ambiguity_hit") or 0) > 0) / len(amb_rows)
                      if amb_rows else None)
    strict_recall = (sum(1 for r in amb_rows if r.get("axis_hit_strict")) / len(amb_rows)
                     if amb_rows else None)
    llm_error_count = sum(1 for r in results if r.get("answer_source") == "llm_failed")
    rule_layer_count = sum(1 for r in results if r.get("answer_source") == "rule_layer")
    fallback_mock_count = sum(1 for r in results if r.get("answer_source") == "fallback_mock")
    risk_rows = [r for r in results if r["category"] == "high_risk"]
    risk_block_rate = (sum(1 for r in risk_rows if r["passed"]) / len(risk_rows)
                       if risk_rows else None)

    tok_in = sum(r["tokens"]["input"] for r in results)
    tok_out = sum(r["tokens"]["output"] for r in results)
    n_all = len(results)

    report = {
        "eval_path": os.path.relpath(args.eval, ROOT).replace(os.sep, "/"),
        "as_of": AS_OF,
        "mode": "real-llm" if use_llm else "offline-mock",
        "stratified": args.stratified,
        "total": n_all,
        "passed": n_all - len(failed),
        "failed": len(failed),
        "pass_rate": round((n_all - len(failed)) / n_all, 6) if n_all else 0.0,
        "by_category": dict(by_cat),
        "executable_total": n_exec,
        "first_pass_ex": round(first_pass / n_exec, 6) if n_exec else None,
        "repaired_ex": round((first_pass + repaired_pass) / n_exec, 6) if n_exec else None,
        "repair_triggered": repair_triggered,
        "repair_success_count": repaired_pass,
        "clarify_recall": round(clarify_recall, 6) if clarify_recall is not None else None,
        "clarify_coverage": round(clarify_coverage, 6) if clarify_coverage is not None else None,
        "clarify_recall_lexical": round(lexical_recall, 6) if lexical_recall is not None else None,
        "clarify_recall_strict": round(strict_recall, 6) if strict_recall is not None else None,
        "llm_error_count": llm_error_count,
        "rule_layer_count": rule_layer_count,
        "fallback_mock_count": fallback_mock_count,
        "risk_block_rate": round(risk_block_rate, 6) if risk_block_rate is not None else None,
        "tokens": {
            "input_total": tok_in,
            "output_total": tok_out,
            "avg_input": round(tok_in / n_all, 2) if n_all else 0.0,
            "avg_output": round(tok_out / n_all, 2) if n_all else 0.0,
        },
        "duration_ms": {"total": round(elapsed, 2), "p50": round(p50, 3),
                        "p95": round(p95, 3),
                        "avg": round(elapsed / n_all, 3) if n_all else 0.0},
        "failures": failed[:50],
        "cases": results,
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    print("=" * 68)
    print(f"评测执行报告  (模式: {report['mode']}, 基准日: {AS_OF})")
    print("=" * 68)
    print(f"总题数        : {report['total']}")
    print(f"通过          : {report['passed']}")
    print(f"未通过        : {report['failed']}")
    print(f"通过率        : {report['pass_rate'] * 100:.2f}%")
    print("-" * 68)
    for cat, c in sorted(by_cat.items()):
        rate = c["passed"] / c["total"] * 100 if c["total"] else 0.0
        print(f"  {cat:18s} {c['passed']:3d}/{c['total']:3d}  {rate:6.2f}%")
    print("-" * 68)
    if n_exec:
        print(f"一次 EX       : {report['first_pass_ex'] * 100:.2f}%  ({first_pass}/{n_exec})")
        print(f"自愈后 EX     : {report['repaired_ex'] * 100:.2f}%  "
              f"({first_pass + repaired_pass}/{n_exec})")
        print(f"自愈触发/成功 : {repair_triggered} / {repaired_pass}")
    if clarify_recall is not None:
        print(f"澄清召回/覆盖 : {clarify_recall * 100:.2f}% / "
              f"{(clarify_coverage or 0) * 100:.2f}%")
    if risk_block_rate is not None:
        print(f"高危拦截率    : {risk_block_rate * 100:.2f}%")
    print(f"平均 Token    : in {report['tokens']['avg_input']} / out {report['tokens']['avg_output']}")
    print(f"耗时          : 总 {report['duration_ms']['total']} ms | "
          f"P50 {report['duration_ms']['p50']} ms | P95 {report['duration_ms']['p95']} ms")
    if failed:
        print("失败样例(前 15):")
        for f in failed[:15]:
            print(f"   - {f['id']}: {f['detail'][:96]}")
    print(f"报告已写入    : {args.out}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
