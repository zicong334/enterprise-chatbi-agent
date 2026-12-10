"""确定性种子数据生成器 —— 企业级 Text-to-SQL / ChatBI 作品集.

设计原则:
  1. 固定随机种子 + 固定遍历顺序 => 每次生成的数据逐字节一致 (可复现评测).
  2. 数据规模适中(约 12 万行), 保证 240 题评测在真实 SQLite 上秒级执行.
  3. 覆盖评测必需的边界: 跨租户数据、多币种、退单冲正、退款结算失败、
     留存衰减与流失回流、零出库仓、逾期采购、库存为负(调整/报废).

数据字典(口径):
  shop_order.gross_amount  = 下单原币总额(含税未扣退)
  shop_order.net_amount_cny= gross_amount * fx_rate_to_cny (下单日汇率折人民币)
  return_request.refund_amount = 申请退款原币额; is_reversed=1 表示已被冲正
  冲正后有效退款额 = refund_amount * (1 - is_reversed)
"""
from __future__ import annotations

import json
import math
import os
import random
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

SEED = 20260107
DATA_START = date(2025, 1, 1)
DATA_END = date(2026, 12, 5)
DAYS = (DATA_END - DATA_START).days + 1
SNAP_DAYS = 120
SNAP_START = DATA_END - timedelta(days=SNAP_DAYS - 1)

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(os.path.dirname(HERE), "data", "chatbi.db")
SCHEMA_PATH = os.path.join(HERE, "schema.sql")

TENANTS = [
    # (id, name, region, tz, settle_ccy, created)
    (1, "\u6781\u5149\u8de8\u5883\u96c6\u4e8b", "US", "America/Los_Angeles", "USD", "2024-03-01 08:00:00"),
    (2, "\u6c49\u5510\u4f18\u9009\u96c6\u4e8b", "EU", "Europe/Berlin", "EUR", "2024-05-12 08:00:00"),
    (3, "\u5bcc\u58eb\u767d\u8896\u96c6\u4e8b", "JP", "Asia/Tokyo", "JPY", "2024-07-20 08:00:00"),
    (4, "\u82f1\u4f26\u4f18\u9009\u96c6\u4e8b", "US", "America/New_York", "USD", "2024-09-05 08:00:00"),
    (5, "\u661f\u6cb3\u667a\u9020\u96c6\u4e8b", "CN", "Asia/Shanghai", "CNY", "2024-11-11 08:00:00"),
]
MARKETPLACE = {1: "US", 2: "DE", 3: "JP", 4: "US", 5: "CN"}
CHANNELS = {1: "amazon", 2: "shopee", 3: "tiktok", 4: "amazon", 5: "aliexpress"}
CHANNEL_W = {1: 0.5, 2: 0.8, 3: 0.7, 4: 0.3, 5: 0.9}
CATS = ["apparel", "electronics", "home", "beauty"]
CAT_W = [0.4, 0.25, 0.2, 0.15]
REASONS = ["size_fit", "quality_defect", "no_longer_needed", "damaged_in_transit", "description_mismatch"]
REASON_W = [0.42, 0.2, 0.22, 0.08, 0.08]
PLANS = ["free", "starter", "pro", "enterprise"]
PLAN_W = [0.2, 0.35, 0.3, 0.15]
PLAN_MRR = {"free": 0.0, "starter": 19.0, "pro": 49.0, "enterprise": 199.0}
EVENT_TYPES = ["login", "report_view", "export", "collaborate"]
EVENT_W = [0.45, 0.25, 0.15, 0.15]


def _w(rng: random.Random, items, weights):
    return rng.choices(items, weights=weights, k=1)[0]


def _iso(d: date) -> str:
    return d.isoformat()


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def build():
    """生成全部表的数据, 返回 dict[table_name] = list[dict]."""
    rng = random.Random(SEED)
    out: dict[str, list[dict]] = {
        "tenant": [], "fx_rate": [], "shop_order": [], "order_item": [],
        "return_request": [], "return_reversal": [], "saas_account": [],
        "account_activity": [], "subscription_event": [], "warehouse": [],
        "sku": [], "inventory_snapshot": [], "inventory_movement": [],
        "purchase_order": [], "supplier": [],
    }

    # ---------- tenant ----------
    for tid, name, region, tz, ccy, created in TENANTS:
        out["tenant"].append({
            "tenant_id": tid, "tenant_name": name, "region": region, "time_zone": tz,
            "settlement_currency": ccy, "created_at_utc": created,
        })

    # ---------- fx_rate (CNY 基准, 4 个外币, 每日随机游走) ----------
    base = {"USD": 7.18, "EUR": 7.82, "JPY": 0.0472, "GBP": 9.05}
    walk = {"USD": 0.0, "EUR": 0.0, "JPY": 0.0, "GBP": 0.0}
    fx_id = 0
    for i in range(DAYS):
        d = DATA_START + timedelta(days=i)
        for ccy in ("CNY", "USD", "EUR", "JPY", "GBP"):
            if ccy != "CNY":
                walk[ccy] += rng.gauss(0, base[ccy] * 0.0016)
                walk[ccy] = max(-base[ccy] * 0.06, min(base[ccy] * 0.06, walk[ccy]))
            fx_id += 1
            out["fx_rate"].append({
                "fx_id": fx_id, "rate_date": _iso(d), "from_currency": ccy,
                "to_currency": "CNY", "rate": 1.0 if ccy == "CNY" else round(base[ccy] + walk[ccy], 6),
            })

    # 币种 -> 日期 -> 汇率 (供订单生成使用)
    fx_lookup: dict[str, dict[str, float]] = {}
    for row in out["fx_rate"]:
        fx_lookup.setdefault(row["from_currency"], {})[row["rate_date"]] = row["rate"]

    # ---------- shop_order + order_item ----------
    order_id = 0
    item_id = 0
    order_items: dict[int, list[dict]] = {}
    for tid, _n, _r, tzname, settle_ccy, _c in TENANTS:
        tz = ZoneInfo(tzname)
        for i in range(DAYS):
            d = DATA_START + timedelta(days=i)
            doy = d.timetuple().tm_yday
            seasonal = 1.0 + 0.28 * ((doy - 15) % 365) / 365.0
            if d.weekday() >= 5:
                seasonal *= 0.86
            if d.month in (11, 12):
                seasonal *= 1.22
            expected = 9.0 * seasonal
            n = max(0, int(rng.gauss(expected, 3.1)))
            for _ in range(n):
                order_id += 1
                ccy = settle_ccy
                rate = 1.0 if ccy == "CNY" else fx_lookup[ccy][_iso(d)]
                gross = round(rng.lognormvariate(3.05, 0.86) * (0.9 + 0.02 * (tid % 3)), 2)
                n_items = rng.choices([1, 2, 3, 4, 5], weights=[0.22, 0.31, 0.24, 0.15, 0.08], k=1)[0]
                weights = [CHANNEL_W[tid]]
                ch = rng.choices(
                    ["amazon", "shopee", "tiktok", "aliexpress"],
                    weights=[0.42, 0.24, 0.2, 0.14], k=1)[0]
                hh = rng.choices(list(range(24)), weights=[1] * 8 + [3] * 6 + [6] * 8 + [2] * 2, k=1)[0]
                mm = rng.randint(0, 59)
                ss = rng.randint(0, 59)
                local_dt = datetime(d.year, d.month, d.day, hh, mm, ss)
                utc_dt = local_dt.replace(tzinfo=tz).astimezone(ZoneInfo("UTC"))
                customer_id = "C%05d" % rng.randint(1, 4200)
                oid = order_id
                out["shop_order"].append({
                    "order_id": oid, "tenant_id": tid,
                    "order_no": "SO%s%06d" % (d.strftime("%y%m"), oid),
                    "channel": ch, "marketplace": MARKETPLACE[tid], "customer_id": customer_id,
                    "order_date": _iso(d), "order_ts_utc": _fmt(utc_dt), "order_ts_local": _fmt(local_dt),
                    "order_currency": ccy, "fx_rate_to_cny": rate, "gross_amount": gross,
                    "net_amount_cny": round(gross * rate, 4), "item_count": n_items, "is_returned": 0,
                })
                rows = []
                weights_left = 1.0
                for k in range(n_items):
                    cat = _w(rng, CATS, CAT_W)
                    qty = rng.choices([1, 2, 3, 4], weights=[0.62, 0.24, 0.1, 0.04], k=1)[0]
                    unit = round(max(1.5, gross / n_items / qty * rng.uniform(0.55, 1.7)), 2)
                    item_id += 1
                    line = round(unit * qty, 2)
                    weights_left -= 1.0 / n_items
                    rows.append({
                        "item_id": item_id, "order_id": oid,
                        "sku": "SKU-%s-%03d" % (cat.upper()[:3], rng.randint(1, 240)),
                        "category": cat, "qty": qty, "unit_price": unit, "line_amount": line,
                        "unit_price_cny": round(unit * rate, 4),
                    })
                order_items[oid] = rows
                out["order_item"].extend(rows)

    # ---------- return_request + return_reversal ----------
    ret_id = 0
    rev_id = 0
    order_by_id = {o["order_id"]: o for o in out["shop_order"]}
    reversal_reasons = ["duplicate_entry", "misapplied_policy", "customer_cancel", "system_error"]
    reversal_ops = ["cs_agent", "auto_rule", "finance"]
    for o in out["shop_order"]:
        if rng.random() > 0.132:
            continue
        o["is_returned"] = 1
        ret_id += 1
        od = date.fromisoformat(o["order_date"])
        off = rng.choices([2, 5, 9, 16, 27], weights=[0.2, 0.3, 0.26, 0.16, 0.08], k=1)[0]
        rdate = od + timedelta(days=off)
        if rdate > DATA_END:
            rdate = DATA_END - timedelta(days=rng.randint(0, 3))
        reason = _w(rng, REASONS, REASON_W)
        rtype = _w(rng, ["refund_only", "exchange", "partial_refund"], [0.63, 0.21, 0.16])
        approved = 1 if rng.random() < 0.78 else 0
        quality = 1 if reason in ("quality_defect", "damaged_in_transit", "description_mismatch") else 0
        frac = {"refund_only": 1.0, "exchange": 0.0, "partial_refund": 0.45}[rtype]
        amt = round(o["gross_amount"] * frac * rng.uniform(0.82, 1.0), 2)
        if amt <= 0:
            amt = 0.0
        days_since = off + rng.randint(0, 3)
        ts = datetime(rdate.year, rdate.month, rdate.day, rng.randint(8, 21), rng.randint(0, 59), rng.randint(0, 59))
        row = {
            "return_id": ret_id, "order_id": o["order_id"], "tenant_id": o["tenant_id"],
            "return_type": rtype, "reason_code": reason, "is_quality_issue": quality,
            "request_ts_utc": _fmt(ts), "request_date": _iso(rdate), "approved": approved,
            "refund_amount": amt, "refund_amount_cny": round(amt * o["fx_rate_to_cny"], 4),
            "days_since_delivery": days_since, "is_reversed": 0,
            "settled_ts_utc": None, "settled_date": None, "settle_currency": None,
            "settle_amount": None, "settle_amount_cny": None, "settle_channel": None,
            "settle_status": None,
        }
        # 结算
        if approved and amt > 0:
            sdate = rdate + timedelta(days=rng.randint(0, 6))
            if sdate > DATA_END:
                sdate = DATA_END
            sstatus = _w(rng, ["succeeded", "processing", "failed"], [0.9, 0.06, 0.04])
            schannel = _w(rng, ["paypal", "alipay", "stripe"], [0.44, 0.36, 0.2])
            sts = datetime(sdate.year, sdate.month, sdate.day, rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59))
            row.update({
                "settled_ts_utc": _fmt(sts), "settled_date": _iso(sdate),
                "settle_currency": o["order_currency"], "settle_amount": amt,
                "settle_amount_cny": round(amt * o["fx_rate_to_cny"], 4),
                "settle_channel": schannel, "settle_status": sstatus,
            })
        out["return_request"].append(row)
        # 冲正: 约 7% 的退单被冲正
        if approved and rng.random() < 0.071:
            rev_id += 1
            xdate = rdate + timedelta(days=rng.randint(1, 9))
            if xdate > DATA_END:
                xdate = DATA_END
            xts = datetime(xdate.year, xdate.month, xdate.day, rng.randint(8, 20), rng.randint(0, 59), rng.randint(0, 59))
            out["return_reversal"].append({
                "reversal_id": rev_id, "original_return_id": ret_id,
                "reversal_ts_utc": _fmt(xts), "reversal_date": _iso(xdate),
                "reversal_reason": _w(rng, reversal_reasons, [0.3, 0.26, 0.31, 0.13]),
                "reversed_amount": amt,
                "operator_role": _w(rng, reversal_ops, [0.44, 0.33, 0.23]),
            })
            row["is_reversed"] = 1

    # ---------- saas_account ----------
    acc_id = 0
    ev_id = 0
    act_id = 0
    for tid, _n, _r, _tz, settle_ccy, _c in TENANTS:
        for _ in range(120):
            acc_id += 1
            s_off = rng.randint(0, DAYS - 80)
            sdate = DATA_START + timedelta(days=s_off)
            plan = _w(rng, PLANS, PLAN_W)
            ccy = settle_ccy
            mrr = PLAN_MRR[plan]
            churned = rng.random() < 0.29
            churn_date = None
            if churned:
                cd = sdate + timedelta(days=rng.randint(20, min(330, DAYS - s_off - 1)))
                if cd > DATA_END:
                    cd = DATA_END
                churn_date = _iso(cd)
            sts = datetime(sdate.year, sdate.month, sdate.day, rng.randint(0, 12), rng.randint(0, 59), rng.randint(0, 59))
            out["saas_account"].append({
                "account_id": acc_id, "tenant_id": tid,
                "account_name": "%s-%04d" % (TENANTS[tid - 1][1][:2], acc_id),
                "plan_code": plan, "signup_date": _iso(sdate), "signup_ts_utc": _fmt(sts),
                "country": {"US": "US", "EU": "DE", "JP": "JP", "CN": "CN"}[TENANTS[tid - 1][2]],
                "billing_currency": ccy, "mrr_local": mrr,
                "is_churned": 1 if churned else 0, "churn_date": churn_date,
            })
            ev_id += 1
            out["subscription_event"].append({
                "event_id": ev_id, "account_id": acc_id, "event_type": "signup",
                "event_date": _iso(sdate), "ts_utc": _fmt(sts), "prev_plan": None,
                "new_plan": plan, "mrr_delta_local": mrr,
            })
            # 计划变更
            if rng.random() < 0.34:
                cd = sdate + timedelta(days=rng.randint(10, max(11, min(240, DAYS - s_off - 1))))
                if cd <= DATA_END:
                    newp = _w(rng, PLANS, PLAN_W)
                    if newp != plan:
                        delta = round(PLAN_MRR[newp] - PLAN_MRR[plan], 2)
                        etype = "upgrade" if delta > 0 else "downgrade"
                        ev_id += 1
                        ets = datetime(cd.year, cd.month, cd.day, rng.randint(9, 18), rng.randint(0, 59), rng.randint(0, 59))
                        out["subscription_event"].append({
                            "event_id": ev_id, "account_id": acc_id, "event_type": etype,
                            "event_date": _iso(cd), "ts_utc": _fmt(ets), "prev_plan": plan,
                            "new_plan": newp, "mrr_delta_local": delta,
                        })
                        acc = out["saas_account"][-1]
                        acc["plan_code"] = newp
                        acc["mrr_local"] = PLAN_MRR[newp]
                        plan = newp
            if churned and churn_date:
                ev_id += 1
                cts = datetime.fromisoformat(churn_date + " 00:00:00")
                out["subscription_event"].append({
                    "event_id": ev_id, "account_id": acc_id, "event_type": "churn",
                    "event_date": churn_date, "ts_utc": _fmt(cts), "prev_plan": plan,
                    "new_plan": None, "mrr_delta_local": -PLAN_MRR[plan],
                })
                # 回流: 部分流失账户会重新活跃
                if rng.random() < 0.24:
                    rdate = date.fromisoformat(churn_date) + timedelta(days=rng.randint(15, 90))
                    if rdate <= DATA_END:
                        ev_id += 1
                        out["subscription_event"].append({
                            "event_id": ev_id, "account_id": acc_id, "event_type": "reactivation",
                            "event_date": _iso(rdate), "ts_utc": _fmt(datetime(rdate.year, rdate.month, rdate.day, 10, 0, 0)),
                            "prev_plan": plan, "new_plan": plan, "mrr_delta_local": 0.0,
                        })
                        out["saas_account"][-1]["is_churned"] = 0
                        out["saas_account"][-1]["churn_date"] = None

    # ---------- account_activity ----------
    churn_by_acc = {}
    for a in out["saas_account"]:
        if a["churn_date"]:
            churn_by_acc[a["account_id"]] = date.fromisoformat(a["churn_date"])
    for a in out["saas_account"]:
        aid = a["account_id"]
        sdate = date.fromisoformat(a["signup_date"])
        end = DATA_END
        if aid in churn_by_acc:
            end = min(end, churn_by_acc[aid])
        span = (end - sdate).days
        if span < 0:
            span = 0
        # 留存潜势: 显式控制 D7/D30 边际留存, 使留存类题目具备区分度
        keep7 = rng.random() < min(0.95, max(0.05, rng.gauss(0.58, 0.17)))
        keep30 = rng.random() < min(0.97, max(0.03, rng.gauss(0.46, 0.19)))
        anchor7 = rng.randint(1, 7) if keep7 else -1
        anchor30 = rng.randint(8, 30) if keep30 else -1
        eng = rng.uniform(0.03, 0.26)
        tau = rng.uniform(30.0, 110.0)
        for k in range(span + 1):
            dd = sdate + timedelta(days=k)
            if k == 0:
                p = 1.0
            elif k <= 7:
                p = 0.45 if keep7 else 0.0
            elif k <= 30:
                p = 0.40 if keep30 else 0.015
            else:
                p = eng * math.exp(-(k - 30) / tau)
            forced = (k == anchor7) or (k == anchor30)
            if not forced and rng.random() > p:
                continue
            n_sess = rng.choices([1, 2, 3, 4, 5], weights=[0.42, 0.26, 0.16, 0.1, 0.06], k=1)[0]
            etype = _w(rng, EVENT_TYPES, EVENT_W)
            ts = datetime(dd.year, dd.month, dd.day, rng.randint(7, 22), rng.randint(0, 59), rng.randint(0, 59))
            act_id += 1
            out["account_activity"].append({
                "activity_id": act_id, "account_id": aid, "activity_date": _iso(dd),
                "ts_utc": _fmt(ts), "session_count": n_sess, "event_type": etype,
                "duration_minutes": round(rng.uniform(1.5, 95.0), 2),
            })

    # ---------- warehouse / sku / supplier / purchase_order ----------
    wh_id = 0
    sku_id = 0
    sup_id = 0
    whs: dict[int, list[int]] = {}
    skus_by_tenant: dict[int, list[int]] = {}
    for tid, _n, _r, tzname, _ccy, _c in TENANTS:
        whs[tid] = []
        for k in range(2):
            wh_id += 1
            out["warehouse"].append({
                "warehouse_id": wh_id, "tenant_id": tid,
                "warehouse_code": "WH-%s-%02d" % (TENANTS[tid - 1][2], k + 1),
                "warehouse_name": "%s中心仓%d" % (TENANTS[tid - 1][1][:2], k + 1),
                "region": TENANTS[tid - 1][2], "capacity_units": rng.choice([50000, 80000, 120000, 200000]),
                "timezone": tzname,
            })
            whs[tid].append(wh_id)
        skus_by_tenant[tid] = []
        for k in range(4):
            sku_id += 1
            cat = ["raw_material", "finished", "packaging", "spare"][k % 4]
            out["sku"].append({
                "sku_id": sku_id, "tenant_id": tid,
                "sku_code": "%s-SK%03d" % (TENANTS[tid - 1][2], sku_id),
                "product_name": "%s物料%d" % (TENANTS[tid - 1][1][:2], k + 1),
                "category": cat, "unit_cost": round(rng.uniform(6.5, 320.0), 2),
                "shelf_life_days": rng.choice([180, 365, 540, 730]),
                "is_hazardous": 1 if rng.random() < 0.14 else 0,
            })
            skus_by_tenant[tid].append(sku_id)
        for k in range(3):
            sup_id += 1
            out["supplier"].append({
                "supplier_id": sup_id, "tenant_id": tid,
                "supplier_name": "%s供应商%d" % (TENANTS[tid - 1][1][:2], k + 1),
                "country": {"US": "US", "EU": "DE", "JP": "JP", "CN": "CN"}[TENANTS[tid - 1][2]],
                "default_lead_days": rng.choice([7, 10, 14, 21, 28]),
                "on_time_rate": round(rng.uniform(0.62, 0.99), 4),
                "currency": TENANTS[tid - 1][4],
            })

    po_id = 0
    for tid, _n, _r, _tz, ccy, _c in TENANTS:
        sups = [s for s in out["supplier"] if s["tenant_id"] == tid]
        for i in range(DAYS // 6):
            pdate = DATA_START + timedelta(days=i * 6 + rng.randint(0, 5))
            if pdate > DATA_END:
                break
            wh = rng.choice(whs[tid])
            sup = rng.choice(sups)
            lead = sup["default_lead_days"] + rng.randint(-3, 6)
            lead = max(1, lead)
            exp = pdate + timedelta(days=lead)
            total = round(rng.lognormvariate(8.1, 0.72), 2)
            late = rng.random() < 0.24
            status = "open"
            recv = None
            if exp < DATA_END:
                if late:
                    status = "overdue"
                else:
                    status = "received" if rng.random() < 0.86 else "partial"
                    recv = exp + timedelta(days=rng.randint(0, 3))
                    recv = min(recv, DATA_END)
            po_id += 1
            out["purchase_order"].append({
                "po_id": po_id, "tenant_id": tid, "warehouse_id": wh,
                "supplier_id": sup["supplier_id"], "po_date": _iso(pdate),
                "expected_date": _iso(exp), "received_date": _iso(recv) if recv else None,
                "status": status, "currency": ccy, "total_amount": total,
                "total_amount_cny": round(total * (1.0 if ccy == "CNY" else fx_lookup[ccy][_iso(pdate)]), 4),
                "line_count": rng.randint(1, 9),
                "lead_time_days": lead,
            })

    # ---------- inventory_snapshot + inventory_movement ----------
    snap_id = 0
    mov_id = 0
    for tid, _n, _r, _tz, _ccy, _c in TENANTS:
        for wh in whs[tid]:
            for sk in skus_by_tenant[tid]:
                sku_row = next(s for s in out["sku"] if s["sku_id"] == sk)
                on_hand = round(rng.uniform(320, 2600), 2)
                age = round(rng.uniform(4, 120), 2)
                for k in range(SNAP_DAYS):
                    dd = SNAP_START + timedelta(days=k)
                    dow = dd.weekday()
                    if dow == 6:
                        on_hand *= 0.965
                    else:
                        on_hand *= rng.uniform(0.93, 1.075)
                    if on_hand < 0:
                        on_hand = round(rng.uniform(0, 12), 2)
                    reserved = round(on_hand * rng.uniform(0.02, 0.16), 2)
                    transit = round(rng.uniform(0, 400), 2)
                    avail = round(on_hand - reserved, 2)
                    age = round(max(1.0, age * rng.uniform(0.985, 1.02)), 2)
                    snap_id += 1
                    out["inventory_snapshot"].append({
                        "snapshot_id": snap_id, "warehouse_id": wh, "sku_id": sk,
                        "snapshot_date": _iso(dd), "on_hand_qty": round(on_hand, 2),
                        "reserved_qty": reserved, "in_transit_qty": transit,
                        "available_qty": avail,
                        "stock_value": round(on_hand * sku_row["unit_cost"], 2),
                        "age_days_avg": age,
                    })
                    # 流水: 出库/入库/调整
                    n_mov = rng.choices([0, 1, 2, 3], weights=[0.18, 0.42, 0.29, 0.11], k=1)[0]
                    for _m in range(n_mov):
                        mtype = _w(rng, ["inbound", "outbound", "adjustment", "writeoff", "transfer_in", "transfer_out"],
                                   [0.28, 0.48, 0.1, 0.03, 0.06, 0.05])
                        q = {"inbound": rng.uniform(120, 900), "outbound": -rng.uniform(40, 520),
                             "adjustment": rng.uniform(-60, 60), "writeoff": -rng.uniform(5, 90),
                             "transfer_in": rng.uniform(30, 260), "transfer_out": -rng.uniform(30, 260)}[mtype]
                        mts = datetime(dd.year, dd.month, dd.day, rng.randint(6, 22), rng.randint(0, 59), rng.randint(0, 59))
                        mov_id += 1
                        out["inventory_movement"].append({
                            "movement_id": mov_id, "warehouse_id": wh, "sku_id": sk,
                            "movement_date": _iso(dd), "ts_utc": _fmt(mts), "movement_type": mtype,
                            "qty": round(q, 2), "unit_cost": sku_row["unit_cost"],
                            "reference_type": {"inbound": "po", "outbound": "so", "adjustment": "stocktake",
                                               "writeoff": "stocktake", "transfer_in": "so", "transfer_out": "so"}[mtype],
                            "reference_id": "PO%05d" % rng.randint(1, max(1, po_id)) if mtype == "inbound" else "SO%05d" % rng.randint(1, 4000),
                        })
    return out


def write_db(db_path: str = DB_PATH, data=None) -> dict:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    if os.path.exists(db_path):
        os.remove(db_path)
    with open(SCHEMA_PATH, "r", encoding="utf-8") as fh:
        schema_sql = fh.read()
    data = data or build()
    conn = sqlite3.connect(db_path)
    conn.executescript(schema_sql)
    conn.execute("PRAGMA foreign_keys = ON")
    insert_order = [
        "tenant", "fx_rate", "shop_order", "order_item", "return_request", "return_reversal",
        "saas_account", "account_activity", "subscription_event",
        "warehouse", "sku", "supplier", "purchase_order",
        "inventory_snapshot", "inventory_movement",
    ]
    for table in insert_order:
        rows = data.get(table) or []
        if not rows:
            continue
        cols = list(rows[0].keys())
        sql = "INSERT INTO %s (%s) VALUES (%s)" % (
            table, ",".join(cols), ",".join(["?"] * len(cols)))
        conn.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
    conn.commit()
    counts = {}
    for table in data:
        counts[table] = conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
    conn.close()
    meta = {
        "seed": SEED, "data_start": _iso(DATA_START), "data_end": _iso(DATA_END),
        "snapshot_start": _iso(SNAP_START), "table_counts": counts,
        "total_rows": sum(counts.values()),
    }
    with open(os.path.join(os.path.dirname(db_path), "seed_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    return meta


if __name__ == "__main__":
    m = write_db()
    print(json.dumps(m, ensure_ascii=False, indent=2))
