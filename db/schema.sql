-- ============================================================
-- 企业级 Text-to-SQL / ChatBI 作品集 —— 多业务域 SQLite Schema
-- 表数量: 15 张 (满足 12~15 硬约束), 共享维度 2 张 + 业务表 13 张
-- 业务域:
--   D0 公共维度 : tenant(多租户隔离根) / fx_rate(多币种汇率)
--   D1 跨境电商退换货 : shop_order / order_item / return_request / return_reversal
--   D2 SaaS 订阅留存 : saas_account / account_activity / subscription_event
--   D3 供应链库存周转 : warehouse / sku / inventory_snapshot / inventory_movement
--                      purchase_order / supplier
-- 时间列统一约定:
--   *_utc    UTC 绝对时刻 'YYYY-MM-DD HH:MM:SS'
--   *_local  业务本地时刻 'YYYY-MM-DD HH:MM:SS' (受 tenant.time_zone 影响)
--   *_date   仅日期 'YYYY-MM-DD'
-- 金额列统一约定:
--   *_local  原币金额   *_cny 折算人民币 (汇率见 fx_rate)
-- ============================================================

PRAGMA foreign_keys = ON;

-- ---------- D0 公共维度 ----------

-- 租户(多租户隔离根表): 所有业务表通过 tenant_id 归属
CREATE TABLE tenant (
    tenant_id           INTEGER PRIMARY KEY,
    tenant_name         TEXT    NOT NULL,
    region              TEXT    NOT NULL,          -- CN / US / EU / JP / UK
    time_zone           TEXT    NOT NULL,          -- IANA 时区
    settlement_currency TEXT    NOT NULL,          -- 结算币种
    created_at_utc      TEXT    NOT NULL
);

-- 币种汇率表(多币种, 交易日粒度): 1 unit(from_currency) = rate unit(to_currency)
CREATE TABLE fx_rate (
    fx_id           INTEGER PRIMARY KEY,
    rate_date       TEXT    NOT NULL,
    from_currency   TEXT    NOT NULL,
    to_currency     TEXT    NOT NULL,
    rate            REAL    NOT NULL,
    UNIQUE (rate_date, from_currency, to_currency)
);

-- ---------- D1 跨境电商退换货 ----------

CREATE TABLE shop_order (
    order_id        INTEGER PRIMARY KEY,
    tenant_id       INTEGER NOT NULL REFERENCES tenant(tenant_id),
    order_no        TEXT    NOT NULL UNIQUE,
    channel         TEXT    NOT NULL,              -- amazon / shopee / tiktok / aliexpress
    marketplace     TEXT    NOT NULL,              -- US / DE / JP / UK / CN
    customer_id     TEXT    NOT NULL,
    order_date      TEXT    NOT NULL,              -- 下单本地日
    order_ts_utc    TEXT    NOT NULL,
    order_ts_local  TEXT    NOT NULL,              -- 店铺时区本地时刻
    order_currency  TEXT    NOT NULL,              -- 订单币种
    fx_rate_to_cny  REAL    NOT NULL,              -- 下单日折人民币汇率
    gross_amount    REAL    NOT NULL,              -- 订单币种金额
    net_amount_cny  REAL    NOT NULL,              -- 折人民币净额(已扣退款)
    item_count      INTEGER NOT NULL,
    is_returned     INTEGER NOT NULL DEFAULT 0    -- 是否发生过退换货
);

CREATE TABLE order_item (
    item_id         INTEGER PRIMARY KEY,
    order_id        INTEGER NOT NULL REFERENCES shop_order(order_id),
    sku             TEXT    NOT NULL,
    category        TEXT    NOT NULL,              -- apparel / electronics / home / beauty
    qty             INTEGER NOT NULL,
    unit_price      REAL    NOT NULL,              -- 原币
    line_amount     REAL    NOT NULL,
    unit_price_cny  REAL    NOT NULL
);

-- 退换货申请(含退款结算字段; 退单冲正由 return_reversal 记录)
CREATE TABLE return_request (
    return_id          INTEGER PRIMARY KEY,
    order_id           INTEGER NOT NULL REFERENCES shop_order(order_id),
    tenant_id          INTEGER NOT NULL REFERENCES tenant(tenant_id),
    return_type        TEXT    NOT NULL,          -- refund_only / exchange / partial_refund
    reason_code        TEXT    NOT NULL,          -- size_fit / quality_defect / no_longer_needed / damaged_in_transit / description_mismatch
    is_quality_issue   INTEGER NOT NULL,          -- 是否质量问题(区分七天无理由)
    request_ts_utc     TEXT    NOT NULL,
    request_date       TEXT    NOT NULL,
    approved           INTEGER NOT NULL,          -- 是否通过审核
    refund_amount      REAL    NOT NULL,          -- 申请退款额(原币)
    refund_amount_cny  REAL    NOT NULL,
    days_since_delivery INTEGER NOT NULL,         -- 距签收天数(时效判定)
    is_reversed        INTEGER NOT NULL DEFAULT 0,-- 退单冲正标记
    settled_ts_utc     TEXT,                      -- 退款结算时刻(未结算为 NULL)
    settled_date       TEXT,
    settle_currency    TEXT,
    settle_amount      REAL,
    settle_amount_cny  REAL,
    settle_channel     TEXT,                      -- paypal / alipay / stripe
    settle_status      TEXT                       -- succeeded / processing / failed / NULL
);

-- 退单冲正流水: 一条冲正抵消一条原退单(原单置 is_reversed=1)
CREATE TABLE return_reversal (
    reversal_id        INTEGER PRIMARY KEY,
    original_return_id INTEGER NOT NULL REFERENCES return_request(return_id),
    reversal_ts_utc    TEXT    NOT NULL,
    reversal_date      TEXT    NOT NULL,
    reversal_reason    TEXT    NOT NULL,          -- duplicate_entry / misapplied_policy / customer_cancel / system_error
    reversed_amount    REAL    NOT NULL,          -- 冲正金额(正数, 语义上抵消原退单)
    operator_role      TEXT    NOT NULL           -- cs_agent / auto_rule / finance
);

-- ---------- D2 SaaS 订阅留存 ----------

CREATE TABLE saas_account (
    account_id       INTEGER PRIMARY KEY,
    tenant_id        INTEGER NOT NULL REFERENCES tenant(tenant_id),
    account_name     TEXT    NOT NULL,
    plan_code        TEXT    NOT NULL,            -- free / starter / pro / enterprise
    signup_date      TEXT    NOT NULL,
    signup_ts_utc    TEXT    NOT NULL,
    country          TEXT    NOT NULL,
    billing_currency TEXT    NOT NULL,
    mrr_local        REAL    NOT NULL,            -- 当前月度经常性收入(原币)
    is_churned       INTEGER NOT NULL DEFAULT 0,
    churn_date       TEXT                        -- 流失日, 未流失为 NULL
);

-- 每日活跃事件(7 日留存 / 滚动留存 / 留存窗口的事实表)
CREATE TABLE account_activity (
    activity_id      INTEGER PRIMARY KEY,
    account_id       INTEGER NOT NULL REFERENCES saas_account(account_id),
    activity_date    TEXT    NOT NULL,
    ts_utc           TEXT    NOT NULL,
    session_count    INTEGER NOT NULL,
    event_type       TEXT    NOT NULL,            -- login / report_view / export / collaborate
    duration_minutes REAL    NOT NULL
);

-- 订阅生命周期事件(留存归因 / 口径归因)
CREATE TABLE subscription_event (
    event_id         INTEGER PRIMARY KEY,
    account_id       INTEGER NOT NULL REFERENCES saas_account(account_id),
    event_type       TEXT    NOT NULL,            -- signup / upgrade / downgrade / renewal / churn / reactivation
    event_date       TEXT    NOT NULL,
    ts_utc           TEXT    NOT NULL,
    prev_plan        TEXT,
    new_plan         TEXT,
    mrr_delta_local  REAL    NOT NULL
);

-- ---------- D3 供应链库存周转 ----------

CREATE TABLE warehouse (
    warehouse_id     INTEGER PRIMARY KEY,
    tenant_id        INTEGER NOT NULL REFERENCES tenant(tenant_id),
    warehouse_code   TEXT    NOT NULL,
    warehouse_name   TEXT    NOT NULL,
    region           TEXT    NOT NULL,
    capacity_units   INTEGER NOT NULL,
    timezone         TEXT    NOT NULL
);

CREATE TABLE sku (
    sku_id           INTEGER PRIMARY KEY,
    tenant_id        INTEGER NOT NULL REFERENCES tenant(tenant_id),
    sku_code         TEXT    NOT NULL,
    product_name     TEXT    NOT NULL,
    category         TEXT    NOT NULL,            -- raw_material / finished / packaging / spare
    unit_cost        REAL    NOT NULL,
    shelf_life_days  INTEGER NOT NULL,
    is_hazardous     INTEGER NOT NULL DEFAULT 0,
    UNIQUE (tenant_id, sku_code)
);

-- 库存快照(逐仓逐日结存; 库存周转天数的事实表)
CREATE TABLE inventory_snapshot (
    snapshot_id      INTEGER PRIMARY KEY,
    warehouse_id     INTEGER NOT NULL REFERENCES warehouse(warehouse_id),
    sku_id           INTEGER NOT NULL REFERENCES sku(sku_id),
    snapshot_date    TEXT    NOT NULL,
    on_hand_qty      REAL    NOT NULL,
    reserved_qty     REAL    NOT NULL,
    in_transit_qty   REAL    NOT NULL,
    available_qty    REAL    NOT NULL,
    stock_value      REAL    NOT NULL,
    age_days_avg     REAL    NOT NULL,            -- 平均库龄
    UNIQUE (warehouse_id, sku_id, snapshot_date)
);

-- 出入库流水(周转与缺货归因)
CREATE TABLE inventory_movement (
    movement_id      INTEGER PRIMARY KEY,
    warehouse_id     INTEGER NOT NULL REFERENCES warehouse(warehouse_id),
    sku_id           INTEGER NOT NULL REFERENCES sku(sku_id),
    movement_date    TEXT    NOT NULL,
    ts_utc           TEXT    NOT NULL,
    movement_type    TEXT    NOT NULL,            -- inbound / outbound / transfer_in / transfer_out / adjustment / writeoff
    qty              REAL    NOT NULL,            -- 出库为负, 入库为正
    unit_cost        REAL    NOT NULL,
    reference_type   TEXT    NOT NULL,            -- po / so / stocktake / return
    reference_id     TEXT
);

-- 采购订单(供应商绩效与前置期)
CREATE TABLE purchase_order (
    po_id            INTEGER PRIMARY KEY,
    tenant_id        INTEGER NOT NULL REFERENCES tenant(tenant_id),
    warehouse_id     INTEGER NOT NULL REFERENCES warehouse(warehouse_id),
    supplier_id      INTEGER NOT NULL REFERENCES supplier(supplier_id),
    po_date          TEXT    NOT NULL,
    expected_date    TEXT    NOT NULL,
    received_date    TEXT,
    status           TEXT    NOT NULL,            -- open / partial / received / overdue
    currency         TEXT    NOT NULL,
    total_amount     REAL    NOT NULL,
    total_amount_cny REAL    NOT NULL,
    line_count       INTEGER NOT NULL,
    lead_time_days   INTEGER NOT NULL
);

-- 供应商
CREATE TABLE supplier (
    supplier_id      INTEGER PRIMARY KEY,
    tenant_id        INTEGER NOT NULL REFERENCES tenant(tenant_id),
    supplier_name    TEXT    NOT NULL,
    country          TEXT    NOT NULL,
    default_lead_days INTEGER NOT NULL,
    on_time_rate     REAL    NOT NULL,            -- 准时交付率 0~1
    currency         TEXT    NOT NULL
);

-- ---------- 索引 ----------
CREATE INDEX idx_order_tenant_date ON shop_order(tenant_id, order_date);
CREATE INDEX idx_order_channel     ON shop_order(channel, order_date);
CREATE INDEX idx_item_order        ON order_item(order_id);
CREATE INDEX idx_item_sku          ON order_item(sku);
CREATE INDEX idx_return_order      ON return_request(order_id);
CREATE INDEX idx_return_date       ON return_request(request_date);
CREATE INDEX idx_return_tenant     ON return_request(tenant_id, request_date);
CREATE INDEX idx_reversal_orig     ON return_reversal(original_return_id);
CREATE INDEX idx_act_account_date  ON account_activity(account_id, activity_date);
CREATE INDEX idx_act_date          ON account_activity(activity_date);
CREATE INDEX idx_subevent_account  ON subscription_event(account_id, event_date);
CREATE INDEX idx_subevent_type     ON subscription_event(event_type, event_date);
CREATE INDEX idx_snap_ws_date      ON inventory_snapshot(warehouse_id, snapshot_date);
CREATE INDEX idx_snap_sku_date     ON inventory_snapshot(sku_id, snapshot_date);
CREATE INDEX idx_mov_ws_date       ON inventory_movement(warehouse_id, movement_date);
CREATE INDEX idx_mov_sku_date      ON inventory_movement(sku_id, movement_date);
CREATE INDEX idx_po_tenant_date    ON purchase_order(tenant_id, po_date);
CREATE INDEX idx_po_status         ON purchase_order(status, po_date);
CREATE INDEX idx_po_supplier       ON purchase_order(supplier_id, po_date);
CREATE INDEX idx_fx_date           ON fx_rate(rate_date, from_currency, to_currency);
