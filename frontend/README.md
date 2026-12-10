# Enterprise ChatBI · 前端

Text-to-SQL / ChatBI 分析 Agent 的单页控制台前端。**Vue 3** + 零构建、解压即用、完全离线。

## 1. 运行方式

### 方式 A：双击打开（最省事）

直接双击 `index.html` 即可，浏览器会渲染完整界面并调用后端 API。
`file://` 协议下浏览器允许同源静态资源加载，本页面的
`vendor/vue.global.prod.js` / `api.js` / `app.js` 因此使用
**classic script**（非 ES Module）方式引入——Chromium 内核浏览器会以 CORS 策略拦截
`file://` 下的 ES Module 加载，导致脚本不执行。

### 方式 B：静态服务器（推荐用于完整联调）

```bash
cd frontend
python -m http.server 8099
# 浏览器打开 http://127.0.0.1:8099/
```

或用任意静态服务器（Nginx / `npx serve` / VS Code Live Server）托管 `frontend/` 目录。

### 后端地址解析规则（`api.js` 的 `resolveBaseUrl`）
按优先级依次解析，**无需改代码即可换端口**：

| 优先级 | 来源 | 说明 |
|---|---|---|
| 1 | `window.__CHATBI_API_BASE__` | 代码显式注入 |
| 2 | URL 查询参数 `?api=http://host:port` | 临时切换后端地址，便于联调 |
| 3 | **当前页面 origin（同源）** | 后端托管前端时自动生效，任意端口都可用 |
| 4 | `http://127.0.0.1:8000` | 兜底（前端被单独用静态服务器打开时） |

### 服务令牌解析规则（`api.js` 的 `tokenFor`）

后端 `/api/*` 要求服务端令牌（token→tenant 绑定，见 `app/auth.py`）。令牌按优先级解析：

| 优先级 | 来源 | 说明 |
|---|---|---|
| 1 | `new ChatBIApi({token})` | 构造时显式注入 |
| 2 | `window.__CHATBI_TOKEN__` | 全局注入 |
| 3 | URL 查询参数 `?token=...` | 临时切换，便于联调 |
| 4 | `demo-token-<当前租户ID>` | 演示内置令牌，与 `config/auth_tokens.json` 对应 |

问答与导出请求自动携带所选租户对应的令牌；生产部署应注入网关签发的真实凭据替换第 4 级兜底。
请求超时默认 45 秒（真实模型 P95 约 25 秒，留足余量）。

推荐用法：直接由 FastAPI 托管前端（`uvicorn app.main:app` 后访问 `http://127.0.0.1:8000/`），
此时前端与 API 同源，自动走规则 3。后端已单独挂载 `/vendor` 静态目录，
因此 `./vendor/vue.global.prod.js` 在同源托管下同样可访问。

## 2. 启动后端

前端依赖项目根目录下的 FastAPI 服务（默认 `http://127.0.0.1:8000`）。
后端会同时托管 `frontend/` 目录：`/` 返回 `index.html`，并提供 `/api.js`、`/app.js`、`/styles.css` 三个静态资源路由
（否则页面只能渲染出 HTML 骨架、脚本 404 不执行），`/vendor/` 目录另有独立挂载。

```bash
cd <项目根目录>
pip install -r requirements.txt      # fastapi / uvicorn / pydantic / sqlglot
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

启动后先自检：

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok","db":"ready","tables":15,"rows":152273,"model":"deepseek-flash","model_mode":"real"}
```

后端未启动时，页面**不会白屏**：顶部出现红色「后端未连接」横幅，状态点转红，
Schema 面板与评测看板分别显示明确的中文失败提示，并提供「重新连接」按钮。

## 3. 前端框架：Vue 3（真实运行时，非自写渲染层）

本前端**真正使用 Vue 3 运行时**，不再使用自写的 `h()` 渲染层。

| 项 | 值 |
|---|---|
| 框架 | Vue 3（Options/Composition 混合，实际采用 **Composition API `setup()`**） |
| 版本 | **3.5.47**（版本标识见 `vendor/vue.global.prod.js` 文件头 `vue v3.5.47`） |
| 运行时文件 | `frontend/vendor/vue.global.prod.js`（**完整版**，含运行时 + 模板编译器，174 KB） |
| 引入方式 | classic `<script src="./vendor/vue.global.prod.js">`（非 ES Module，保证 `file://` 可用） |
| 构建工具 | **无**。不引入 npm 依赖、无 TypeScript 编译、无打包步骤 |

### 为什么必须用完整版（`vue.global.prod.js`）而不是 `vue.runtime.global.prod.js`

模板直接写在 `index.html` 的 `<div id="app">` 内部，由 Vue 的**运行时编译器**就地编译，
因此需要带编译器的完整版构建。`vue.runtime.global.prod.js`（仅运行时）不支持 in-DOM 模板。

### 3.1 vendor 来源与离线策略

- **来源**：`npm pack vue@3` 从 npm 官方 registry 拉取 `vue-3.5.47.tgz`，
  解包后取 `package/dist/vue.global.prod.js` 复制到 `frontend/vendor/`。
  该文件随仓库分发，**运行时不访问任何 CDN、不发起任何外部请求**。
- **完全离线**：页面所有依赖（Vue 运行时、样式、API 封装、应用逻辑）均为本地文件。
  不引用任何 CDN、字体 CDN 或分析脚本。
- **不污染项目**：未在项目内创建 `package.json` / `node_modules`，也未做全局安装；
  `npm pack` 仅用于获取 tarball，运行前端不需要 npm 环境。
- 后端仍以离线 Mock LLM（规则式适配器）驱动，全链路零外部 API Key。

### 3.2 降级与恢复（`vendor/vue.global.prod.js` 缺失时）

前端**不依赖 CDN 兜底**（离线环境下 CDN 必然失败），而是采用「明确报错」降级：

- `app.js` 启动时检测 `window.Vue`。若运行时缺失，则不进入 Vue 挂载流程，
  改为在 `#app` 内渲染一条红色「前端运行时缺失」提示（复用 `.offline-banner` 样式），
  并指明恢复方式——**页面不会白屏，也不会残留未编译的模板标记**。
- `index.html` 的 `<div id="app" v-cloak>` 配合 `styles.css` 中的
  `[v-cloak] { display: none; }`：Vue 挂载完成后运行时会自动移除容器上的 `v-cloak`
  属性，因此在挂载前原始标记始终隐藏，**不会出现未编译的 `{{ }}` 闪现**。

恢复方式（任选其一）：

```bash
# 方式 1：从 npm 重新取包（需网络）
npm pack vue@3
tar -xzf vue-3.5.47.tgz
cp package/dist/vue.global.prod.js frontend/vendor/vue.global.prod.js

# 方式 2：从本机已有的 npm 缓存 / node_modules 中复制同名文件
#   查找：vue.global.prod.js 或 vue.runtime.global.prod.js（后者不适用，需完整版）
```

## 4. 目录结构

```
frontend/
├── index.html    页面骨架 + Vue 3 in-DOM 模板（v-if / v-for / v-model / @click 等）
├── api.js        后端 API 封装层（7 个接口 + 错误分类 + CSV 下载），挂载 window.ChatBIApi
├── app.js        Vue 3 应用：createApp + setup() + reactive/ref/computed + 四种 status 渲染
├── styles.css    深色数据面板主题（深蓝灰底 + 青绿强调色 + 状态色），含 [v-cloak] 规则
├── vendor/
│   ├── vue.global.prod.js  Vue 3.5.47 完整版运行时（本地内置，离线可用）
│   └── README.md           vendor 目录说明
└── README.md     本文件
```

## 5. API 契约摘要

后端默认地址：`http://127.0.0.1:8000`。前端 `api.js` 中的方法与后端接口一一对应。

| # | 方法 | 路径 | 请求 | 前端调用 |
| --- | --- | --- | --- | --- |
| 1 | GET | `/health` | — | `api.getHealth()` |
| 2 | GET | `/api/schema` | — | `api.getSchema()` |
| 3 | POST | `/api/schema/search` | `{"query","top_k"}` | `api.searchSchema(query, topK)` |
| 4 | POST | `/api/query` | `{"question","tenant_id","session_id"}` | `api.ask({question, tenantId, sessionId})` |
| 5 | GET | `/api/metrics` | — | `api.getMetrics()` |
| 6 | POST | `/api/export/{tenant_id}` | `{"sql","format":"csv"}` | `api.exportCsv(tenantId, sql, csvUrl)` |
| 7 | GET | `/api/eval/summary` | — | `api.getEvalSummary()` |

### 4) `/api/query` 的四种 status 与前端渲染

| status | 前端表现 |
| --- | --- |
| `answered` | 等宽 SQL 块（可复制）+ 结果表（数字右对齐、千分位、浮点保留 2 位）+ 行数/耗时/Token + 轨迹横向条形图 + 「导出 CSV」按钮 |
| `clarify` | 琥珀色「需要澄清口径」提示 + 澄清问题 + `clarify_options` 渲染为可点击按钮；点击后把该选项作为口径补充信息重新提问 |
| `refused` | 红色警告区，展示 `refusal_reason`（原因码）与 `refusal_message` |
| `error` | 红色错误区，展示 `error_message` |

轨迹条形图为纯 CSS：每个节点的条宽按 `duration_ms / max(duration_ms)` 归一化，
右侧同时显示输入/输出 Token。节点名同时显示中文名与原始节点标识
（`schema_retrieval` → Schema 检索、`safety_guard` → 只读安全护栏 等）。

**澄清重问的请求格式**：点击 `clarify_options` 中的某个选项后，前端以**原问题**再次请求
`/api/query`，并额外携带 `resolved_option: "<用户选中的口径>"`。后端据此跳过二次反问；
同时该口径会在会话记录里以琥珀色标签回显，便于回溯当时的口径选择。

### 与实际后端（`app/main.py`）对接的两处差异

后端实现早于本前端定稿，实际契约与最初的设计稿存在两处出入，前端已按**实际后端**适配：

1. `/api/eval/summary` 的 `by_category` 实际结构为 `{"<类别>": {"total": N, "kind": "..."}}`，
   **不含**逐类 `passed` / `failed`。前端对此做兼容：存在 `passed` 时绘制绿/红分段条，
   不存在时以「—」表示无逐条明细，并展示后端给出的 `kind` 说明文案。
2. `/api/query` 的请求体支持可选字段 `resolved_option`（澄清重问用），前端按上述方式携带。

> 注：真实 LLM 模式下，偶尔会生成含未绑定 `{tenant_id}` 占位符的 SQL，后端护栏会据此返回
> `refused` + `MISSING_TENANT_SCOPE`。这是**后端行为**，前端会如实渲染为红色拒答区并展示原因码。

### 6) 导出

先按契约以 `POST /api/export/{tenant_id}` 提交 `{sql, format:"csv"}`；
若后端仅暴露查询响应中的 `export.csv_url`（GET 形态），则在 POST 返回 404/405 时
自动回退到该 URL。返回的 CSV 以 Blob 形式下载为 `chatbi_export.csv`（含 UTF-8 BOM，Excel 直接打开不乱码）。

## 6. 界面要点

- **顶部状态栏**：后端健康点（绿/红）、数据表数、行数、累计请求数、P95 延迟；每 5 秒轮询
  `/health` 与 `/api/metrics`。
- **问答区**：租户下拉（1 极光跨境 / 2 汉唐优选 / 3 富士白袜 / 4 英伦优选 / 5 星河智造）、
  问题输入框（回车即提交）、示例问题快捷 chips、会话记录按时间顺序堆叠。
- **Schema 面板**：中文业务词检索（防抖 280ms），结果展示表名、领域标签、得分、命中字段、
  描述与行数；点击表名展开字段表（字段名 / 类型 / 是否主键 / 说明）；「全部表」可浏览 15 张表。
- **评测看板**：读取 `/api/eval/summary`，**双口径并列**展示——离线链路通过率（240/240，附口径标注
  "非自然语言→SQL 准确率"）与真实模型分层基准（38/60 = 63.33%，附口径标注），互不混用；
  CSS 柱状图展示四类用例数量（柱高按相对最大值归一化），并用绿/红分段条展示通过 / 未通过。
- **提示**：全部使用页面内 toast 与横幅，不使用 `alert()`。

## 7. 响应式

- `≥1280px`：双栏（问答区 + 右侧 Schema/评测侧栏，固定 400px）。
- `1024–1279px`：双栏收窄至 340px。
- `<1024px`：单栏堆叠，侧栏下移。
- `<640px`：提问区与轨迹图进一步压缩，隐藏次要信息列。

## 8. 技术说明（页脚同款）

安全护栏为 **sqlglot AST 白名单 + 正则双层校验**（只读 / 限租户 / 禁系统表）；
模型侧为 **离线 Mock LLM**（规则式适配器），全链路零外部 API Key；
前端为 **Vue 3.5.47 本地内置运行时**，零构建、零 CDN。
