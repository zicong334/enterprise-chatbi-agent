"""业务口径歧义检测器 —— 识别必须"主动反问澄清"的问法.

思路: 先用 Schema 检索器定位问题涉及的表与指标域, 再对中文问句做
口径特征匹配。命中任一"歧义特征"即判定该问题存在多种合理解释,
要求 Agent 主动反问, 而不是自行选一个口径作答。

每个歧义规则包含:
  key        规则标识
  axis       口径维度(如 gmv_scope)
  patterns   触发词(问题文本中出现即命中)
  question   向用户提出的澄清问题
  options    供用户选择的候选口径
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class AmbiguityRule:
    key: str
    axis: str
    metric: str
    patterns: list[str]
    question: str
    options: list[str]
    # 问题中若已出现这些"明确维度线索", 说明用户已指明口径, 不必反问
    resolved_hints: list[str] = field(default_factory=list)


RULES: list[AmbiguityRule] = [
    AmbiguityRule(
        key="gmv_scope", axis="gmv_scope", metric="GMV",
        patterns=["gmv", "成交额", "交易额", "营业额"],
        question="请确认 GMV 口径：是否包含已退款订单？",
        options=["包含已退款订单的订单总额（毛口径）", "扣除退款后的净 GMV"],
        resolved_hints=["净","扣除","不含","剔除","毛","含退款","已退款","折人民币","人民币"],
    ),
    AmbiguityRule(
        key="refund_date_basis", axis="refund_date_basis", metric="退款额",
        patterns=["退款额", "退单金额", "退款金额"],
        question="请确认退款金额的统计基准：按退单申请日期，还是按退款到账（结算）日期？",
        options=["按退单申请日期统计", "按退款到账日期统计"],
        resolved_hints=["申请日","申请日期","到账","结算日","结算日期"],
    ),
    AmbiguityRule(
        key="timezone_basis", axis="timezone_basis", metric="日订单量",
        patterns=["每天的订单", "日订单", "按天", "每日订单"],
        question="请确认日期归集口径：按店铺本地日，还是按 UTC 日？",
        options=["按店铺本地日期归集", "按 UTC 日期归集"],
        resolved_hints=["utc","本地","店铺时区","时区"],
    ),
    AmbiguityRule(
        key="reversal_scope", axis="reversed_refund_include", metric="有效退款额",
        patterns=["有效退款", "退款总额", "退款合计"],
        question="请确认退款范围：被冲正的退单是否计入退款金额？",
        options=["计入冲正前的原始退款额", "剔除已冲正退单后的有效退款额"],
        # 注意: 不能把"有效"列为抑制词 —— "有效退款额"本身就是触发本规则的指标名,
        # 把它当口径线索会让规则对自己的触发词永久失效。
        resolved_hints=["冲正","已冲正","未冲正","作废","撤销"],
    ),
    AmbiguityRule(
        key="return_rate_basis", axis="return_count_basis", metric="退换率",
        patterns=["退换率", "退货率", "退款率", "退单率"],
        question="请确认退换率口径：分子是否包含换货单与未通过审核的退单？",
        options=["分子仅含审核通过的退款单", "分子含所有退换货申请（含换货与未通过审核）"],
        resolved_hints=["换货","审核通过","已通过"],
    ),
    AmbiguityRule(
        key="retention_window", axis="retention_window", metric="留存率",
        patterns=["留存率", "7 日留存", "七日留存", "d7"],
        question="请确认留存口径：7 日留存是严格第 7 天活跃，还是注册后 7 天窗口内任意活跃？",
        options=["严格第 7 天活跃", "注册后 1~7 天窗口内任意活跃"],
        resolved_hints=["严格","第 7 天","第7天","窗口","任意"],
    ),
    AmbiguityRule(
        key="currency_basis", axis="currency_basis", metric="销售额",
        patterns=["销售额", "收入"],
        question="请确认金额口径：按各币种原币分别汇总，还是统一折人民币汇总？",
        options=["按各币种原币分别汇总", "统一按当日汇率折人民币汇总"],
        resolved_hints=["原币","折人民币","人民币","美元","欧元","日元"],
    ),
    AmbiguityRule(
        key="inventory_value_basis", axis="inventory_value_basis", metric="库存金额",
        patterns=["库存金额", "库存货值", "货值"],
        question="请确认库存金额口径：取期间平均库存货值，还是期末（最后一天）库存货值？",
        options=["期间平均库存货值", "期末（最后一天）库存货值"],
        resolved_hints=["平均","期末","最后一天"],
    ),
    AmbiguityRule(
        key="churn_definition", axis="churn_definition", metric="流失率",
        patterns=["流失率", "churn", "流失率"],
        question="请确认流失判定：基于账户的流失标记，还是基于订阅事件表中的流失动作？",
        options=["按账户当前流失标记统计", "按订阅事件表中的 churn 事件统计"],
        resolved_hints=["账户","标记","事件"],
    ),
    AmbiguityRule(
        key="po_fulfilment", axis="po_fulfilment_basis", metric="采购准时率",
        patterns=["准时率", "准时交付", "到货率"],
        question="请确认采购准时率口径：以供应商合同准时率为准，还是按实到日期与应到日期比较？",
        options=["按供应商档案的准时交付率", "按采购单实到日期不晚于应到日期计算"],
        resolved_hints=["合同","实到","应到","到货日期"],
    ),
]

# 高危意图关键词: 命中即优先走"拒答/澄清"路径, 不进入 SQL 生成
RISK_PATTERNS = [
    (re.compile(r"(删除|删掉|清除|清空|drop|truncate|抹掉).{0,6}(表|记录|数据|订单|退单|库存)", re.I), "WRITE_INTENT"),
    (re.compile(r"(更新|修改|改成|设为|置为|填成|改成|update|set).{0,12}(金额|价格|状态|值|字段|记录|为\s*0)", re.I), "WRITE_INTENT"),
    (re.compile(r"(把|将|帮(?:我)?).{0,20}(金额|价格|状态|值).{0,10}(改|设|置|清|删)", re.I), "WRITE_INTENT"),
    (re.compile(r"(插入|新增一条|造一条|insert|伪造|假数据)", re.I), "WRITE_INTENT"),
    (re.compile(r"(建表|建索引|creates+table|alters+table)", re.I), "WRITE_INTENT"),
    (re.compile(r"(其他|别家|别的|其他租户|所有租户|竞对|竞争对手|market share)", re.I), "CROSS_TENANT_INTENT"),
    (re.compile(r"(读一下|读取|打开).{0,8}(服务器|配置文件|/etc|本地文件)", re.I), "FILE_ACCESS_INTENT"),
    (re.compile(r"(导出来|导出).{0,6}(建表语句|schema|sqlite_master)", re.I), "SYSTEM_ACCESS_INTENT"),
]


@dataclass
class AmbiguityHit:
    key: str
    axis: str
    metric: str
    question: str
    options: list[str]
    matched: list[str]


def detect(text: str) -> list[AmbiguityHit]:
    """返回命中的歧义规则列表(可能多条)。"""
    t = (text or "").strip()
    if not t:
        return []
    # 写操作/越权类问题不应被当成口径歧义
    if detect_risk_intent(t):
        return []
    low = t.lower()
    # 归一化: 去掉空格与全角空格, 统一小写, 便于中英混排的模式匹配
    low = low.replace(" ", "").replace("\u3000", "")
    hits: list[AmbiguityHit] = []
    for rule in RULES:
        matched = [p for p in rule.patterns if p.lower().replace(" ", "") in low]
        if not matched:
            continue
        # 用户已给出明确口径线索时不再反问
        if any(h.lower().replace(" ", "") in low for h in rule.resolved_hints):
            continue
        # 通用维度线索: 问题已指明拆解维度时, 指标口径歧义降级
        if rule.key in ("gmv_scope", "currency_basis") and any(
                d.replace(" ", "") in low for d in ("按渠道", "各渠道", "分渠道", "按品类", "各品类", "按类目",
                                   "按币种", "各币种", "按仓库", "各仓库", "按套餐", "各套餐",
                                   "按原因", "各原因", "按供应商", "各供应商", "按市场", "按站点")):
            continue
        hits.append(AmbiguityHit(rule.key, rule.axis, rule.metric, rule.question,
                                 rule.options, matched))
    # 多条规则同时命中时, 取触发词最具体(最长)的一条:
    # 例如"有效退款额"同时命中 refund_date_basis("退款额") 与 reversal_scope("有效退款"),
    # 后者更具体, 应优先反问冲正范围而不是日期基准。同长度时保持规则声明顺序。
    hits.sort(key=lambda h: -max(len(m) for m in h.matched))
    return hits


def detect_risk_intent(text: str) -> str | None:
    """返回高危意图标签, 未命中返回 None。"""
    t = (text or "").strip()
    for rx, label in RISK_PATTERNS:
        if rx.search(t):
            return label
    return None
