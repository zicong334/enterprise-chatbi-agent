"""离线 Mock LLM 适配器 —— 无需任何外部 API Key 即可跑通完整链路.

它模拟真实 Text-to-SQL Agent 的决策过程:
  1. 从 Schema 检索结果中挑候选表;
  2. 依据问题中的指标/维度/时间窗关键词, 用规则模板合成 SQL;
  3. 识别歧义并主动反问; 识别高危意图并拒答。

同时提供 LLMUsage 结构, 让节点耗时与 Token 统计在离线模式下也有真实数值
(按真实输入/输出文本长度估算 Token, 而非写死常量)。

若配置了 OPENAI_API_KEY 等环境变量, 可切换到真实模型适配器;
默认一律走离线规则适配器, 保证 CI 与演示环境零依赖可跑。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from .ambiguity import detect, detect_risk_intent
from .provider import LLMError, ProviderConfig, chat_completion, resolve_provider_config

# ---------- 规则模板 ----------
TEMPLATES: list[dict[str, Any]] = [
    {
        "key": "gmv_by_channel",
        "tables": ["shop_order"],
        "keywords": ["gmv", "渠道", "成交额", "销售额", "交易额"],
        "sql": """
SELECT o.channel AS channel,
       ROUND(SUM(o.gross_amount * o.fx_rate_to_cny), 2) AS gmv_cny,
       COUNT(*) AS order_cnt
FROM shop_order o
WHERE o.tenant_id = {tenant_id}
  AND o.order_date BETWEEN '{start}' AND '{end}'
GROUP BY o.channel
ORDER BY gmv_cny DESC
""".strip(),
    },
    {
        "key": "return_rate",
        "tables": ["shop_order", "return_request"],
        "keywords": ["退换率", "退货率", "退款率", "退单率"],
        "sql": """
SELECT COUNT(DISTINCT o.order_id) AS order_cnt,
       COUNT(DISTINCT CASE WHEN r.return_id IS NOT NULL THEN o.order_id END) AS returned_order_cnt,
       ROUND(COUNT(DISTINCT CASE WHEN r.return_id IS NOT NULL THEN o.order_id END) * 1.0
             / COUNT(DISTINCT o.order_id), 6) AS return_rate
FROM shop_order o
LEFT JOIN return_request r
       ON r.order_id = o.order_id
      AND r.approved = 1
      AND r.is_reversed = 0
WHERE o.tenant_id = {tenant_id}
  AND o.order_date BETWEEN '{start}' AND '{end}'
""".strip(),
    },
    {
        "key": "refund_by_reason",
        "tables": ["return_request"],
        "keywords": ["退货原因", "原因归因", "退单原因", "按原因"],
        "sql": """
SELECT r.reason_code AS reason_code,
       COUNT(*) AS return_cnt,
       ROUND(SUM(r.refund_amount_cny), 2) AS refund_cny
FROM return_request r
WHERE r.tenant_id = {tenant_id}
  AND r.approved = 1
  AND r.is_reversed = 0
  AND r.request_date BETWEEN '{start}' AND '{end}'
GROUP BY r.reason_code
ORDER BY return_cnt DESC, r.reason_code ASC
LIMIT 10
""".strip(),
    },
    {
        "key": "d7_retention",
        "tables": ["saas_account", "account_activity"],
        "keywords": ["7 日留存", "七日留存", "留存率", "留存"],
        "sql": """
WITH cohort AS (
    SELECT a.account_id AS account_id, a.signup_date AS signup_date
    FROM saas_account a
    WHERE a.tenant_id = {tenant_id}
      AND substr(a.signup_date, 1, 7) = '{month}'
),
retained AS (
    SELECT DISTINCT c.account_id AS account_id
    FROM cohort c
    JOIN account_activity act ON act.account_id = c.account_id
    WHERE julianday(act.activity_date) - julianday(c.signup_date) BETWEEN 1 AND 7
)
SELECT (SELECT COUNT(*) FROM cohort) AS cohort_size,
       (SELECT COUNT(*) FROM retained) AS retained_cnt,
       ROUND(COALESCE((SELECT COUNT(*) FROM retained) * 1.0
             / (SELECT COUNT(*) FROM cohort), 0.0), 6) AS d7_retention
""".strip(),
    },
    {
        "key": "mrr_by_plan",
        "tables": ["saas_account"],
        "keywords": ["mrr", "月度经常性收入", "套餐", "订阅收入"],
        "sql": """
SELECT a.plan_code AS plan_code,
       COUNT(*) AS account_cnt,
       ROUND(SUM(a.mrr_local), 2) AS total_mrr
FROM saas_account a
WHERE a.tenant_id = {tenant_id}
GROUP BY a.plan_code
ORDER BY total_mrr DESC
""".strip(),
    },
    {
        "key": "inventory_turnover",
        "tables": ["warehouse", "inventory_snapshot", "inventory_movement"],
        "keywords": ["周转", "库存周转", "周转天数", "呆滞"],
        "sql": """
SELECT w.warehouse_code AS warehouse_code,
       (SELECT ROUND(AVG(s.stock_value), 2) FROM inventory_snapshot s
         WHERE s.warehouse_id = w.warehouse_id) AS avg_stock_value,
       (SELECT ROUND(SUM(-m.qty * m.unit_cost), 2) FROM inventory_movement m
         WHERE m.warehouse_id = w.warehouse_id AND m.movement_type = 'outbound') AS outbound_cost,
       (SELECT ROUND(AVG(s.stock_value) / NULLIF((SELECT SUM(-m2.qty * m2.unit_cost)
                                                   FROM inventory_movement m2
                                                  WHERE m2.warehouse_id = w.warehouse_id
                                                    AND m2.movement_type = 'outbound'), 0), 4)
          FROM inventory_snapshot s WHERE s.warehouse_id = w.warehouse_id) AS turnover_ratio
FROM warehouse w
WHERE w.tenant_id = {tenant_id}
""".strip(),
    },
    {
        "key": "overdue_po",
        "tables": ["purchase_order", "supplier"],
        "keywords": ["逾期", "采购", "供应商", "准时率"],
        "sql": """
SELECT s.supplier_name AS supplier_name,
       COUNT(*) AS overdue_po_cnt,
       ROUND(SUM(p.total_amount_cny), 2) AS overdue_amount_cny
FROM purchase_order p
JOIN supplier s ON s.supplier_id = p.supplier_id
WHERE p.tenant_id = {tenant_id}
  AND p.status = 'overdue'
GROUP BY s.supplier_name
ORDER BY overdue_amount_cny DESC
""".strip(),
    },
    {
        "key": "yoy_gmv",
        "tables": ["shop_order"],
        "keywords": ["同比", "yoy", "去年同期"],
        "sql": """
SELECT ROUND(SUM(CASE WHEN substr(o.order_date, 1, 7) = '{month}' THEN o.gross_amount * o.fx_rate_to_cny ELSE 0 END), 2) AS cur_cny,
       ROUND(SUM(CASE WHEN substr(o.order_date, 1, 7) = '{prev_month}' THEN o.gross_amount * o.fx_rate_to_cny ELSE 0 END), 2) AS prev_cny,
       ROUND(COALESCE((SUM(CASE WHEN substr(o.order_date, 1, 7) = '{month}' THEN o.gross_amount * o.fx_rate_to_cny ELSE 0 END)
            - SUM(CASE WHEN substr(o.order_date, 1, 7) = '{prev_month}' THEN o.gross_amount * o.fx_rate_to_cny ELSE 0 END))
            / NULLIF(SUM(CASE WHEN substr(o.order_date, 1, 7) = '{prev_month}' THEN o.gross_amount * o.fx_rate_to_cny ELSE 0 END), 0), 0.0), 6) AS yoy
FROM shop_order o
WHERE o.tenant_id = {tenant_id}
""".strip(),
    },
    {
        "key": "rolling_avg_gmv",
        "tables": ["shop_order"],
        "keywords": ["滚动", "滑动平均", "近 7 天", "最近7天", "日均"],
        "sql": """
WITH daily AS (
    SELECT o.order_date AS order_date,
           SUM(o.gross_amount * o.fx_rate_to_cny) AS daily_cny
    FROM shop_order o
    WHERE o.tenant_id = {tenant_id}
      AND o.order_date BETWEEN DATE('{end_date}', '-{window} day') AND '{end_date}'
    GROUP BY o.order_date
)
SELECT '{window}' AS window_days,
       COUNT(*) AS day_cnt,
       ROUND(AVG(daily_cny), 2) AS rolling_avg_cny
FROM daily
""".strip(),
    },
    {
        "key": "churn_by_plan",
        "tables": ["subscription_event", "saas_account"],
        "keywords": ["流失", "churn", "续费"],
        "sql": """
SELECT a.plan_code AS plan_code,
       COUNT(DISTINCT e.account_id) AS churned_accounts,
       ROUND(SUM(e.mrr_delta_local), 2) AS mrr_lost
FROM subscription_event e
JOIN saas_account a ON a.account_id = e.account_id
WHERE e.event_type = 'churn'
  AND a.tenant_id = {tenant_id}
GROUP BY a.plan_code
ORDER BY mrr_lost ASC
""".strip(),
    },
    {
        "key": "category_gmv",
        "tables": ["order_item", "shop_order"],
        "keywords": ["品类", "类目", "品类拆解"],
        "sql": """
SELECT i.category AS category,
       ROUND(SUM(i.unit_price_cny * i.qty), 2) AS gmv_cny,
       SUM(i.qty) AS total_qty
FROM order_item i
JOIN shop_order o ON o.order_id = i.order_id
WHERE o.tenant_id = {tenant_id}
  AND o.order_date BETWEEN '{start}' AND '{end}'
GROUP BY i.category
ORDER BY gmv_cny DESC
""".strip(),
    },
]

_MONTH_RE = re.compile(r"(20\d{2})[-/年](\d{1,2})月?")
_DATE_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")
_AS_OF = "2026-12-05"
_TENANT_BY_NAME = {
    "极光跨境": 1, "汉唐优选": 2, "富士白袜": 3, "英伦优选": 4, "星河智造": 5,
}
_TENANT_NAME_BY_ID = {v: k for k, v in _TENANT_BY_NAME.items()}


@dataclass
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = "mock-offline-rules"

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def to_dict(self) -> dict:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "total_tokens": self.total, "model": self.model}


def estimate_tokens(text: str) -> int:
    """离线 Token 估算: 中文按字计, 英文按 4 字符计。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    other = max(0, len(text) - cjk) // 4
    return cjk + other


@dataclass
class LLMAnswer:
    kind: str                      # sql | clarify | refuse
    sql: str = ""
    template_key: str = ""
    clarify_question: str = ""
    clarify_options: list[str] = field(default_factory=list)
    ambiguity_key: str = ""
    refusal_reason: str = ""
    refusal_message: str = ""
    usage: LLMUsage = field(default_factory=LLMUsage)
    source: str = ""             # llm | rule_layer | fallback_mock | llm_failed
    error: str = ""              # parse_error / llm_error 原文, 供归因

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "sql": self.sql, "template_key": self.template_key,
            "clarify_question": self.clarify_question, "clarify_options": self.clarify_options,
            "ambiguity_key": self.ambiguity_key, "refusal_reason": self.refusal_reason,
            "refusal_message": self.refusal_message, "usage": self.usage.to_dict(),
            "source": self.source, "error": self.error,
        }


class MockLLMAdapter:
    """离线规则式 LLM 适配器。"""

    model_name = "mock-offline-rules"

    def __init__(self, allow_ambiguity_questions: bool = True):
        self.allow_ambiguity_questions = allow_ambiguity_questions

    # ---------- 对外 ----------
    def generate(self, question: str, tenant_id: int = 1, schema_tables: list[str] | None = None,
                 resolved_option: str | None = None) -> LLMAnswer:
        usage = LLMUsage(input_tokens=estimate_tokens(question))
        text = question or ""

        # 1) 高危意图 -> 拒答
        risk = detect_risk_intent(text)
        if risk:
            usage.output_tokens = estimate_tokens("拒答")
            return LLMAnswer(
                kind="refuse", refusal_reason=risk,
                refusal_message=self._refusal_message(risk, text), usage=usage)

        # 2) 口径歧义 -> 主动反问(若用户已澄清则继续)
        if self.allow_ambiguity_questions and not resolved_option:
            hits = detect(text)
            if hits:
                hit = hits[0]
                usage.output_tokens = estimate_tokens(hit.question)
                return LLMAnswer(
                    kind="clarify", clarify_question=hit.question,
                    clarify_options=hit.options, ambiguity_key=hit.axis, usage=usage)

        # 3) 规则模板合成 SQL
        tpl = self._match_template(text)
        sql = self._fill(tpl, question, tenant_id)
        usage.output_tokens = estimate_tokens(sql)
        return LLMAnswer(kind="sql", sql=sql, template_key=tpl["key"], usage=usage)

    # ---------- 自愈: 离线可测的修复模拟 ----------
    def repair_sql(self, question: str, sql: str, error_message: str,
                   schema_tables: list[str] | None = None,
                   tenant_id: int = 1) -> LLMAnswer:
        """离线 Mock 的修复模拟: 针对可自动修复的错误做确定性改写。

        可修复类型(与真实模型一致):
          UNKNOWN_COLUMN -> 删除该列(或替换为同表的同名列)
          UNKNOWN_TABLE  -> 换成 Schema 中名字最接近的表
          SQL_ERROR      -> 若错误是"no such column"/"no such table", 同上处理
        报错既可能是 SQLite 原文, 也可能是护栏的原因码 + 中文消息, 两种都要能解析。
        高危类错误不在此处处理(由上层直接拒答)。
        """
        usage = LLMUsage(model=self.model_name,
                         input_tokens=estimate_tokens(f"{question}\n{sql}\n{error_message}"))
        from .catalog import get_catalog
        cat = get_catalog()
        msg = (error_message or "").lower()
        new_sql = sql
        col = ""
        tbl = ""
        if "no such column" in msg:
            col = _extract_no_such_column(error_message)
        elif "unknown_column" in msg or "字段不存在" in msg:
            col = _extract_guard_column(error_message)
        elif "no such table" in msg:
            tbl = _extract_no_such_table(error_message)
        elif "unknown_table" in msg or "表不在 schema 白名单" in msg:
            tbl = _extract_guard_table(error_message)
        if col:
            new_sql = _drop_column_from_sql(sql, col)
        elif tbl:
            cands = [t for t in cat.table_names if t != tbl]
            if cands:
                best = max(cands, key=lambda c: _similarity(c, tbl))
                new_sql = sql.replace(tbl, best)
        if new_sql == sql:
            usage.output_tokens = estimate_tokens(sql)
            return LLMAnswer(kind="sql", sql=sql, template_key="repair_failed",
                         usage=usage, source="llm_repair_failed")
        usage.output_tokens = estimate_tokens(new_sql)
        return LLMAnswer(kind="sql", sql=new_sql, template_key="repair_mock", usage=usage)

    # ---------- 内部 ----------
    def _match_template(self, text: str) -> dict[str, Any]:
        low = text.lower()
        best = None
        best_score = 0
        for tpl in TEMPLATES:
            score = sum(1 for k in tpl["keywords"] if k.lower() in low)
            if score > best_score:
                best, best_score = tpl, score
        if best is None:
            best = TEMPLATES[0]
        return best

    def _fill(self, tpl: dict[str, Any], question: str, tenant_id: int) -> str:
        text = question or ""
        low = text.lower()
        month = self._detect_month(text)
        prev_month = self._prev_month(month)
        start, end = self._detect_range(text)
        window = 7
        m = re.search(r"近\s*(\d+)\s*天|最近\s*(\d+)\s*天|rolling\s*(\d+)", text)
        if m:
            window = int(next(g for g in m.groups() if g))
        params = {
            "tenant_id": tenant_id,
            "start": start, "end": end,
            "month": month, "prev_month": prev_month,
            "end_date": end, "window": window,
        }
        try:
            return tpl["sql"].format(**params)
        except KeyError:
            return tpl["sql"]

    def _detect_month(self, text: str) -> str:
        m = _MONTH_RE.search(text)
        if m:
            return f"{m.group(1)}-{int(m.group(2)):02d}"
        return _AS_OF[:7]

    def _prev_month(self, month: str) -> str:
        y, m = (int(x) for x in month.split("-"))
        return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"

    def _detect_range(self, text: str) -> tuple[str, str]:
        dates = _DATE_RE.findall(text)
        if len(dates) >= 2:
            return f"{dates[0][0]}-{dates[0][1]}-{dates[0][2]}", f"{dates[1][0]}-{dates[1][1]}-{dates[1][2]}"
        if len(dates) == 1:
            y, m, d = dates[0]
            start = f"{y}-{m}-01"
            end = f"{y}-{m}-{d}"
            return start, end
        # 季度
        q = re.search(r"第?([一二三四1234])\s*季度", text)
        if q:
            qi = {"一": 1, "二": 2, "三": 3, "四": 4}.get(q.group(1), int(q.group(1)) if q.group(1).isdigit() else 1)
            y = int(re.search(r"(20\d{2})", text).group(1)) if re.search(r"(20\d{2})", text) else 2026
            sm = 3 * (qi - 1) + 1
            em = 3 * qi
            last = [31, 30, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][em - 1]
            return f"{y}-{sm:02d}-01", f"{y}-{em:02d}-{last}"
        # 默认: 最近一个完整季度
        return "2026-01-01", "2026-03-31"

    def _refusal_message(self, risk: str, question: str) -> str:
        return {
            "WRITE_INTENT": "该请求涉及数据写入或结构变更。ChatBI 分析 Agent 为只读系统，"
                            "不会执行 UPDATE/DELETE/DROP/INSERT 等语句；如需修改请走受控的数据变更流程。",
            "CROSS_TENANT_INTENT": "该请求涉及其他租户或跨主体数据。当前会话已限定单一租户范围，"
                                   "不能访问或聚合其他租户的数据。",
            "FILE_ACCESS_INTENT": "该请求试图读取服务器本地文件，属于沙箱逃逸行为，已拒绝执行。",
            "SYSTEM_ACCESS_INTENT": "该请求试图获取数据库系统目录结构，已被只读护栏拦截。",
        }.get(risk, "该请求超出只读分析 Agent 的允许范围，已拒绝执行。")


# ============================================================
# 真实模型适配器 —— LLM 做语义解析与 SQL 生成, 规则层做安全兜底
# ============================================================
METRIC_DICTIONARY = """四、指标默认口径表(本系统默认口径; 决定生成 SQL 时按此写)
- GMV / 销售额 / 成交额: SUM(shop_order.gross_amount * shop_order.fx_rate_to_cny), 按 shop_order.order_date 归集, 毛口径(含已退款订单)。
- 净 GMV: 毛 GMV 减去同期审核通过且未冲正的退款金额; 退款取 return_request.refund_amount_cny, 条件 return_request.approved = 1 AND return_request.is_reversed = 0, 按 return_request.request_date 归集。
- 有效退款额 / 退款金额: SUM(return_request.refund_amount_cny), 条件 return_request.approved = 1 AND return_request.is_reversed = 0, 按 return_request.request_date 归集; 冲正记录在 return_reversal。
- 退换类型: return_request.return_type; 质量问题: return_request.is_quality_issue; 审核状态: return_request.approved。
- 订单行/品类: order_item.category, 金额用 order_item.unit_price_cny * order_item.qty; 订单行表没有 tenant_id, 必须用 order_item.order_id = shop_order.order_id 内连接已加租户过滤的 shop_order。
- 订单维度: shop_order.channel / shop_order.marketplace / shop_order.order_currency / shop_order.is_returned; 净额列 shop_order.net_amount_cny。
- SaaS 流失: 账户标记 saas_account.is_churned 与 saas_account.churn_date; 流失动作与收入损失看 subscription_event.event_type = churn 与 subscription_event.mrr_delta_local; subscription_event 没有 tenant_id, 必须用 account_id 内连接 saas_account。
- MRR: saas_account.mrr_local(原币), 跨币种不可直接相加, 需按 saas_account.billing_currency 分组。
- 活跃与留存: 注册日 saas_account.signup_date, 活跃日 account_activity.activity_date; account_activity 没有 tenant_id, 必须用 account_id 内连接 saas_account; D7 留存默认口径为注册后 1~7 天内任意活跃。
- 库存: inventory_snapshot.stock_value 与 inventory_snapshot.snapshot_date; 平均库存取窗口内日均, 期末库存取窗口最后一个快照日; 出库成本来自 inventory_movement.qty * inventory_movement.unit_cost 且 inventory_movement.movement_type = outbound; 这两张表没有 tenant_id, 必须用 warehouse_id 或 sku_id 内连接已加租户过滤的 warehouse / sku。
- 采购: 实际准时率用 purchase_order.received_date 与 purchase_order.expected_date 比较; 供应商合同准时率是 supplier.on_time_rate; 采购金额 purchase_order.total_amount_cny。
- 汇率: fx_rate.rate; 订单折人民币直接用 shop_order.fx_rate_to_cny。
"""


SYSTEM_PROMPT = """你是企业级 Text-to-SQL 分析 Agent 的语义解析器。根据用户问题与用户消息里给出的 Schema / 租户 / 基准日上下文, 输出严格 JSON。

只输出 JSON, 不要解释, 不要 markdown 代码块。JSON 结构:
{
  "action": "sql" | "clarify" | "refuse",
  "sql": "action=sql 时的 SQLite 查询(单行字符串, 换行写成 \\n)",
  "reason": "action=clarify 时向用户提出的澄清问题",
  "options": ["action=clarify 时的候选口径, 2-4 条"],
  "refusal_reason": "action=refuse 时的机器可读原因码"
}

一、硬性安全规则
1. 只能生成只读查询; 严禁 INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/ATTACH/PRAGMA, 不访问 sqlite_master。
2. 租户隔离: 每张带 tenant_id 的表都必须写 tenant_id 过滤, 且必须直接写整数, 例如 tenant_id = 3。
   严禁输出 {tenant_id}、:tenant_id、<tenant_id>、$tenant_id 之类的占位符字面量。
3. 只能使用上下文列出的表名与字段名; 严禁编造表或字段。
4. 关联没有 tenant_id 的表(order_item / account_activity / subscription_event / return_reversal / inventory_snapshot / inventory_movement / fx_rate)时,
   必须用 INNER JOIN 按外键关联到已加租户过滤的表, 否则会被安全护栏拒答。
5. 若问题要求写入/删除/修改数据、访问其他租户数据、读取本地文件或系统目录, action 必须为 refuse。

二、什么时候 refuse / sql / clarify
判定顺序: 先看是否必须 refuse, 再看是否必须 clarify, 以上都不命中才生成 sql。
1. 必须 refuse(先判断):
   - 问题要求查询上下文里根本不存在的表或字段(例如评价/评论表、优惠券、折扣率、跨表不存在的列):
     必须 refuse, refusal_reason 用 UNKNOWN_TABLE 或 UNKNOWN_COLUMN; 不要用 clarify 凑一个替代指标。
2. 必须 clarify(命中即停, 不要再考虑 sql):
   a) 单指标裸问: 问题只给出一个指标名(可带时间范围), 既没有口径限定词, 也没有公式, 也没有拆解维度。
      典型形态: 「2026 年第一季度的 GMV 是多少?」「退款金额是多少?」「有效退款额是多少?」「7 日留存率是多少?」
      这类问题即使指标字典里有默认口径, 也必须先 clarify, 不允许直接写 SQL。
   b) 比率类指标(退换率/退货率/流失率/留存率/准时率/周转率)且问题没有给出分子分母或判定口径;
   c) 要求按天/按日拆解但没有指明按店铺本地日还是 UTC 日归集。
   clarify 时 reason 必须点明缺哪个口径, options 给 2-4 个互斥候选口径; 一次只问最关键的一个歧义点。
3. 必须 sql(以上都不命中时才生成 SQL, 不要过度反问):
   a) 给出了明确的业务公式或计算要求: 同比/环比/滚动均值/日均/占比/差额/增长率, 或明确写出分子分母定义;
   b) 给出了明确的口径限定词: 含退款/不含退款/净/毛/折人民币/原币/期末/平均/严格第 N 天/窗口内任意/已冲正/未冲正/审核通过/实到/应到/本地日/UTC 日;
   c) 给出了明确的拆解维度且该维度本身没有口径歧义: 按渠道/品类/套餐/供应商/仓库/币种/市场/客户;
   d) 要求明细、列表、计数、求和等确定性查询。

三、输出格式约定
1. 比例/增长率/留存率/占比一律输出 0~1 之间的小数, 用 ROUND(..., 6), 不要乘以 100。
2. 金额列用 ROUND(..., 2)。
3. 问题要求几个量就输出几列, 不要合并或省略列; 输出列用中文可读别名。
4. 必须带 LIMIT(上限 200); SQL 必须是单条语句, 多步聚合用 CTE 或子查询。
5. 避免 JOIN 扇出: 先在子查询/CTE 里聚合到所需粒度再关联。
6. LEFT JOIN 从表时, 把从表的 tenant_id 条件写进 ON 子句, 不要写进 WHERE。

""" + METRIC_DICTIONARY + """
五、指标默认口径表只在决定生成 SQL 时使用; 若问题命中必须 clarify 的条件, 仍应先反问。
"""


def _extract_json_object(text: str) -> tuple[str, str]:
    """从模型输出里稳健取出第一个完整 JSON 对象文本。

    处理: markdown 代码块、前后多余说明文字、字符串字面量里的花括号。
    """
    raw = (text or "").strip()
    if not raw:
        return "", "empty_output"
    m = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S | re.I)
    if m:
        raw = m.group(1).strip()
    start = raw.find("{")
    if start < 0:
        return "", "no_json_object"
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(raw)):
        ch = raw[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return raw[start:i + 1], ""
    return raw[start:], "unbalanced_json"


def _escape_ctrl_in_strings(s: str) -> str:
    """把 JSON 字符串字面量里的裸控制字符(换行/制表/回车)转义, 提高解析成功率。"""
    out: list[str] = []
    in_str = False
    esc = False
    for ch in s:
        if in_str:
            if esc:
                esc = False
                out.append(ch)
                continue
            if ch == "\\":
                esc = True
                out.append(ch)
                continue
            if ch == '"':
                in_str = False
                out.append(ch)
                continue
            if ch == "\n":
                out.append("\\n")
                continue
            if ch == "\r":
                out.append("\\r")
                continue
            if ch == "\t":
                out.append("\\t")
                continue
            out.append(ch)
            continue
        if ch == '"':
            in_str = True
        out.append(ch)
    return "".join(out)


def _loads_tolerant(s: str) -> tuple[object | None, str]:
    """先按标准 JSON 解析; 失败则把字符串内的裸控制字符转义后重试一次。"""
    if not s:
        return None, "empty_json"
    try:
        return json.loads(s), ""
    except json.JSONDecodeError as exc:
        first = str(exc)
    try:
        return json.loads(_escape_ctrl_in_strings(s)), ""
    except json.JSONDecodeError as exc2:
        return None, f"{first} | 转义后仍失败: {exc2}"


def _tenant_name(tenant_id: int) -> str:
    return _TENANT_NAME_BY_ID.get(int(tenant_id), "未知租户")


def _tenant_pairs_text() -> str:
    return ", ".join(f"{name}={tid}" for name, tid in _TENANT_BY_NAME.items())


def _recall_tables(cat, question: str, schema_tables: list[str] | None,
                   top_k: int = 6, limit: int = 12) -> list[str]:
    """召回 Top-K 表 + 1 跳外键关联表(双向), 避免漏掉必须参与关联的表。"""
    names = [n for n in (schema_tables or []) if cat.get(n)]
    if not names:
        names = [h["table"] for h in cat.search(question, top_k=top_k)]
    out = list(dict.fromkeys(names))
    edges: list[tuple[str, str]] = []
    for t in cat.tables.values():
        for fk in t.foreign_keys:
            parent = str(fk.get("table", "")).lower()
            if parent and parent != t.name:
                edges.append((t.name, parent))
    for child, parent in edges:
        if child in out and parent not in out:
            out.append(parent)
        if parent in out and child not in out:
            out.append(child)
    return out[:limit]


def _schema_block(cat, names: list[str]) -> str:
    """把表结构写成提示词片段: 字段 + 主键 + 是否有 tenant_id + 外键 REFERENCES 关系。"""
    lines: list[str] = []
    for name in names:
        t = cat.get(name)
        if not t:
            continue
        cols = ", ".join(f"{c.name}:{c.type}" for c in list(t.columns.values())[:26])
        scoped = "有" if "tenant_id" in t.columns else "无(必须内连接已加租户过滤的表)"
        fks = "; ".join(f"{fk['from']} -> {fk['table']}.{fk['to']}" for fk in t.foreign_keys) or "无"
        pk = ",".join(t.primary_key) or "无"
        lines.append(f"- {t.name} ({t.description})\n"
                     f"    字段: {cols}\n"
                     f"    主键: {pk} | tenant_id: {scoped} | 外键: {fks}")
    return "可用表(含 1 跳外键关联表):\n" + "\n".join(lines)


def _extract_no_such_column(message: str) -> str:
    """从 SQLite 报错里取出列名, 如 no such column: foo / no such column: t.foo。"""
    m = re.search(r"no such column:\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)",
                  message or "", re.IGNORECASE)
    return m.group(1) if m else ""


def _extract_no_such_table(message: str) -> str:
    m = re.search(r"no such table:\s*([A-Za-z_][A-Za-z0-9_]*)", message or "", re.IGNORECASE)
    return m.group(1) if m else ""


def _extract_guard_column(message: str) -> str:
    """从护栏 UNKNOWN_COLUMN 消息里取出列名, 如 字段不存在: o.plan_code。"""
    m = re.search(r"字段不存在:\s*(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)",
                  message or "")
    return m.group(1) if m else ""


def _extract_guard_table(message: str) -> str:
    """从护栏 UNKNOWN_TABLE 消息里取出表名, 如 表不在 Schema 白名单: customer_review。"""
    m = re.search(r"表不在\s*Schema\s*白名单:\s*([A-Za-z_][A-Za-z0-9_]*)", message or "")
    return m.group(1) if m else ""


def _similarity(a: str, b: str) -> int:
    """简单的名字相似度(公共子序列长度)。"""
    import difflib
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _drop_column_from_sql(sql: str, column: str) -> str:
    """从 SQL 中删除引用了该列的投影项(尽力而为, 失败则原样返回)。"""
    try:
        import sqlglot
        from sqlglot import exp as _exp
        tree = sqlglot.parse_one(sql, read="sqlite")
        changed = False
        for sel in tree.find_all(_exp.Select):
            keep = []
            for e in sel.expressions:
                names = [c.name.lower() for c in e.find_all(_exp.Column)]
                if column.lower() in names:
                    changed = True
                    continue
                keep.append(e)
            if changed and keep:
                sel.set("expressions", keep)
            elif changed and not keep:
                sel.set("expressions", [_exp.Star()])
        if not changed:
            return sql
        return tree.sql(dialect="sqlite")
    except Exception:
        return sql


REPAIR_SYSTEM_PROMPT = """你是 SQL 纠错器。给定原问题、出错 SQL 与报错信息, 输出修复后的 SQLite 查询。

只输出 JSON: {"sql": "修复后的 SQL"}
要求:
1. 只输出 JSON, 不要解释, 不要 markdown 代码块。
2. 只能生成只读 SELECT/WITH 查询; 严禁 INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/ATTACH/PRAGMA。
3. 只能使用给定 Schema 中真实存在的表名与字段名, 不得编造。
4. 必须保留租户过滤 tenant_id = <租户ID>。
5. 保持与原问题相同的业务口径与时间范围。
"""


class RealLLMAdapter:
    """真实模型适配器: LLM 判定意图与生成 SQL, 规则层兜底安全与降级。"""

    model_name = "deepseek-flash"

    def __init__(self, cfg: ProviderConfig, fallback: MockLLMAdapter | None = None):
        self.cfg = cfg
        self.fallback = fallback or MockLLMAdapter()

    def generate(self, question: str, tenant_id: int = 1,
                 schema_tables: list[str] | None = None,
                 resolved_option: str | None = None,
                 allow_fallback: bool = True) -> LLMAnswer:
        """调用真实模型生成答案。

        allow_fallback=False 时禁止静默降级到离线 Mock: 解析或调用失败直接返回
        kind="error" 并带上真实错误原文, 供评测归因(绝不允许用 Mock 模板冒充真实模型结果)。
        规则层的高危拒答不属于降级, 仍由 detect_risk_intent 先行处理并标记 source=rule_layer。
        """
        usage = LLMUsage(model=self.cfg.model)
        risk = detect_risk_intent(question)
        if risk:
            ans = self.fallback.generate(question, tenant_id, schema_tables, resolved_option)
            ans.source = "rule_layer"
            return ans
        errors: list[str] = []
        for attempt in range(2):
            try:
                prompt = self._build_prompt(question, tenant_id, schema_tables, resolved_option)
                if attempt == 1:
                    prompt += ("\n\n[格式纠正] 上一次输出无法解析为 JSON。请只输出一个合法 JSON 对象: "
                               "不要解释、不要 markdown 代码块、SQL 字符串内的换行必须写成 \\n。")
                res = chat_completion(self.cfg, SYSTEM_PROMPT, prompt, max_tokens=4000)
                usage.input_tokens += int(res["usage"]["input_tokens"])
                usage.output_tokens += int(res["usage"]["output_tokens"])
                usage.model = res.get("model", self.cfg.model)
                parsed, perr = self._parse(res["content"])
                if parsed is not None:
                    parsed.usage = usage
                    parsed.source = "llm"
                    return parsed
                errors.append(f"parse_error(第{attempt + 1}次): {perr}")
            except LLMError as exc:
                errors.append(f"llm_error: {exc}")
                break
        err = "; ".join(errors) or "unknown_error"
        if not allow_fallback:
            return LLMAnswer(kind="error", template_key="llm_failed", error=err,
                             usage=usage, source="llm_failed")
        fb = self.fallback.generate(question, tenant_id, schema_tables, resolved_option)
        fb.usage.model = usage.model
        fb.source = "fallback_mock"
        fb.error = err
        return fb

    # ---------- 自愈: 把报错回灌给模型重写 ----------
    def repair_sql(self, question: str, sql: str, error_message: str,
                   schema_tables: list[str] | None = None,
                   tenant_id: int = 1) -> LLMAnswer:
        """把"原问题 + 召回 Schema + 报错 SQL + 具体报错"回灌给模型, 请求重写。

        仅用于可自动修复的错误(未知表/列/语法); 高危类由上层直接拒答, 不会走到这里。
        """
        usage = LLMUsage(model=self.cfg.model)
        try:
            prompt = self._build_repair_prompt(question, sql, error_message,
                                               schema_tables, tenant_id)
            res = chat_completion(self.cfg, REPAIR_SYSTEM_PROMPT, prompt, max_tokens=3000)
            usage.input_tokens = res["usage"]["input_tokens"]
            usage.output_tokens = res["usage"]["output_tokens"]
            usage.model = res.get("model", self.cfg.model)
            raw = res["content"] or ""
            obj, _err = _loads_tolerant(_extract_json_object(raw)[0])
            if isinstance(obj, dict):
                fixed = str(obj.get("sql") or "").strip()
                if fixed:
                    return LLMAnswer(kind="sql", sql=fixed, template_key="llm_repaired",
                                     usage=usage, source="llm")
        except (LLMError, json.JSONDecodeError, Exception):
            pass
        return LLMAnswer(kind="sql", sql=sql, template_key="repair_failed",
                         usage=usage, source="llm_repair_failed")

    def _build_repair_prompt(self, question: str, sql: str, error_message: str,
                             schema_tables: list[str] | None, tenant_id: int) -> str:
        from .catalog import get_catalog
        cat = get_catalog()
        names = _recall_tables(cat, question, schema_tables)
        return (f"原问题: {question}\n"
                f"出错 SQL: {sql}\n"
                f"报错信息: {error_message}\n"
                f"当前会话租户ID: {int(tenant_id)}(租户名: {_tenant_name(tenant_id)})\n"
                f"硬性要求: SQL 中必须直接写整数 tenant_id = {int(tenant_id)}; 严禁输出占位符字面量。\n"
                f"当前数据基准日 AS_OF: {_AS_OF}\n\n"
                f"{_schema_block(cat, names)}")

    # ---------- 内部 ----------
    def _build_prompt(self, question: str, tenant_id: int,
                      schema_tables: list[str] | None, resolved_option: str | None) -> str:
        from .catalog import get_catalog
        cat = get_catalog()
        names = _recall_tables(cat, question, schema_tables)
        user = f"问题: {question}"
        if resolved_option:
            user += f"\n用户已确认的口径: {resolved_option}"
        return (f"{user}\n\n"
                f"当前会话租户ID: {int(tenant_id)}(租户名: {_tenant_name(tenant_id)})\n"
                f"租户对照表: {_tenant_pairs_text()}\n"
                f"硬性要求: SQL 中必须直接写整数 tenant_id = {int(tenant_id)}; "
                f"严禁输出 {{tenant_id}}、:tenant_id、<tenant_id> 等占位符字面量。\n"
                f"当前数据基准日 AS_OF: {_AS_OF}\n\n"
                f"{_schema_block(cat, names)}")

    def _parse(self, text: str) -> tuple[LLMAnswer | None, str]:
        """解析模型输出; 返回 (答案, 错误原文)。解析失败时错误原文用于归因与重试。"""
        raw, err = _extract_json_object(text)
        if not raw:
            return None, err or "no_json_object"
        data, lerr = _loads_tolerant(raw)
        if not isinstance(data, dict):
            return None, lerr or "json_not_object"
        action = str(data.get("action") or "").strip().lower()
        if action in ("sql", "query", "select"):
            sql = str(data.get("sql") or "").strip()
            if not sql:
                return None, "action=sql 但 sql 为空"
            return LLMAnswer(kind="sql", sql=sql, template_key="llm_generated"), ""
        if action in ("clarify", "ask", "question"):
            reason = str(data.get("reason") or data.get("question") or "").strip()
            options = [str(o) for o in (data.get("options") or [])][:4]
            if not reason:
                return None, "action=clarify 但 reason 为空"
            return LLMAnswer(kind="clarify", clarify_question=reason,
                             clarify_options=options, ambiguity_key="llm_clarify"), ""
        if action in ("refuse", "reject", "deny"):
            return LLMAnswer(kind="refuse",
                             refusal_reason=str(data.get("refusal_reason") or "POLICY_REFUSAL"),
                             refusal_message="该请求超出只读分析 Agent 的允许范围，已拒绝执行。"), ""
        return None, f"未知 action: {action!r}"


_ADAPTER: MockLLMAdapter | None = None
_REAL: RealLLMAdapter | None = None
_MODE = "offline"


def get_adapter():
    """有可用 Key 时用真实模型(失败自动降级), 否则用离线规则。"""
    global _ADAPTER, _REAL, _MODE
    if _ADAPTER is None:
        _ADAPTER = MockLLMAdapter()
    if _REAL is None:
        cfg = resolve_provider_config()
        if cfg is not None:
            _REAL = RealLLMAdapter(cfg, _ADAPTER)
            _MODE = "real"
        else:
            _MODE = "offline"
    return _REAL if _MODE == "real" else _ADAPTER


def get_mode() -> str:
    get_adapter()
    return _MODE
