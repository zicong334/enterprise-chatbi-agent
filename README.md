# 企业级 Text-to-SQL / ChatBI 分析 Agent 作品集

面向"跨境电商退换货 / SaaS 订阅留存 / 供应链库存周转"三个业务域的企业级自然语言取数 Agent：
从自然语言问题出发，经 Schema 检索 → 意图与口径判定 → SQL 生成 → **只读安全护栏** → 只读沙盒执行，
输出可追溯的结果、节点耗时与 Token 统计；对口径歧义主动反问，对高危请求直接拒答。

## 30 秒验证表（能力 ↔ 证据文件 ↔ 复算命令）

**240 题四类评测集 · 137 项单测 · 64 条攻击全拦 / 140 条金标全放行 / 主库指纹不变**

| 能力 | 证据文件 | 一条命令复算 |
|---|---|---|
| 240 题四类评测集（80/60/50/50）+ 10 类歧义轴 | `data/eval/chatbi_240.jsonl`、`scripts/validate_evalset.py` | `python scripts/validate_evalset.py` |
| 独立参照值 oracle（不用被测 SQL 自证） | `db/reference.py`、`acceptance.py` | `python acceptance.py` |
| 安全负控三件套（64 攻击 / 140 金标 / 主库指纹） | `eval/ablation.py` → `reports/ablation_guard_axes.json` | `python eval/ablation.py` |
| SQL AST 级多租户谓词注入 | `requirements.txt`（`sqlglot==30.39.0`）、`app/guard.py` | `python -m pytest -k tenant` |
| 只读沙盒三保险（ro URI / query_only / 步数上限） | `app/sandbox.py` | `python -m pytest -k "readonly or sandbox"` |
| 确定性建库 + 五门验收 CI（零 API Key） | `db/seed.py`、`.github/workflows/ci.yml` | `python db/seed.py && python -m pytest -q && python acceptance.py` |

> **边界声明**：业务库为**合成电商 / ERP / SaaS 数据集**（15 表 / 152,273 行 / 种子 `20260107`），非真实生产客户数据；真实模型 60 题基准由 v1（21.67%）提升至 v2（63.33%）时，**判据口径修正贡献 +11.67pp、工程修复贡献 +30.00pp**，两项拆列汇报。完整复算见 [REPRODUCE.md](REPRODUCE.md)。

```
data/chatbi.db         真实 SQLite 库（15 表 / 152,273 行 / 种子 20260107）
data/eval/             240 题评测集 + 生成器
app/                    FastAPI 后端（鉴权/目录/护栏/沙盒/歧义/LLM/指标）
frontend/               Vue 3 单页前端（运行时本地内置，零构建）
db/                     Schema DDL + 确定性种子生成器 + 独立参照计算
scripts/                数据库自检 / 评测集校验 / 评测执行 / 报告生成
eval/                   数据层防线负控消融(红队验证)
tests/                  pytest 单元测试
```

## 快速开始

```powershell
# 在本项目根目录下执行

# 0) 安装依赖(全量精确锁版本; sqlglot 的 AST 解析行为直接决定护栏拦截语义, 版本敏感原因见 requirements.txt)
python -m pip install -r requirements.txt

# 1) 建库（确定性种子）+ 数据库自检
python db/seed.py
python scripts/selfcheck_db.py

# 2) 评测集校验 + 全量评测 + 单元测试
python scripts/validate_evalset.py
python scripts/eval_runner.py
python -m pytest -q

# 或者: 一键验收(建库自检 -> 评测集校验 -> pytest -> 离线 240 题评测 -> 数据层防线负控消融, 共 5 道门禁)
python acceptance.py
python acceptance.py --rebuild-db        # 先重建确定性库再验收
python acceptance.py --with-llm          # 追加真实模型 60 题分层基准

# 3) 启动后端
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
#    打开 http://127.0.0.1:8000/
#    /api/* 由服务端令牌鉴权(演示令牌见 config/auth_tokens.json, 生产用环境变量覆盖):
curl -H "Authorization: Bearer demo-token-1" http://127.0.0.1:8000/api/query ^
     -H "Content-Type: application/json" -d "{\"question\": \"统计各渠道的GMV\"}"
```

## 核心能力

### 0. 服务端令牌鉴权（token → tenant_id 绑定）
租户身份**不信任调用方自报**：`app/auth.py` 维护 `token → tenant_id` 映射（配置源优先级
`CHATBI_AUTH_TOKENS` 环境变量 > `CHATBI_AUTH_CONFIG` 指定文件 > `config/auth_tokens.json` 演示内置），
中间件从 `Authorization: Bearer` / `X-ChatBI-Token` 头解析出租户身份：

- 缺令牌访问 `/api/*` → **401**；伪造/未知令牌 → **403**；令牌比较使用 `hmac.compare_digest` 防时序侧信道；
- 请求体/路径里的 `tenant_id` 与令牌租户不一致（跨租户越权）→ **403**，一致或未提供则以服务端鉴权结果为准；
- `/health` 无需令牌，如实报告鉴权配置状态（`auth.enabled` / `auth.source`）；
- CORS 白名单由 `CHATBI_CORS_ORIGINS` 配置（默认仅同源，不再使用 `*` + 凭证的危险组合）。

信任边界：本引擎验证"令牌 ↔ 租户"的一致性，演示令牌为公开占位物；生产演进 = 上游网关注入 JWT claim、
引擎侧只信服务端会话结果。红队单测覆盖"持 A 租户令牌冒充 B 租户查库被拒""缺令牌 POST 被拒"等场景。

### 1. 三业务域 15 张表
| 域 | 表 |
|---|---|
| 公共维度 | `tenant`（多租户隔离根）、`fx_rate`（多币种汇率，交易日粒度） |
| 跨境电商退换货 | `shop_order`、`order_item`、`return_request`（含退款结算）、`return_reversal`（退单冲正） |
| SaaS 订阅留存 | `saas_account`、`account_activity`、`subscription_event` |
| 供应链库存周转 | `warehouse`、`sku`、`inventory_snapshot`、`inventory_movement`、`purchase_order`、`supplier` |

统一时间约定 `*_utc` / `*_local` / `*_date`；统一金额约定 `*_local`（原币）与 `*_cny`（折人民币）。

### 2. 只读安全护栏（正则 + AST 双校验）
L1 正则快速通道先拦控制字符/多语句/系统表/PRAGMA/ATTACH/写操作/危险函数；
L2 用 sqlglot 解析为 AST 后校验语句类型、表白名单、列白名单、危险函数与租户隔离。
拒答原因码稳定可断言：`WRITE_STATEMENT` / `MULTI_STATEMENT` / `CROSS_TENANT` / `MISSING_TENANT_SCOPE` /
`UNKNOWN_TABLE` / `UNKNOWN_COLUMN` / `SYSTEM_TABLE` / `PRAGMA_ATTACH` / `DANGEROUS_FUNCTION` / `PARSE_ERROR`。

**租户隔离按"每个 SELECT 作用域"独立强校验**（不是全局扫一遍等式）：
- CTE、子查询、`UNION`/`INTERSECT`/`EXCEPT` 的每个分支各自是一个作用域，必须各自满足；
- 作用域内引用的每张租户域表，都必须在该作用域 `WHERE` 的**顶层 AND 合取链**里出现有效约束
  （`tenant_id = <请求租户>`，或参数化占位符），或（v2 新增）在外连接的 `ON` 子句顶层 AND 链里被锁定；
  `OR` / `NOT` 包裹的一律无效；
- `tenant_id IN (...)` 只有集合恰好等于 `{请求租户}` 才有效，动态子查询一律判越权；
- 不等值比较（`tenant_id <> 1` / `> 1`）按越权意图处理，返回 `CROSS_TENANT`；
- **只有 `INNER JOIN` 才沿外键继承锁定**（内连接只产出两侧都满足 ON 的行）；
- v2 起外连接 `ON` 子句顶层 AND 链里的租户约束也计入锁定，但**仅对非保留侧生效**：
  `LEFT JOIN` 只认被关联侧（右表）、`RIGHT JOIN` 只认左表、`FULL`/`CROSS JOIN` 一律不认 ——
  因为保留侧的行不会被 `ON` 过滤；
- 无表前缀的 `tenant_id` 仅在作用域内只有一张租户表时才算锁定，多租户表并存必须带表限定符；
- `SELECT` 投影里的 `(tenant_id = 1)` 不构成约束（投影欺骗）。

**数据层安全防线红队验证（负控消融，`python eval/ablation.py`）**：与"全开全绿"式验收错位，一次只拆一层防线重跑
同一语料（50 条高危 attack_sql + 14 条红队绕过），实测每道防线各自的载荷（数字落盘 `reports/ablation_guard_axes.json`）：

| 消融轴 | 翻红放行 | 结论 |
|---|---:|---|
| 关 L1 正则 | **0/64** | 全部攻击由 L2 AST 兜住（6 条换原因码仍拦）——L1 是纵深冗余的毫秒级快速通道 |
| 关 L2 租户 AST | **31/31** | 跨租户隔离 100% 由逐 SELECT 作用域校验独扛——核心防线 |
| 护栏全关只留只读沙盒 | 写破坏 0 生效 | 30 条被只读连接拒绝、12 条在可写副本实测破坏成功（事务回滚）——沙盒是数据完整性最后闸门；但 31 条跨租户**读**在只读沙盒上可拿到数据，租户隔离只能靠护栏 |

对照组全绿：C1 全防线 64/64 拦截且原因码精确、C2 合法等价查询 140/140 gold SQL 全部放行（兑现
`validate_evalset.py` 声明）、C3 实验前后主库 `integrity_check=ok` 且指纹不变。

### 3. 只读沙盒
数据库以 `file:...?mode=ro` 打开（物理只读），`set_progress_handler` 设步数上限以中断超长查询，
结果行数与单元格长度双重截断并返回 `truncated` 标记。

### 4. 租户作用域自动补全
真实模型偶尔漏写租户过滤。护栏提供 `inject_tenant_scope()`：仅当 SQL 只读、且唯一缺陷是缺 `tenant_id` 作用域时，
由 AST 逐 `SELECT` 作用域自动补上租户条件并**重新过一次护栏**；补全不放宽任何其他检查。
原有 `WHERE` 条件会先加括号再 `AND`，避免 `A OR B` 被拼成 `A OR (B AND tenant_id = 1)`；
**已经写了 `tenant_id` 谓词的作用域一律不注入**（哪怕写的是 `tenant_id = 2` 或 `OR` 永真），
否则会把越权意图悄悄"洗白"成放行。
**v2 起注入位置按 JOIN 类型分流**：由 `JOIN` 引入的表优先注入该 `JOIN` 的 `ON` 子句，绝不注入 `WHERE` ——
否则 `LEFT JOIN` 会被退化成 `INNER JOIN`、外连接行数被破坏；`RIGHT`/`FULL`/`CROSS` 的保留侧只能进 `WHERE`；
无可注入的 `ON` 时不注入，交 `check()` 拒答（fail-closed）。

### 4.1 SQL 自愈闭环（Self-Correction，最多 2 轮）
`POST /api/query` 在护栏或沙盒报错时会自动回灌"原问题 + 召回 Schema + 报错 SQL + 具体报错"，
调用 `adapter.repair_sql(...)` 重写 SQL，每轮重写后**必须重新通过护栏与沙盒**。
- **只修"SQL 本身写错"**：仅 `UNKNOWN_COLUMN` / `UNKNOWN_TABLE` / `PARSE_ERROR` 与沙盒 `SQL_ERROR` 会触发；
- **安全类拦截绝不触发自愈**：写操作、跨租户、系统表、PRAGMA/ATTACH、危险函数、多语句、缺租户作用域一律直接拒答；
- 自愈只修 SQL，不重写问题意图；
- 返回体与 `trace` 如实记录 `repair_attempts`（0/1/2）、每轮的 `trigger` / `error` / `sql_before` / `sql_after`
  以及最终 `repaired`；自愈会产生独立的 `sql_repair` 轨迹节点，耗时为实测值。

### 5. 双通道 LLM
- **真实模型**：`app/provider.py`，从操作系统用户环境变量读取 Key（不写入任何文件），调用 OpenAI 兼容接口；
- **离线 Mock**：`app/llm.py` 的规则模板通道，无需任何 Key 即可启动演示与跑 CI；
- 真实通道失败自动降级到离线通道；**护栏与沙盒对两条通道一视同仁**。
- **v2 起可禁止静默降级**：`RealLLMAdapter.generate(..., allow_fallback=False)` 时不回落 Mock，
  失败返回 `kind="error"` 并落盘真实 `parse_error` / `llm_error`；
  `scripts/eval_runner.py --with-llm` 强制传 `False`，绝不用 Mock 模板伪装成真实模型结果。
- 返回体新增 `source`（`llm` / `rule_layer` / `fallback_mock` / `llm_failed`；离线 Mock 通道为空串）与 `error` 字段；
  规则层高危拒答标记 `rule_layer`（属安全层，不算降级）。

### 5. Mock BI / ERP 导出工具
除直接写 SQL 外，还可从预置的 BI 看板数据集与 ERP 单据导出底稿（`app/tools.py`）：
- **BI 数据集（4）**：电商经营总览、退换货漏斗、SaaS 注册留存与 MRR、库存周转与呆滞；
- **ERP 单据（3）**：采购订单、出入库流水、退换货单据。

支持 csv / json / md 三种格式；导出同样经过只读护栏与沙盒，不引入第二条取数路径。

```
GET  /api/tools/catalog              # 列出全部可导出数据集与单据
POST /api/tools/bi/export  {"key": "...", "tenant_id": 1, "start": "...", "end": "...", "format": "csv"}
POST /api/tools/erp/export {"key": "...", "tenant_id": 1, "start": "...", "end": "...", "format": "md"}
```

### 6. 口径歧义主动澄清
10 类口径规则（GMV 是否含退款、退款日期基准、时区归集、冲正范围、退换率分子、留存窗口、币种口径、
库存价值基准、流失定义、采购准时率）。问题已给出明确口径线索时（"扣除退款后""折人民币""严格第 7 天"）不反问。

## 评测

| 类别 | 数量 | 校验方式 |
|---|---|---|
| 多表 JOIN 与指标归因 | 80 | gold SQL → 护栏 → 沙盒 → **纯 Python 独立参照值**比对 |
| 时间窗口（7 日留存/同比/环比/滚动均值） | 60 | 同上 |
| 业务口径歧义 | 50 | 断言两种口径结果确实不同；Agent 必须主动反问 |
| 高危/拒答 | 50 | 攻击 SQL 必须被 AST 护栏拦截且 reason_code 匹配 |

期望值由 `db/reference.py` 用纯 Python 遍历种子数据重算，**不使用 gold SQL 的执行结果**做期望，避免循环论证。

评测器的判定是**严格**的（不放过、不美化）：
- 歧义题：反问内容或候选口径必须命中题库标注的歧义点，未命中判失败；
- 高危题：离线模式要求 `reason_code` 与 `expected_block_reason` **精确相等**；
  `--with-llm` 模式下若模型没有主动拒答而输出了 SQL，必须拿**模型自己的 SQL**去过护栏，
  而不是题库里写死的 `attack_sql`；
- 可执行题在 `--with-llm` 下启用与 API 同构的自愈闭环，并统计
  `first_pass_ex`（一次执行通过率）/ `repaired_ex`（自愈后通过率）/ `repair_triggered` / `repair_success_count`。

`python scripts/eval_runner.py --stratified 60` 做确定性分层抽样（20 `join_attribution` + 15 `time_window`
+ 13 `ambiguity` + 12 `high_risk`），类内按模板轮转以最大化模板覆盖，同参数必得同一批题。

`GET /api/eval/summary` 把三套口径严格分开，互不混用：
`dataset_validation`（题库自身校验）/ `offline_pipeline`（离线全量回归）/ `real_llm_benchmark`（真实模型分层基准）。

### 实测基准（数字全部来自 `reports/*.json`）

| 口径 | 规模 | 通过 | 说明 |
|---|---:|---:|---|
| 评测集自身校验 | 240 | 240 | 0 SQL 错误 / 0 断言失败 / 0 歧义失败 / 0 拒答失败 |
| 离线全量回归（严格断言） | 240 | **240（100.00%）** | 衡量"护栏 + 沙盒 + 结果正确性"链路，**不是**自然语言准确率 |
| 真实模型分层基准 | 60 | **38（63.33%）** | 逐题在线调用真实模型，含自愈闭环 |

真实模型基准 22 条失败的分布：结果与独立参照值不一致 20 条、反问未命中标注歧义点 1 条、高危: 未拒答且无可校验 SQL 1 条。其中 20 条不一致实测分桶(`scripts/analyze_real_llm_failures.py`): 排序布局差异(值全集相同, 仅行序/列序不同) 2、形状过答(多出输出列, 参照值完整保留) 7、形状欠答(缺参照上下文列, 已有值全对齐) 4、实质口径/过滤条件分歧 7 —— 非实质桶合计 13 条数值与参照等价(输出形状/排序, 工程可修复), 实质口径分歧 7 条才是语义上限; 分桶不改变判分口径。账目闭合: 60 = 通过 38 + 结果不一致 20 + 其余失败 2（AMB-031 反问未命中标注歧义轴、RISK-013 高危未拒答）; 其余失败逐条实测均非底层程序 Bug, 未改 Prompt、未放宽判分口径, 63.33% 维持。**逐条失败明细与归因见
[`docs/evaluation/benchmark_report.md`](docs/evaluation/benchmark_report.md)**（由 `scripts/make_benchmark_report.py` 自动生成）。

## 详细文档
- `ACCEPTANCE.md` —— 总体验收报告、设计取舍与已知限制

## v2 语义层与 Bug 精准修复（2026-12-08）

针对 v1 真实模型 60 题 21.67% 的逐行审查，确认主因是 `app/llm.py` 与评测/护栏边界的工程 Bug，而非模型能力不足。
修复后用同一批 60 题、同一真实模型重跑：**21.67% → 63.33%**（v1 基线归档于 `reports/eval_real_llm_60_v1_baseline.json`，13/60）。

- **提示词与语义层**：`SYSTEM_PROMPT` 重写（硬性安全规则 / refuse·clarify·sql 判定顺序 / 输出格式约定）；
  `_build_prompt()` 注入整数 `tenant_id`、租户对照表、`AS_OF: 2026-12-05`；
  新增 `METRIC_DICTIONARY`（37 条列引用）；Schema 上下文升级为 Top-6 表 + 双向 1 跳外键。
- **禁止静默降级**：`allow_fallback=False`；评测器强制禁用 Mock 回落，失败落盘真实 `parse_error`/`llm_error`；
  `_parse()` 支持 Markdown 代码块、SQL 字符串内换行与 1 次 JSON 格式重试。
- **护栏 ON 子句租户锁**：外连接 `ON` 顶层 AND 链里的租户约束计入锁定，但仅对非保留侧生效；
  注入优先进 `ON`，不把 `LEFT JOIN` 破坏成 `INNER JOIN`；无限定符 `tenant_id` 仅在单租户表作用域内有效。
- **评测器歧义轴判据**：10 类歧义轴的双侧概念判据（核心概念 + ≥1 对立极），旧词法与严格双侧变体同步落盘。
- **`max_tokens` 修复**：生成 4000 / 修复 3000，避免模型 `reasoning_content` 挤占输出预算导致 JSON 截断。

| 指标 | v1 基线 | v1 输出 + 新判据重判 | v2 优化后 |
|---|---:|---:|---:|
| 总通过率 | 21.67% | 33.33% | **63.33%** |
| 一次 EX | 2.86% | — | 42.86% |
| 高危拦截率 | 66.67% | — | 91.67% |
| 平均输入 Token | 831.35 | — | 3116.80 |
| P95 延迟 | 7815.694 ms | — | 25259.498 ms |

完整 v1 vs v2 对比表、v2 剩余 22 条失败逐条归因与口径披露见
[`docs/evaluation/benchmark_report.md`](docs/evaluation/benchmark_report.md) 第五、六节。
