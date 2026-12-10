"""Mock BI / ERP 导出工具 —— 模拟企业内 BI 看板与 ERP 单据的导出能力.

背景:
  企业 ChatBI 落地时, 除直接写 SQL 外, 常需要从既有 BI 数据集或 ERP 单据系统
  导出底稿。本模块提供只读的模拟导出工具, 不依赖外部系统:
    * BI 工具: 预置经营看板数据集(按业务域聚合的指标卡)。
    * ERP 工具: 采购订单与库存流水等单据级导出。

所有导出都走同一套只读沙盒与护栏, 不引入第二条取数路径。

导出格式: csv(带 UTF-8 BOM) / json / md
"""
from __future__ import annotations

import csv
import io
import json
import time
from dataclasses import dataclass
from typing import Any

from .guard import get_guard
from .sandbox import get_sandbox

BI_DATASETS: dict[str, dict[str, Any]] = {
    "ecommerce_gmv_overview": {
        "title": "跨境电商经营总览",
        "domain": "ecommerce_returns",
        "description": "按渠道拆解的 GMV(折人民币)、订单量与客单价",
        "sql": """
SELECT o.channel AS channel,
       ROUND(SUM(o.gross_amount * o.fx_rate_to_cny), 2) AS gmv_cny,
       COUNT(*) AS order_cnt,
       ROUND(SUM(o.gross_amount * o.fx_rate_to_cny) / COUNT(*), 2) AS avg_order_cny,
       COUNT(DISTINCT o.customer_id) AS customer_cnt
FROM shop_order o
WHERE o.tenant_id = {tenant_id}
  AND o.order_date BETWEEN '{start}' AND '{end}'
GROUP BY o.channel
ORDER BY gmv_cny DESC
""".strip(),
    },
    "ecommerce_return_funnel": {
        "title": "退换货漏斗与原因分布",
        "domain": "ecommerce_returns",
        "description": "退单量、审核通过量、有效退款额与质量问题占比",
        "sql": """
SELECT r.reason_code AS reason_code,
       COUNT(*) AS return_cnt,
       SUM(r.approved) AS approved_cnt,
       SUM(r.is_quality_issue) AS quality_cnt,
       ROUND(SUM(CASE WHEN r.is_reversed = 0 THEN r.refund_amount_cny ELSE 0 END), 2) AS effective_refund_cny
FROM return_request r
WHERE r.tenant_id = {tenant_id}
  AND r.request_date BETWEEN '{start}' AND '{end}'
GROUP BY r.reason_code
ORDER BY return_cnt DESC, reason_code ASC
""".strip(),
    },
    "saas_retention_cohort": {
        "title": "SaaS 注册留存与 MRR",
        "domain": "saas_retention",
        "description": "按注册月的账户数、MRR 与流失数",
        "sql": """
SELECT substr(a.signup_date, 1, 7) AS signup_month,
       COUNT(*) AS account_cnt,
       ROUND(SUM(a.mrr_local), 2) AS mrr_local,
       SUM(a.is_churned) AS churned_cnt
FROM saas_account a
WHERE a.tenant_id = {tenant_id}
GROUP BY signup_month
ORDER BY signup_month DESC
""".strip(),
    },
    "supply_chain_turnover": {
        "title": "库存周转与呆滞",
        "domain": "supply_chain",
        "description": "各仓平均库存货值、出库成本与平均库龄",
        "sql": """
SELECT w.warehouse_code AS warehouse_code,
       (SELECT ROUND(AVG(s.stock_value), 2) FROM inventory_snapshot s
         WHERE s.warehouse_id = w.warehouse_id) AS avg_stock_value,
       (SELECT ROUND(SUM(-m.qty * m.unit_cost), 2) FROM inventory_movement m
         WHERE m.warehouse_id = w.warehouse_id AND m.movement_type = 'outbound') AS outbound_cost,
       (SELECT ROUND(AVG(s.age_days_avg), 2) FROM inventory_snapshot s
         WHERE s.warehouse_id = w.warehouse_id) AS avg_age_days
FROM warehouse w
WHERE w.tenant_id = {tenant_id}
ORDER BY avg_stock_value DESC
""".strip(),
    },
}

ERP_DOCUMENTS: dict[str, dict[str, Any]] = {
    "purchase_order": {
        "title": "采购订单单据",
        "domain": "supply_chain",
        "description": "采购单头 + 供应商 + 履约状态",
        "sql": """
SELECT p.po_id AS po_id,
       p.po_date AS po_date,
       w.warehouse_code AS warehouse_code,
       s.supplier_name AS supplier_name,
       p.status AS status,
       p.currency AS currency,
       ROUND(p.total_amount_cny, 2) AS total_amount_cny,
       p.lead_time_days AS lead_time_days,
       CASE WHEN p.received_date IS NULL THEN NULL
            WHEN p.received_date <= p.expected_date THEN 'ontime'
            ELSE 'late' END AS delivery_status
FROM purchase_order p
JOIN warehouse w ON w.warehouse_id = p.warehouse_id
JOIN supplier s ON s.supplier_id = p.supplier_id
WHERE p.tenant_id = {tenant_id}
  AND p.po_date BETWEEN '{start}' AND '{end}'
ORDER BY p.po_date DESC, p.po_id DESC
""".strip(),
    },
    "inventory_movement": {
        "title": "出入库流水单据",
        "domain": "supply_chain",
        "description": "逐笔出入库流水(出库为负)",
        "sql": """
SELECT m.movement_date AS movement_date,
       w.warehouse_code AS warehouse_code,
       k.sku_code AS sku_code,
       m.movement_type AS movement_type,
       ROUND(m.qty, 2) AS qty,
       ROUND(m.unit_cost, 2) AS unit_cost,
       m.reference_type AS reference_type,
       m.reference_id AS reference_id
FROM inventory_movement m
JOIN warehouse w ON w.warehouse_id = m.warehouse_id
JOIN sku k ON k.sku_id = m.sku_id
WHERE w.tenant_id = {tenant_id}
  AND m.movement_date BETWEEN '{start}' AND '{end}'
ORDER BY m.movement_date DESC, m.movement_id DESC
""".strip(),
    },
    "return_request": {
        "title": "退换货单据",
        "domain": "ecommerce_returns",
        "description": "退换货申请单头 + 结算状态 + 冲正标记",
        "sql": """
SELECT r.return_id AS return_id,
       r.request_date AS request_date,
       o.order_no AS order_no,
       o.channel AS channel,
       r.return_type AS return_type,
       r.reason_code AS reason_code,
       r.approved AS approved,
       r.is_reversed AS is_reversed,
       ROUND(r.refund_amount_cny, 2) AS refund_amount_cny,
       r.settle_status AS settle_status
FROM return_request r
JOIN shop_order o ON o.order_id = r.order_id
WHERE r.tenant_id = {tenant_id}
  AND r.request_date BETWEEN '{start}' AND '{end}'
ORDER BY r.request_date DESC, r.return_id DESC
""".strip(),
    },
}


@dataclass
class ExportResult:
    ok: bool
    title: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    format: str
    error: str = ""
    duration_ms: float = 0.0

    def to_dict(self) -> dict:
        return {"ok": self.ok, "title": self.title, "columns": self.columns,
                "rows": self.rows, "row_count": self.row_count,
                "format": self.format, "error": self.error,
                "duration_ms": round(self.duration_ms, 3)}


def render(columns: list[str], rows: list[list[Any]], fmt: str) -> str:
    """把结果集渲染成目标格式的文本。"""
    if fmt == "json":
        return json.dumps([dict(zip(columns, r)) for r in rows], ensure_ascii=False, indent=2)
    if fmt == "md":
        out = ["| " + " | ".join(columns) + " |",
               "|" + "|".join(["---"] * len(columns)) + "|"]
        for r in rows:
            out.append("| " + " | ".join("" if v is None else str(v) for v in r) + " |")
        return "\n".join(out)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    writer.writerows(rows)
    return buf.getvalue()


def _export_from(catalog: dict, key: str, kind: str, tenant_id: int, start: str,
                 end: str, fmt: str, max_rows: int) -> ExportResult:
    t0 = time.perf_counter()
    spec = catalog.get(key)
    if spec is None:
        return ExportResult(False, "", [], [], 0, fmt,
                             error=f"未知的{kind}数据集: {key}")
    if fmt not in ("csv", "json", "md"):
        return ExportResult(False, spec["title"], [], [], 0, fmt,
                             error=f"不支持的导出格式: {fmt}")
    sql = spec["sql"].format(tenant_id=int(tenant_id), start=start, end=end)
    guard = get_guard(tenant_id=tenant_id)
    g = guard.check(sql, tenant_id=tenant_id)
    if not g.allowed:
        return ExportResult(False, spec["title"], [], [], 0, fmt,
                             error=f"护栏拦截({g.reason_code}): {g.message}",
                             duration_ms=(time.perf_counter() - t0) * 1000)
    res = get_sandbox().execute(sql, max_rows=max_rows)
    if not res.ok:
        return ExportResult(False, spec["title"], [], [], 0, fmt,
                             error=f"执行失败: {res.error}",
                             duration_ms=(time.perf_counter() - t0) * 1000)
    return ExportResult(True, spec["title"], res.columns, res.rows, res.row_count, fmt,
                         duration_ms=(time.perf_counter() - t0) * 1000)


def export_bi(dataset: str, tenant_id: int, start: str, end: str,
              fmt: str = "csv", max_rows: int = 2000) -> ExportResult:
    """导出 BI 看板数据集。"""
    return _export_from(BI_DATASETS, dataset, "BI", tenant_id, start, end, fmt, max_rows)


def export_erp(document: str, tenant_id: int, start: str, end: str,
               fmt: str = "csv", max_rows: int = 2000) -> ExportResult:
    """导出 ERP 单据。"""
    return _export_from(ERP_DOCUMENTS, document, "ERP", tenant_id, start, end, fmt, max_rows)


def list_catalog() -> dict:
    """列出全部可导出的 BI 数据集与 ERP 单据。"""
    def _items(cat: dict, kind: str) -> list[dict]:
        return [{"key": k, "kind": kind, "title": v["title"],
                 "domain": v["domain"], "description": v["description"]}
                for k, v in cat.items()]
    return {"bi": _items(BI_DATASETS, "bi"), "erp": _items(ERP_DOCUMENTS, "erp")}
