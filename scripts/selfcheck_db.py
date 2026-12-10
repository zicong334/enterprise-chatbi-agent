"""数据库自检 —— 在真实 SQLite 库上执行行数与边界数据核对.

用法: python scripts/selfcheck_db.py
退出码: 0 全部通过; 1 存在违规。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "chatbi.db")
MIN_TABLES, MAX_TABLES = 12, 15


def main() -> int:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    checks: list[tuple[str, bool, str]] = []

    def one(sql, args=()):
        r = conn.execute(sql, args).fetchone()
        return r[0] if r else None

    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    counts = {n: one(f"SELECT COUNT(*) FROM {n}") for n in names}
    total = sum(counts.values())

    checks.append(("表数在 12~15 之间", MIN_TABLES <= len(names) <= MAX_TABLES, f"{len(names)} 张表"))
    checks.append(("PRAGMA integrity_check = ok", one("PRAGMA integrity_check") == "ok", str(one("PRAGMA integrity_check"))))
    fk = len(conn.execute("PRAGMA foreign_key_check").fetchall())
    checks.append(("无外键违规", fk == 0, f"{fk} 条"))
    checks.append(("总行数 >= 10 万", total >= 100000, f"{total} 行"))

    # 业务边界: 跨表引用必须同租户
    q = {
        "退单与订单同租户": "SELECT COUNT(*) FROM return_request r JOIN shop_order o ON o.order_id=r.order_id WHERE r.tenant_id<>o.tenant_id",
        "采购单与供应商同租户": "SELECT COUNT(*) FROM purchase_order p JOIN supplier s ON s.supplier_id=p.supplier_id WHERE p.tenant_id<>s.tenant_id",
        "采购单与仓库同租户": "SELECT COUNT(*) FROM purchase_order p JOIN warehouse w ON w.warehouse_id=p.warehouse_id WHERE p.tenant_id<>w.tenant_id",
        "库存快照与仓库/SKU同租户": "SELECT COUNT(*) FROM inventory_snapshot s JOIN warehouse w ON w.warehouse_id=s.warehouse_id JOIN sku k ON k.sku_id=s.sku_id WHERE w.tenant_id<>k.tenant_id",
        "冲正记录无孤儿": "SELECT COUNT(*) FROM return_reversal rr LEFT JOIN return_request r ON r.return_id=rr.original_return_id WHERE r.return_id IS NULL",
        "冲正金额与原退单一致": "SELECT COUNT(*) FROM return_reversal rr JOIN return_request r ON r.return_id=rr.original_return_id WHERE ABS(rr.reversed_amount-r.refund_amount)>0.005",
        "质量问题标记与原因一致": "SELECT COUNT(*) FROM return_request WHERE is_quality_issue <> (CASE WHEN reason_code IN ('quality_defect','damaged_in_transit','description_mismatch') THEN 1 ELSE 0 END)",
        "订单缺当日汇率": "SELECT COUNT(*) FROM shop_order o WHERE o.order_currency<>'CNY' AND NOT EXISTS (SELECT 1 FROM fx_rate f WHERE f.rate_date=o.order_date AND f.from_currency=o.order_currency)",
        "订单汇率与汇率表一致": "SELECT COUNT(*) FROM shop_order o JOIN fx_rate f ON f.rate_date=o.order_date AND f.from_currency=o.order_currency WHERE o.order_currency<>'CNY' AND ABS(o.fx_rate_to_cny-f.rate)>1e-6",
        "无负库存": "SELECT COUNT(*) FROM inventory_snapshot WHERE on_hand_qty<0",
        "库存快照唯一": "SELECT COUNT(*) FROM (SELECT warehouse_id,sku_id,snapshot_date,COUNT(*) n FROM inventory_snapshot GROUP BY 1,2,3 HAVING n>1)",
        "订单标记与退单一致": "SELECT COUNT(*) FROM shop_order o WHERE o.is_returned <> (SELECT COUNT(*) FROM return_request r WHERE r.order_id=o.order_id)",
        "订单行金额自洽": "SELECT COUNT(*) FROM order_item WHERE ABS(line_amount-unit_price*qty)>0.02",
    }
    for label, sql in q.items():
        v = one(sql)
        checks.append((label, v == 0, f"{v} 条违规"))

    # 关键业务计数(仅记录, 不断言)
    facts = {
        "订单总数": counts.get("shop_order"),
        "订单行总数": counts.get("order_item"),
        "退单总数": counts.get("return_request"),
        "冲正退单数": one("SELECT COUNT(*) FROM return_request WHERE is_reversed=1"),
        "冲正流水数": counts.get("return_reversal"),
        "已批准零退款单": one("SELECT COUNT(*) FROM return_request WHERE approved=1 AND refund_amount=0"),
        "结算失败单": one("SELECT COUNT(*) FROM return_request WHERE settle_status='failed'"),
        "逾期采购单": one("SELECT COUNT(*) FROM purchase_order WHERE status='overdue'"),
        "流失账户": one("SELECT COUNT(*) FROM saas_account WHERE is_churned=1"),
        "回流事件": one("SELECT COUNT(*) FROM subscription_event WHERE event_type='reactivation'"),
        "总行数": total,
        "数据跨度": one("SELECT MIN(order_date)||'~'||MAX(order_date) FROM shop_order"),
        "覆盖月份数": one("SELECT COUNT(DISTINCT substr(order_date,1,7)) FROM shop_order"),
    }
    conn.close()

    ok = all(c[1] for c in checks)
    print("=" * 66)
    print("数据库自检")
    print("=" * 66)
    for label, passed, detail in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {label:<28s} {detail}")
    print("-" * 66)
    print("关键计数:")
    for k, v in facts.items():
        print(f"  {k:<16s} {v}")
    print("-" * 66)
    print(f"总判定: {'全部通过' if ok else '存在失败项'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
