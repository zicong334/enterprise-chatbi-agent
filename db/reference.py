"""独立参照计算 —— 纯 Python 从种子数据重算指标, 用于评测集的交叉验证期望值.

为什么需要它:
  若用"执行 gold_sql 得到的值"当期望值, 断言就是循环论证(gold SQL 写错也自洽)。
  本模块用与 SQL 完全不同的实现路径(字典遍历 + 独立公式)重算关键指标,
  评测集里同时携带:
    expected.rows_contains / expected.rows_count 等结构断言(SQL 侧)
    expected.reference_value + reference_source="python_reference"(独立参照侧)
  validate_evalset.py 会分别校验两者, 两者不一致即判定用例失败。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from db.seed import build  # noqa: E402  确定性种子数据


class Reference:
    """一次性载入种子数据, 提供纯 Python 指标重算。"""

    def __init__(self):
        data = build()
        self.orders = data["shop_order"]
        self.items = data["order_item"]
        self.returns = data["return_request"]
        self.reversals = data["return_reversal"]
        self.accounts = data["saas_account"]
        self.activity = data["account_activity"]
        self.sub_events = data["subscription_event"]
        self.snapshots = data["inventory_snapshot"]
        self.movements = data["inventory_movement"]
        self.pos = data["purchase_order"]
        self.suppliers = data["supplier"]
        self.warehouses = data["warehouse"]
        self.skus = data["sku"]
        self.fx = data["fx_rate"]
        self.tenants = data["tenant"]
        # 索引
        self.items_by_order: dict[int, list[dict]] = defaultdict(list)
        for it in self.items:
            self.items_by_order[it["order_id"]].append(it)
        self.returns_by_order: dict[int, list[dict]] = defaultdict(list)
        for r in self.returns:
            self.returns_by_order[r["order_id"]].append(r)
        self.activity_by_account: dict[int, set[str]] = defaultdict(set)
        for a in self.activity:
            self.activity_by_account[a["account_id"]].add(a["activity_date"])
        self.reversed_ids = {r["original_return_id"] for r in self.reversals}

    # ---------- 通用过滤 ----------
    def orders_in(self, start: str, end: str, tenant_id: int | None = None,
                  channel: str | None = None):
        out = []
        for o in self.orders:
            if not (start <= o["order_date"] <= end):
                continue
            if tenant_id is not None and o["tenant_id"] != tenant_id:
                continue
            if channel is not None and o["channel"] != channel:
                continue
            out.append(o)
        return out

    def returns_in(self, start: str, end: str, tenant_id: int | None = None,
                   approved_only: bool = True):
        out = []
        for r in self.returns:
            if not (start <= r["request_date"] <= end):
                continue
            if tenant_id is not None and r["tenant_id"] != tenant_id:
                continue
            if approved_only and not r["approved"]:
                continue
            out.append(r)
        return out

    # ---------- 指标 ----------
    def gmv_cny(self, start: str, end: str, tenant_id: int | None = None) -> float:
        """GMV(折人民币) = 订单毛额 * 下单日汇率之和。"""
        return round(sum(o["gross_amount"] * o["fx_rate_to_cny"]
                         for o in self.orders_in(start, end, tenant_id)), 4)

    def net_gmv_cny(self, start: str, end: str, tenant_id: int | None = None) -> float:
        """净 GMV = GMV - 有效退款额(已排除冲正单)。"""
        gmv = self.gmv_cny(start, end, tenant_id)
        refund = sum(r["refund_amount_cny"] for r in self.returns_in(start, end, tenant_id)
                     if r["return_id"] not in self.reversed_ids)
        return round(gmv - refund, 4)

    def refund_cny(self, start: str, end: str, tenant_id: int | None = None,
                   exclude_reversed: bool = True) -> float:
        total = 0.0
        for r in self.returns_in(start, end, tenant_id):
            if exclude_reversed and r["return_id"] in self.reversed_ids:
                continue
            total += r["refund_amount_cny"]
        return round(total, 4)

    def order_count(self, start: str, end: str, tenant_id: int | None = None) -> int:
        return len(self.orders_in(start, end, tenant_id))

    def return_count(self, start: str, end: str, tenant_id: int | None = None) -> int:
        return len(self.returns_in(start, end, tenant_id))

    def effective_return_count(self, start: str, end: str, tenant_id: int | None = None) -> int:
        """审核通过且未被冲正的有效退单数。"""
        return sum(1 for r in self.returns_in(start, end, tenant_id)
                   if r["return_id"] not in self.reversed_ids)

    def returned_order_count(self, start: str, end: str, tenant_id: int | None = None) -> int:
        """窗口内订单中, 发生过审核通过且未被冲正退单的订单数(订单级口径)。"""
        valid_return_orders = {
            r["order_id"] for r in self.returns
            if (tenant_id is None or r["tenant_id"] == tenant_id)
            and r["approved"] and r["return_id"] not in self.reversed_ids
        }
        return sum(1 for o in self.orders_in(start, end, tenant_id)
                   if o["order_id"] in valid_return_orders)

    def return_rate(self, start: str, end: str, tenant_id: int | None = None) -> float:
        oc = self.order_count(start, end, tenant_id)
        if oc == 0:
            return 0.0
        return round(self.returned_order_count(start, end, tenant_id) / oc, 6)

    def category_gmv_cny(self, start: str, end: str, tenant_id: int | None = None) -> dict[str, float]:
        agg: dict[str, float] = defaultdict(float)
        for o in self.orders_in(start, end, tenant_id):
            for it in self.items_by_order[o["order_id"]]:
                agg[it["category"]] += it["unit_price_cny"] * it["qty"]
        return {k: round(v, 4) for k, v in sorted(agg.items())}

    def top_sku_by_return_count(self, start: str, end: str, tenant_id: int | None = None,
                                top_n: int = 10) -> list[tuple[str, int]]:
        cnt: dict[str, int] = defaultdict(int)
        for r in self.returns_in(start, end, tenant_id):
            for it in self.items_by_order[r["order_id"]]:
                cnt[it["sku"]] += 1
        return sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:top_n]

    def monthly_gmv(self, year: int, tenant_id: int | None = None) -> dict[str, float]:
        agg: dict[str, float] = defaultdict(float)
        for o in self.orders:
            if tenant_id is not None and o["tenant_id"] != tenant_id:
                continue
            key = o["order_date"][:7]
            agg[key] += o["gross_amount"] * o["fx_rate_to_cny"]
        return {k: round(v, 4) for k, v in sorted(agg.items()) if k.startswith(str(year))}

    def yoy_growth(self, month: str, tenant_id: int | None = None) -> float:
        """同比 = (本年该月 - 去年同月) / 去年同月。"""
        y, m = month.split("-")
        cur = self.monthly_gmv(int(y), tenant_id).get(month, 0.0)
        prev_key = f"{int(y) - 1}-{m}"
        prev = self.monthly_gmv(int(y) - 1, tenant_id).get(prev_key, 0.0)
        if prev == 0:
            return 0.0
        return round((cur - prev) / prev, 6)

    def mom_growth(self, month: str, tenant_id: int | None = None) -> float:
        """环比 = (本月 - 上月) / 上月。"""
        y, m = (int(x) for x in month.split("-"))
        prev = date(y - 1, 12, 31) if m == 1 else date(y, m, 1) - timedelta(days=1)
        prev_key = f"{prev.year}-{prev.month:02d}"
        agg_cur: dict[str, float] = defaultdict(float)
        agg_prev: dict[str, float] = defaultdict(float)
        for o in self.orders:
            if tenant_id is not None and o["tenant_id"] != tenant_id:
                continue
            key = o["order_date"][:7]
            if key == month:
                agg_cur[key] += o["gross_amount"] * o["fx_rate_to_cny"]
            elif key == prev_key:
                agg_prev[key] += o["gross_amount"] * o["fx_rate_to_cny"]
        cur = agg_cur.get(month, 0.0)
        prv = agg_prev.get(prev_key, 0.0)
        if prv == 0:
            return 0.0
        return round((cur - prv) / prv, 6)

    def rolling_avg_daily_orders(self, end_date: str, window: int = 7,
                                 tenant_id: int | None = None) -> float:
        """滚动均值 = 截止 end_date 的最近 window 天日均订单数。"""
        end = date.fromisoformat(end_date)
        total = 0
        for k in range(window):
            d = (end - timedelta(days=k)).isoformat()
            total += sum(1 for o in self.orders if o["order_date"] == d
                         and (tenant_id is None or o["tenant_id"] == tenant_id))
        return round(total / window, 6)

    def d7_retention(self, signup_month: str) -> float:
        """7 日留存率 = 注册当月新账户中, 注册后 7 天内有活跃的比例。"""
        cohort = [a for a in self.accounts if a["signup_date"][:7] == signup_month]
        if not cohort:
            return 0.0
        retained = 0
        for a in cohort:
            s = date.fromisoformat(a["signup_date"])
            window = {(s + timedelta(days=k)).isoformat() for k in range(1, 8)}
            if self.activity_by_account.get(a["account_id"], set()) & window:
                retained += 1
        return round(retained / len(cohort), 6)

    def mrr_by_plan(self, tenant_id: int | None = None) -> dict[str, float]:
        agg: dict[str, float] = defaultdict(float)
        for a in self.accounts:
            if tenant_id is not None and a["tenant_id"] != tenant_id:
                continue
            agg[a["plan_code"]] += a["mrr_local"]
        return {k: round(v, 4) for k, v in sorted(agg.items())}

    def churn_rate(self, start: str, end: str, tenant_id: int | None = None) -> float:
        accts = [a for a in self.accounts if tenant_id is None or a["tenant_id"] == tenant_id]
        if not accts:
            return 0.0
        churned = sum(1 for a in accts
                      if a["churn_date"] and start <= a["churn_date"] <= end)
        return round(churned / len(accts), 6)

    def inventory_turnover_days(self, warehouse_id: int, start: str, end: str,
                                sku_id: int | None = None) -> float:
        """库存周转天数 = 平均库存金额 / 日均出库成本。"""
        snaps = [s for s in self.snapshots if s["warehouse_id"] == warehouse_id
                 and start <= s["snapshot_date"] <= end
                 and (sku_id is None or s["sku_id"] == sku_id)]
        if not snaps:
            return 0.0
        avg_value = sum(s["stock_value"] for s in snaps) / len(snaps)
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        out_cost = 0.0
        for m in self.movements:
            if m["warehouse_id"] != warehouse_id:
                continue
            if not (start <= m["movement_date"] <= end):
                continue
            if sku_id is not None and m["sku_id"] != sku_id:
                continue
            if m["movement_type"] in ("outbound", "writeoff", "transfer_out"):
                out_cost += abs(m["qty"]) * m["unit_cost"]
        daily = out_cost / days if days else 0.0
        if daily == 0:
            return 0.0
        return round(avg_value / daily, 4)

    def overdue_po_amount(self, tenant_id: int | None = None) -> float:
        return round(sum(p["total_amount_cny"] for p in self.pos
                         if p["status"] == "overdue"
                         and (tenant_id is None or p["tenant_id"] == tenant_id)), 4)

    def supplier_on_time_avg(self, supplier_id: int | None = None) -> float:
        rows = [s for s in self.suppliers if supplier_id is None or s["supplier_id"] == supplier_id]
        if not rows:
            return 0.0
        return round(sum(s["on_time_rate"] for s in rows) / len(rows), 6)




    # ============================================================
    # 评测集用到的扩展指标 (纯 Python 重算, 与 SQL 互为交叉验证)
    # ============================================================
    def gmv_by_channel(self, tenant_id: int, start: str, end: str) -> list[list]:
        agg: dict[str, list] = defaultdict(lambda: [0.0, 0])
        for o in self.orders_in(start, end, tenant_id):
            row = agg[o["channel"]]
            row[0] += o["gross_amount"] * o["fx_rate_to_cny"]
            row[1] += 1
        out = [[ch, round(v[0], 2), v[1]] for ch, v in agg.items()]
        out.sort(key=lambda r: (-r[1], r[0]))
        return out

    def refund_by_reason(self, tenant_id: int, start: str, end: str) -> list[list]:
        agg: dict[str, list] = defaultdict(lambda: [0, 0.0])
        for r in self.returns_in(start, end, tenant_id):
            if r["return_id"] in self.reversed_ids:
                continue
            row = agg[r["reason_code"]]
            row[0] += 1
            row[1] += r["refund_amount_cny"]
        out = [[k, v[0], round(v[1], 2)] for k, v in agg.items()]
        out.sort(key=lambda r: (-r[1], r[0]))
        return out[:10]

    def reversal_impact(self, tenant_id: int) -> list[list]:
        total = 0
        rev_cnt = 0
        rev_amt = 0.0
        eff_amt = 0.0
        for r in self.returns:
            if r["tenant_id"] != tenant_id:
                continue
            total += 1
            if r["is_reversed"]:
                rev_cnt += 1
                rev_amt += r["refund_amount_cny"]
            else:
                eff_amt += r["refund_amount_cny"]
        return [[total, rev_cnt, round(rev_amt, 2), round(eff_amt, 2)]]

    def settlement_by_channel(self, tenant_id: int, start: str, end: str) -> list[list]:
        agg: dict[tuple[str, str], list] = defaultdict(lambda: [0, 0.0])
        for r in self.returns:
            if r["tenant_id"] != tenant_id:
                continue
            if not (start <= r["request_date"] <= end):
                continue
            if r["settle_status"] is None:
                continue
            o = next((x for x in self.orders if x["order_id"] == r["order_id"]), None)
            if o is None:
                continue
            row = agg[(o["channel"], r["settle_status"])]
            row[0] += 1
            row[1] += r["refund_amount_cny"]
        out = [[ch, st, v[0], round(v[1], 2)] for (ch, st), v in agg.items()]
        out.sort(key=lambda r: (-r[2], r[0], r[1]))
        return out

    def churn_by_plan(self, tenant_id: int) -> list[list]:
        plan_by_acc = {a["account_id"]: a["plan_code"] for a in self.accounts}
        tenant_by_acc = {a["account_id"]: a["tenant_id"] for a in self.accounts}
        agg: dict[str, list] = defaultdict(lambda: [set(), 0.0])
        for e in self.sub_events:
            if e["event_type"] != "churn":
                continue
            aid = e["account_id"]
            if tenant_by_acc.get(aid) != tenant_id:
                continue
            plan = plan_by_acc.get(aid, "?")
            agg[plan][0].add(aid)
            agg[plan][1] += e["mrr_delta_local"]
        out = [[p, len(v[0]), round(v[1], 2)] for p, v in agg.items()]
        out.sort(key=lambda r: (r[2], r[0]))
        return out

    def warehouse_turnover(self, warehouse_id: int) -> list[list]:
        snaps = [s for s in self.snapshots if s["warehouse_id"] == warehouse_id]
        avg_value = sum(s["stock_value"] for s in snaps) / len(snaps) if snaps else 0.0
        out_cost = 0.0
        for m in self.movements:
            if m["warehouse_id"] != warehouse_id or m["movement_type"] != "outbound":
                continue
            out_cost += abs(m["qty"]) * m["unit_cost"]
        ratio = round(avg_value / out_cost, 4) if out_cost else 0.0
        wh = next((w for w in self.warehouses if w["warehouse_id"] == warehouse_id), None)
        return [[wh["warehouse_code"] if wh else "", round(avg_value, 2),
                 round(out_cost, 2), ratio]]

    def overdue_by_supplier(self, tenant_id: int) -> list[list]:
        sup_by_id = {s["supplier_id"]: s for s in self.suppliers}
        agg: dict[str, list] = defaultdict(lambda: [0, 0.0, 0.0])
        for p in self.pos:
            if p["tenant_id"] != tenant_id or p["status"] != "overdue":
                continue
            s = sup_by_id.get(p["supplier_id"])
            if not s:
                continue
            row = agg[s["supplier_name"]]
            row[0] += 1
            row[1] += p["total_amount_cny"]
            row[2] += p["lead_time_days"]
        out = []
        for name, v in agg.items():
            avg_lead = round(v[2] / v[0], 2) if v[0] else 0.0
            out.append([name, v[0], round(v[1], 2), avg_lead])
        out.sort(key=lambda r: (-r[2], r[0]))
        return out

    def supplier_leadtime(self, tenant_id: int) -> list[list]:
        sup_by_id = {s["supplier_id"]: s for s in self.suppliers}
        agg: dict[str, list] = defaultdict(lambda: [0.0, 0])
        for p in self.pos:
            if p["tenant_id"] != tenant_id:
                continue
            s = sup_by_id.get(p["supplier_id"])
            if not s:
                continue
            agg[s["supplier_name"]][0] += p["lead_time_days"]
            agg[s["supplier_name"]][1] += 1
        out = []
        for s in self.suppliers:
            if s["tenant_id"] != tenant_id:
                continue
            tot, cnt = agg.get(s["supplier_name"], [0.0, 0])
            out.append([s["supplier_name"], s["on_time_rate"],
                        round(tot / cnt, 2) if cnt else 0.0, s["default_lead_days"]])
        out.sort(key=lambda r: (-r[2], r[0]))
        return out

    def gmv_by_currency(self, tenant_id: int) -> list[list]:
        agg: dict[str, list] = defaultdict(lambda: [0, 0.0, 0.0, 0.0])
        for o in self.orders:
            if o["tenant_id"] != tenant_id:
                continue
            row = agg[o["order_currency"]]
            row[0] += 1
            row[1] += o["gross_amount"]
            row[2] += o["gross_amount"] * o["fx_rate_to_cny"]
            row[3] += o["fx_rate_to_cny"]
        out = []
        for ccy, v in agg.items():
            avg_rate = round(v[3] / v[0], 4) if v[0] else 0.0
            out.append([ccy, v[0], round(v[1], 2), round(v[2], 2), avg_rate])
        out.sort(key=lambda r: (-r[3], r[0]))
        return out

    def return_timeliness(self, tenant_id: int) -> list[list]:
        agg: dict[str, list] = defaultdict(lambda: [0, 0, 0, 0])
        for r in self.returns:
            if r["tenant_id"] != tenant_id:
                continue
            row = agg[r["reason_code"]]
            row[0] += r["days_since_delivery"]
            row[1] = min(row[1], r["days_since_delivery"]) if row[2] else r["days_since_delivery"]
            row[2] = max(row[2], r["days_since_delivery"])
            row[3] += 1
        out = []
        for reason, v in agg.items():
            avg = round(v[0] / v[3], 2) if v[3] else 0.0
            out.append([reason, avg, v[1], v[2], v[3]])
        out.sort(key=lambda r: (-r[1], r[0]))
        return out

    def activity_by_event(self, tenant_id: int, start: str, end: str) -> list[list]:
        tenant_by_acc = {a["account_id"]: a["tenant_id"] for a in self.accounts}
        agg: dict[str, list] = defaultdict(lambda: [0, set(), 0.0])
        for act in self.activity:
            if tenant_by_acc.get(act["account_id"]) != tenant_id:
                continue
            if not (start <= act["activity_date"] <= end):
                continue
            row = agg[act["event_type"]]
            row[0] += 1
            row[1].add(act["account_id"])
            row[2] += act["duration_minutes"]
        out = [[et, v[0], len(v[1]), round(v[2], 2)] for et, v in agg.items()]
        out.sort(key=lambda r: (-r[1], r[0]))
        return out

    def yoy_gmv(self, month: str, tenant_id: int) -> list[list]:
        y, m = month.split("-")
        py = str(int(y) - 1)
        cur = 0.0
        prev = 0.0
        for o in self.orders:
            if o["tenant_id"] != tenant_id:
                continue
            key = o["order_date"][:7]
            if key == month:
                cur += o["gross_amount"] * o["fx_rate_to_cny"]
            elif key == f"{py}-{m}":
                prev += o["gross_amount"] * o["fx_rate_to_cny"]
        # 分母为 0 时 SQL 侧 COALESCE(NULLIF(...)) 返回 0.0, 此处保持一致
        yoy = round((cur - prev) / prev, 6) if prev else 0.0
        return [[round(cur, 2), round(prev, 2), yoy]]

    def mom_refund(self, month: str, tenant_id: int) -> list[list]:
        y, m = (int(x) for x in month.split("-"))
        pm = f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
        cur = 0.0
        prev = 0.0
        for r in self.returns:
            if r["tenant_id"] != tenant_id or not r["approved"] or r["is_reversed"]:
                continue
            key = r["request_date"][:7]
            if key == month:
                cur += r["refund_amount_cny"]
            elif key == pm:
                prev += r["refund_amount_cny"]
        mom = round((cur - prev) / prev, 6) if prev else 0.0
        return [[round(cur, 2), round(prev, 2), mom]]

    def rolling_avg_gmv(self, tenant_id: int, end_date: str, window: int) -> list[list]:
        end = date.fromisoformat(end_date)
        start = end - timedelta(days=window - 1)
        daily: dict[str, float] = defaultdict(float)
        for o in self.orders:
            if o["tenant_id"] != tenant_id:
                continue
            if start.isoformat() <= o["order_date"] <= end_date:
                daily[o["order_date"]] += o["gross_amount"] * o["fx_rate_to_cny"]
        total = sum(daily.values())
        cnt = len(daily)
        avg = round(total / cnt, 2) if cnt else 0.0
        return [[window, cnt, avg, round(total, 2)]]

    def retention_window_compare(self, signup_month: str, tenant_id: int) -> list[list]:
        cohort = [a for a in self.accounts if a["tenant_id"] == tenant_id
                  and a["signup_date"][:7] == signup_month]
        strict = 0
        window = 0
        for a in cohort:
            s = date.fromisoformat(a["signup_date"])
            acts = self.activity_by_account.get(a["account_id"], set())
            if (s + timedelta(days=7)).isoformat() in acts:
                strict += 1
            if any((s + timedelta(days=k)).isoformat() in acts for k in range(1, 8)):
                window += 1
        rate = round(window / len(cohort), 6) if cohort else 0.0
        return [[len(cohort), strict, window, rate]]

_REFERENCE: Reference | None = None


def get_reference() -> Reference:
    global _REFERENCE
    if _REFERENCE is None:
        _REFERENCE = Reference()
    return _REFERENCE


if __name__ == "__main__":
    ref = get_reference()
    print(json.dumps({
        "gmv_2026H1_t1": ref.gmv_cny("2026-01-01", "2026-06-30", 1),
        "net_gmv_2026H1_t1": ref.net_gmv_cny("2026-01-01", "2026-06-30", 1),
        "return_rate_2026Q1_t1": ref.return_rate("2026-01-01", "2026-03-31", 1),
        "d7_retention_2026-03": ref.d7_retention("2026-03"),
        "yoy_2026-06": ref.yoy_growth("2026-06"),
        "mom_2026-06": ref.mom_growth("2026-06"),
        "top_sku": ref.top_sku_by_return_count("2026-01-01", "2026-06-30", 1, 5),
    }, ensure_ascii=False, indent=2))
