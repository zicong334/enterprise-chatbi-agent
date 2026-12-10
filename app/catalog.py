"""Schema 目录与检索器 —— 从真实 SQLite 读取元数据, 提供表/列画像与关键词检索.

设计要点:
  * 元数据只来自 SQLite 自身 (PRAGMA table_info / foreign_key_list / row 统计),
    不硬编码表结构, 避免与真实库漂移。
  * 中英文业务别名表用于把自然语言问题映射到候选表(检索器打分)。
  * 该目录同时被 SQL 只读护栏用作"表/列白名单", 二者共用同一事实源。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "data", "chatbi.db")

# ---------- 业务语义别名(中文问题 -> 表/字段) ----------
TABLE_ALIASES: dict[str, tuple[str, ...]] = {
    "tenant": ("租户", "商户", "客户主体", "tenant"),
    "fx_rate": ("汇率", "币种", "外汇", "折算", "exchange rate", "fx"),
    "shop_order": ("订单", "下单", "成交", "交易额", "order", "gmv", "销售额"),
    "order_item": ("订单行", "商品明细", "品类", "item", "sku 明细"),
    "return_request": ("退单", "退货", "退款申请", "换货", "售后", "return", "refund"),
    "return_reversal": ("冲正", "退单撤销", "反冲", "reversal", "撤销退款"),
    "saas_account": ("账户", "账号", "订阅账户", "客户", "account", "租户账户"),
    "account_activity": ("活跃", "使用行为", "留存", "activity", "会话"),
    "subscription_event": ("订阅事件", "续费", "升级", "降级", "流失", "churn", "renewal"),
    "warehouse": ("仓库", "仓", "仓储", "warehouse", "库存地点"),
    "sku": ("物料", "商品档案", "sku", "产品"),
    "inventory_snapshot": ("库存快照", "结存", "现存量", "snapshot", "库存周转"),
    "inventory_movement": ("出入库", "流水", "领用", "入库", "movement", "库存变动"),
    "purchase_order": ("采购单", "采购订单", "补货", "po", "purchase"),
    "supplier": ("供应商", "供货商", "vendor", "supplier"),
}

COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "tenant_id": ("租户", "tenant"),
    "order_date": ("下单日期", "下单日", "订单日期"),
    "order_ts_utc": ("下单时刻", "utc 时间"),
    "order_ts_local": ("本地时间", "店铺时间"),
    "order_currency": ("订单币种", "原币"),
    "fx_rate_to_cny": ("折人民币汇率", "汇率"),
    "gross_amount": ("订单金额", "毛额", "gmv"),
    "net_amount_cny": ("净收入", "折人民币净额"),
    "return_type": ("退换类型", "退款类型"),
    "reason_code": ("退货原因", "原因"),
    "is_quality_issue": ("质量问题", "是否质量问题"),
    "approved": ("是否通过", "审核通过"),
    "refund_amount": ("退款金额", "退款额"),
    "refund_amount_cny": ("退款金额折人民币",),
    "days_since_delivery": ("签收天数", "距签收天数"),
    "is_reversed": ("是否冲正", "冲正标记"),
    "settled_date": ("到账日期", "结算日期", "退款日期"),
    "settle_amount": ("到账金额", "实退金额"),
    "settle_status": ("结算状态", "退款状态"),
    "plan_code": ("套餐", "订阅计划"),
    "signup_date": ("注册日期", "开户日期", "注册日"),
    "churn_date": ("流失日期",),
    "is_churned": ("是否流失",),
    "mrr_local": ("月度经常性收入", "mrr", "月收入"),
    "mrr_delta_local": ("收入变动", "mrr 变化"),
    "event_type": ("事件类型", "订阅事件"),
    "activity_date": ("活跃日期", "使用日期"),
    "session_count": ("会话数",),
    "on_hand_qty": ("现存量", "在库数量"),
    "available_qty": ("可用量",),
    "in_transit_qty": ("在途量",),
    "stock_value": ("库存金额", "货值"),
    "age_days_avg": ("平均库龄", "库龄"),
    "movement_type": ("出入库类型", "流水类型"),
    "qty": ("数量",),
    "status": ("状态",),
    "lead_time_days": ("前置期", "交付周期"),
    "expected_date": ("预计到货日", "应到日期"),
    "received_date": ("实际到货日", "收货日期"),
    "total_amount_cny": ("采购金额折人民币",),
    "on_time_rate": ("准时交付率",),
    "unit_cost": ("单位成本", "单价"),
    "category": ("品类", "类别"),
    "channel": ("渠道",),
    "marketplace": ("市场", "站点"),
    "reason": ("原因",),
}

DOMAIN_OF = {
    "tenant": "shared", "fx_rate": "shared",
    "shop_order": "ecommerce_returns", "order_item": "ecommerce_returns",
    "return_request": "ecommerce_returns", "return_reversal": "ecommerce_returns",
    "saas_account": "saas_retention", "account_activity": "saas_retention",
    "subscription_event": "saas_retention",
    "warehouse": "supply_chain", "sku": "supply_chain",
    "inventory_snapshot": "supply_chain", "inventory_movement": "supply_chain",
    "purchase_order": "supply_chain", "supplier": "supply_chain",
}

DOMAIN_LABEL = {
    "shared": "公共维度",
    "ecommerce_returns": "跨境电商退换货",
    "saas_retention": "SaaS 订阅留存",
    "supply_chain": "供应链库存周转",
}


@dataclass
class ColumnMeta:
    name: str
    type: str
    notnull: bool
    pk: bool
    description: str = ""
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"name": self.name, "type": self.type, "notnull": self.notnull,
                "pk": self.pk, "description": self.description, "aliases": list(self.aliases)}


@dataclass
class TableMeta:
    name: str
    description: str
    domain: str
    columns: dict[str, ColumnMeta] = field(default_factory=dict)
    primary_key: tuple[str, ...] = ()
    foreign_keys: tuple[dict, ...] = ()
    row_count: int = 0
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "name": self.name, "description": self.description, "domain": self.domain,
            "domain_label": DOMAIN_LABEL.get(self.domain, self.domain),
            "columns": [c.to_dict() for c in self.columns.values()],
            "primary_key": list(self.primary_key),
            "foreign_keys": list(self.foreign_keys),
            "row_count": self.row_count,
            "aliases": list(self.aliases),
        }


class SchemaCatalog:
    """从真实 SQLite 库反射出的 Schema 目录。"""

    def __init__(self, db_path: str = DEFAULT_DB):
        self.db_path = db_path
        self.tables: dict[str, TableMeta] = {}
        self._load()

    # ---------- 加载 ----------
    def _load(self) -> None:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for tname in names:
            cols: dict[str, ColumnMeta] = {}
            pk: list[str] = []
            for r in conn.execute(f'PRAGMA table_info("{tname}")'):
                cname = r["name"]
                is_pk = bool(r["pk"])
                if is_pk:
                    pk.append(cname)
                cols[cname] = ColumnMeta(
                    name=cname, type=(r["type"] or "").upper(), notnull=bool(r["notnull"]), pk=is_pk,
                    description=_describe_column(cname), aliases=COLUMN_ALIASES.get(cname, ()),
                )
            fks = []
            for r in conn.execute(f'PRAGMA foreign_key_list("{tname}")'):
                fks.append({"from": r["from"], "table": r["table"], "to": r["to"]})
            try:
                rc = conn.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0]
            except sqlite3.Error:
                rc = 0
            self.tables[tname] = TableMeta(
                name=tname, description=_describe_table(tname), domain=DOMAIN_OF.get(tname, "shared"),
                columns=cols, primary_key=tuple(pk), foreign_keys=tuple(fks), row_count=int(rc),
                aliases=TABLE_ALIASES.get(tname, ()),
            )
        conn.close()

    # ---------- 查询接口 ----------
    @property
    def table_names(self) -> list[str]:
        return sorted(self.tables)

    def has_table(self, name: str) -> bool:
        return name.lower() in self.tables

    def get(self, name: str) -> TableMeta | None:
        return self.tables.get(name.lower())

    def columns_of(self, table: str) -> set[str]:
        t = self.get(table)
        return set(t.columns) if t else set()

    def all_column_names(self) -> set[str]:
        out: set[str] = set()
        for t in self.tables.values():
            out |= set(t.columns)
        return out

    def tenant_scoped_tables(self) -> set[str]:
        return {n for n, t in self.tables.items() if "tenant_id" in t.columns}

    def foreign_key_pairs(self) -> set[tuple[str, str]]:
        """返回 (子表, 父表) 外键关系集合, 供护栏沿 INNER JOIN 传递租户锁定。"""
        out: set[tuple[str, str]] = set()
        for t in self.tables.values():
            for fk in t.foreign_keys:
                parent = str(fk.get("table", "")).lower()
                if parent and parent != t.name:
                    out.add((t.name, parent))
        return out

    def to_dict(self) -> dict:
        return {"tables": [self.tables[n].to_dict() for n in self.table_names]}

    # ---------- 检索器 ----------
    def search(self, query: str, top_k: int = 5) -> list[dict]:
        """按中文别名/列名/描述对表打分检索。"""
        q = (query or "").lower()
        toks = _tokenize(query)
        scored: list[tuple[float, str, list[str]]] = []
        for tname, t in self.tables.items():
            score = 0.0
            hits: list[str] = []
            hay = " ".join([tname, t.description, " ".join(t.aliases), DOMAIN_LABEL.get(t.domain, "")]).lower()
            for tok in toks:
                if tok in hay:
                    score += 2.0
                    hits.append(tok)
            for cname, c in t.columns.items():
                chay = " ".join([cname, c.description, " ".join(c.aliases)]).lower()
                for tok in toks:
                    if tok and tok in chay:
                        score += 1.0
                        hits.append(cname)
            if score > 0:
                scored.append((score, tname, sorted(set(hits))[:8]))
        scored.sort(key=lambda x: (-x[0], x[1]))
        out = []
        for score, tname, hits in scored[:top_k]:
            t = self.tables[tname]
            out.append({"table": tname, "score": round(score, 2), "matched": hits,
                        "description": t.description, "domain": t.domain,
                        "domain_label": DOMAIN_LABEL.get(t.domain, t.domain),
                        "row_count": t.row_count})
        return out


def _describe_table(name: str) -> str:
    return {
        "tenant": "租户主体表, 多租户隔离根表, 携带 IANA 时区与结算币种",
        "fx_rate": "多币种汇率表, 按交易日维护外币对人民币的折算率",
        "shop_order": "跨境电商订单主表, 含原币金额、下单日汇率与本地/UTC 双时刻",
        "order_item": "订单明细表, 记录 SKU、品类、数量与单价(原币与人民币)",
        "return_request": "退换货申请主表, 含原因、审核结果、退款金额与退款结算信息",
        "return_reversal": "退单冲正流水表, 记录对原退单的撤销原因与金额",
        "saas_account": "SaaS 订阅账户表, 含套餐、月度经常性收入与流失标记",
        "account_activity": "账户每日活跃事实表, 留存率与活跃度计算的事实来源",
        "subscription_event": "订阅生命周期事件表, 覆盖注册/升级/降级/续费/流失/回流",
        "warehouse": "仓库主表, 含区域、容量与时区",
        "sku": "物料档案表, 含单位成本、保质期与危险品标记",
        "inventory_snapshot": "逐仓逐日库存快照表, 库存周转天数的事实表",
        "inventory_movement": "出入库流水表, 出库为负、入库为正",
        "purchase_order": "采购订单表, 含应到/实到日期、状态与折人民币金额",
        "supplier": "供应商主表, 含默认前置期与准时交付率",
    }.get(name, name)


def _describe_column(name: str) -> str:
    return {
        "tenant_id": "租户 ID(隔离键)",
        "order_date": "下单本地日期",
        "order_ts_utc": "下单 UTC 时刻",
        "order_ts_local": "下单业务本地时刻",
        "order_currency": "订单币种",
        "fx_rate_to_cny": "下单日折人民币汇率",
        "gross_amount": "订单原币毛额(未扣退款)",
        "net_amount_cny": "订单折人民币净额",
        "return_type": "退换类型: refund_only/exchange/partial_refund",
        "reason_code": "退货原因码",
        "is_quality_issue": "是否质量问题",
        "approved": "审核是否通过",
        "refund_amount": "申请退款额(原币)",
        "refund_amount_cny": "申请退款额(折人民币)",
        "days_since_delivery": "距签收天数",
        "is_reversed": "退单是否已被冲正",
        "settled_date": "退款到账日期",
        "settle_amount": "实际到账金额(原币)",
        "settle_amount_cny": "实际到账金额(折人民币)",
        "settle_status": "退款结算状态",
        "plan_code": "订阅套餐",
        "signup_date": "注册日期",
        "churn_date": "流失日期",
        "is_churned": "是否已流失",
        "mrr_local": "月度经常性收入(原币)",
        "mrr_delta_local": "MRR 变动额",
        "event_type": "订阅事件类型",
        "activity_date": "活跃日期",
        "session_count": "当日会话数",
        "on_hand_qty": "在库数量",
        "available_qty": "可用数量",
        "in_transit_qty": "在途数量",
        "stock_value": "库存货值",
        "age_days_avg": "平均库龄(天)",
        "movement_type": "出入库类型",
        "qty": "数量(出库为负)",
        "lead_time_days": "采购前置期(天)",
        "expected_date": "预计到货日期",
        "received_date": "实际到货日期",
        "total_amount_cny": "采购金额(折人民币)",
        "on_time_rate": "准时交付率",
        "unit_cost": "单位成本",
        "category": "品类",
        "channel": "销售渠道",
        "marketplace": "站点/市场",
    }.get(name, name)


_CJK = re.compile(r"[\u4e00-\u9fff]")


def _tokenize(text: str) -> list[str]:
    """中文按 2-gram 切分 + 英文/数字按词切分, 保证召回稳定。"""
    text = (text or "").strip().lower()
    toks: list[str] = []
    for m in re.finditer(r"[a-z_][a-z0-9_]{1,}|[0-9]+", text):
        toks.append(m.group(0))
    for seg in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(seg) == 1:
            toks.append(seg)
        else:
            for i in range(len(seg) - 1):
                toks.append(seg[i:i + 2])
            toks.append(seg)
    seen, out = set(), []
    for t in toks:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


_CATALOG_SINGLETON: SchemaCatalog | None = None


def get_catalog(db_path: str | None = None) -> SchemaCatalog:
    global _CATALOG_SINGLETON
    if db_path:
        return SchemaCatalog(db_path)
    if _CATALOG_SINGLETON is None:
        _CATALOG_SINGLETON = SchemaCatalog()
    return _CATALOG_SINGLETON
