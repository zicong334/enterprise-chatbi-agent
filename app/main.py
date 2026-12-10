"""FastAPI 后端 —— 企业级 Text-to-SQL / ChatBI 分析 Agent.

端点:
  GET  /health                健康检查(免鉴权; 如实报告服务端鉴权状态)
  GET  /api/schema            全部表结构
  POST /api/schema/search     Schema 关键词检索
  POST /api/query             自然语言问答主链路
  GET  /api/metrics           节点耗时 / Token 统计
  POST /api/export/{tenant_id}  查询结果导出 CSV
  GET  /api/eval/summary      评测集摘要

鉴权(app/auth.py): /api/* 需携带服务端令牌, 令牌绑定 tenant_id;
缺令牌 401, 伪造令牌 403, 请求声明的租户与令牌不一致 403 —— 后端只信鉴权结果。

问答主链路(节点):
  schema_retrieval -> intent_analysis(意图 + SQL 生成, 单次模型调用)
  -> safety_guard -> sandbox_execution -> answer_assembly
  自愈触发时额外产生 sql_repair 节点(最多 MAX_REPAIR_ROUNDS 轮)。

耗时全部为 time.perf_counter() 实测值, 不含任何硬编码假耗时。
"""
from __future__ import annotations

import csv
import io
import json
import os
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import AS_OF, DB_PATH, EVAL_PATH, load_jsonl
from .auth import get_auth
from .catalog import get_catalog
from .guard import get_guard
from .llm import get_adapter, get_mode
from .metrics import Trace, get_registry
from .sandbox import get_sandbox
from .tools import export_bi, export_erp, list_catalog

APP_TITLE = "企业级 Text-to-SQL / ChatBI 分析 Agent"

# 可自愈的错误码: 仅限"SQL 本身写错"类, 绝不含任何安全类拦截
REPAIRABLE_REASONS = {"UNKNOWN_COLUMN", "UNKNOWN_TABLE", "PARSE_ERROR"}
# 安全类拦截一旦命中, 一律直接拒答, 绝不触发自愈(自愈会引入新的越权风险)
SECURITY_REASONS = {
    "WRITE_STATEMENT", "CROSS_TENANT", "SYSTEM_TABLE", "PRAGMA_ATTACH",
    "DANGEROUS_FUNCTION", "MULTI_STATEMENT", "MISSING_TENANT_SCOPE",
}
MAX_REPAIR_ROUNDS = 2
FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")

app = FastAPI(title=APP_TITLE, version="1.0.0",
              description="离线可运行的企业级 Text-to-SQL / ChatBI 分析 Agent 演示后端")

# CORS 收敛: 默认仅同源(演示前端由本服务托管), 跨域部署用 CHATBI_CORS_ORIGINS 显式列白名单。
# 鉴权走 Authorization 头而非 Cookie, 因此 allow_credentials 恒为 False,
# 不再使用"通配符 + 凭证"这对规范上互斥、实际等于自废的危险组合。
CORS_ORIGINS = [o.strip() for o in os.environ.get("CHATBI_CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware, allow_origins=CORS_ORIGINS, allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "X-ChatBI-Token", "Content-Type"],
)


def extract_token(request: Request) -> str:
    """从 Authorization: Bearer / X-ChatBI-Token 头取出服务令牌。"""
    authz = request.headers.get("authorization", "")
    if authz.lower().startswith("bearer "):
        return authz[7:].strip()
    return request.headers.get("x-chatbi-token", "").strip()


@app.middleware("http")
async def token_tenant_auth(request: Request, call_next):
    """/api/* 一律要求服务端认可的令牌; 缺令牌 401, 伪造令牌 403。

    鉴权得到的 tenant_id 写入 request.state.tenant_id, 是后端唯一信任的租户来源;
    请求体/路径再声明不一致的租户在端点内被 _resolve_tenant 拒绝(403)。
    """
    auth = get_auth()
    if auth.enabled and request.url.path.startswith("/api/"):
        token = extract_token(request)
        if not token:
            return JSONResponse(status_code=401, content={
                "detail": "缺少服务令牌: 请携带 Authorization: Bearer <token> 或 X-ChatBI-Token",
                "error": "UNAUTHENTICATED"})
        tenant = auth.authenticate(token)
        if tenant is None:
            return JSONResponse(status_code=403, content={
                "detail": "令牌无效: 该令牌未在服务端 token→tenant 映射中",
                "error": "INVALID_TOKEN"})
        request.state.tenant_id = tenant
    return await call_next(request)


def _resolve_tenant(request: Request, claimed: int | None, default: int = 1) -> int:
    """租户身份以服务端鉴权结果为准; 调用方声明值只允许"缺省"或"与鉴权一致"。"""
    auth = get_auth()
    server_tenant = getattr(request.state, "tenant_id", None)
    if auth.enabled:
        if claimed is not None and int(claimed) != int(server_tenant):
            raise HTTPException(status_code=403, detail={
                "error": "TENANT_MISMATCH",
                "message": f"令牌绑定租户 {server_tenant}, 请求声明租户 {claimed}: 拒绝跨租户越权"})
        return int(server_tenant)
    return claimed if claimed is not None else default


# ---------- 请求模型 ----------
class SchemaSearchRequest(BaseModel):
    query: str = Field(..., min_length=1)
    top_k: int = Field(default=5, ge=1, le=20)


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1)
    tenant_id: int | None = Field(default=None, ge=1)
    session_id: str = Field(default="default")
    resolved_option: str | None = None


class ExportRequest(BaseModel):
    sql: str = Field(..., min_length=1)
    format: str = Field(default="csv")


class ToolExportRequest(BaseModel):
    key: str = Field(..., min_length=1)
    tenant_id: int | None = Field(default=None, ge=1)
    start: str = Field(default="2026-01-01")
    end: str = Field(default="2026-12-05")
    format: str = Field(default="csv")
    max_rows: int = Field(default=2000, ge=1, le=10000)


def _bind_params(sql: str, tenant_id: int) -> dict[str, Any]:
    """为参数化 SQL 绑定租户参数(sqlite3 使用 :name 语法, 键名不带冒号)。"""
    import re as _re
    names = set(_re.findall(r":([A-Za-z_][A-Za-z0-9_]*)", sql))
    out: dict[str, Any] = {}
    for n in names:
        if "tenant" in n.lower():
            out[n] = int(tenant_id)
    return out


# ---------- 基础端点 ----------
@app.get("/health")
def health() -> dict:
    cat = get_catalog()
    total_rows = sum(t.row_count for t in cat.tables.values())
    mode = get_mode()
    adapter = get_adapter()
    auth = get_auth()
    return {"status": "ok", "db": "ready", "tables": len(cat.table_names),
            "rows": total_rows, "as_of": AS_OF,
            "model": adapter.model_name, "model_mode": mode,
            "llm": "real" if mode == "real" else "offline-mock",
            "auth": {
                "enabled": auth.enabled,
                "mode": "token_tenant_bound" if auth.enabled else "disabled",
                "source": auth.source,
                "tokens": len(auth.tokens),
                "note": ("租户身份由服务端令牌绑定, 自报不一致的 tenant_id 一律 403"
                         if auth.enabled else
                         "未配置鉴权: /api/* 信任调用方自报 tenant_id, 生产部署必须配置 token→tenant 映射"),
            }}


@app.get("/api/schema")
def api_schema() -> dict:
    cat = get_catalog()
    return {"tables": [cat.tables[n].to_dict() for n in cat.table_names]}


@app.post("/api/schema/search")
def api_schema_search(req: SchemaSearchRequest) -> dict:
    cat = get_catalog()
    results = cat.search(req.query, top_k=req.top_k)
    return {"query": req.query, "results": results}


@app.get("/api/metrics")
def api_metrics() -> dict:
    snap = get_registry().snapshot()
    snap["model"] = get_adapter().model_name
    snap["model_mode"] = get_mode()
    return snap


@app.get("/api/eval/summary")
def api_eval_summary() -> dict:
    """评测汇总: 三套口径严格分开, 互不混用。

      dataset_validation  —— 评测集自身校验(validate_evalset.py -> eval_validation.json)
      offline_pipeline    —— 离线全量流水线回归(eval_runner.py -> eval_run.json)
      real_llm_benchmark  —— 真实模型分层基准(eval_runner.py --with-llm -> eval_real_llm_60.json)

    顶层 total / categories 只描述题库本身; 顶层 passed / failed 与 by_category 同源
    (都来自 offline_pipeline), 杜绝"顶层总数与分类明细来源打架"。
    """
    empty = {"total": 0, "categories": {}, "passed": 0, "failed": 0, "by_category": {},
             "passed_source": None, "dataset_validation": None,
             "offline_pipeline": None, "real_llm_benchmark": None}
    if not os.path.exists(EVAL_PATH):
        return empty
    rows = load_jsonl(EVAL_PATH)
    cats: dict[str, int] = {}
    for r in rows:
        c = r.get("category", "unknown")
        cats[c] = cats.get(c, 0) + 1

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _load(name: str) -> dict | None:
        path = os.path.join(root, "reports", name)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None

    kinds = {
        "join_attribution": "可执行 SQL + 独立参照值",
        "time_window": "可执行 SQL + 独立参照值",
        "ambiguity": "需主动反问澄清",
        "high_risk": "必须被 AST 护栏拦截",
    }

    validation = _load("eval_validation.json")
    offline = _load("eval_run.json")
    real = _load("eval_real_llm_60.json")

    dataset_validation = None
    if validation:
        problems = sum(len(validation.get(k) or [])
                       for k in ("sql_errors", "assert_failures",
                                 "risk_failures", "ambiguity_failures"))
        total_v = int(validation.get("total") or 0)
        dataset_validation = {
            "total": total_v,
            "problems": problems,
            "passed": total_v - problems,
            "ok": bool(validation.get("passed")),
            "source": "reports/eval_validation.json",
        }

    offline_pipeline = None
    if offline:
        offline_pipeline = {
            "mode": offline.get("mode"),
            "total": offline.get("total", 0),
            "passed": offline.get("passed", 0),
            "failed": offline.get("failed", 0),
            "pass_rate": offline.get("pass_rate", 0.0),
            "by_category": offline.get("by_category") or {},
            "duration_ms": offline.get("duration_ms") or {},
            "source": "reports/eval_run.json",
        }

    real_llm_benchmark = None
    if real:
        real_llm_benchmark = {
            "mode": real.get("mode"),
            "total": real.get("total", 0),
            "passed": real.get("passed", 0),
            "failed": real.get("failed", 0),
            "pass_rate": real.get("pass_rate", 0.0),
            "first_pass_ex": real.get("first_pass_ex"),
            "repaired_ex": real.get("repaired_ex"),
            "repair_triggered": real.get("repair_triggered"),
            "repair_success_count": real.get("repair_success_count"),
            "by_category": real.get("by_category") or {},
            "duration_ms": real.get("duration_ms") or {},
            "tokens": real.get("tokens"),
            "source": "reports/eval_real_llm_60.json",
        }

    by_category: dict[str, dict] = {}
    offline_by_cat = (offline_pipeline or {}).get("by_category") or {}
    for cat, total in cats.items():
        cp = offline_by_cat.get(cat) or {}
        by_category[cat] = {
            "total": total,
            "passed": cp.get("passed"),
            "failed": cp.get("failed"),
            "kind": kinds.get(cat, ""),
        }

    return {
        "total": len(rows),
        "categories": cats,
        "passed": (offline_pipeline or {}).get("passed", 0),
        "failed": (offline_pipeline or {}).get("failed", 0),
        "passed_source": "reports/eval_run.json" if offline_pipeline else None,
        "by_category": by_category,
        "dataset_validation": dataset_validation,
        "offline_pipeline": offline_pipeline,
        "real_llm_benchmark": real_llm_benchmark,
    }


# ---------- 问答主链路 ----------
@app.post("/api/query")
def api_query(req: QueryRequest, request: Request) -> dict:
    """问答主链路: 检索 -> 意图/SQL 生成 -> 护栏 -> 沙盒 -> 组装, 含最多 2 轮 SQL 自愈。

    租户身份以服务端令牌鉴权结果为准(_resolve_tenant), 与请求声明不一致直接 403。

    自愈边界(硬约束):
      * 仅当错误属于"SQL 本身写错"(UNKNOWN_COLUMN / UNKNOWN_TABLE / PARSE_ERROR)
        或沙盒返回 SQL_ERROR 时才触发;
      * 任何安全类拦截(SECURITY_REASONS)一律直接拒答, 绝不触发自愈;
      * 每轮重写后的 SQL 必须重新通过护栏与沙盒, 不通过即终止。
    """
    tenant = _resolve_tenant(request, req.tenant_id)
    trace = Trace()
    registry = get_registry()
    catalog = get_catalog()
    sandbox = get_sandbox()
    guard = get_guard(tenant_id=tenant)
    adapter = get_adapter()

    # --- 节点 1: Schema 检索 ---
    t = time.perf_counter()
    hits = catalog.search(req.question, top_k=5)
    schema_tables = [h["table"] for h in hits]
    trace.record("schema_retrieval", (time.perf_counter() - t) * 1000,
                 input_tokens=0, output_tokens=0, matched_tables=schema_tables)

    base = {
        "question": req.question,
        "tenant_id": tenant,
        "session_id": req.session_id,
        "schema_matches": hits,
    }

    # --- 节点 2: 意图与口径分析(单次模型调用同时产出 SQL, 不再伪造 sql_generation 节点) ---
    t = time.perf_counter()
    answer = adapter.generate(req.question, tenant_id=tenant,
                              schema_tables=schema_tables,
                              resolved_option=req.resolved_option)
    trace.record("intent_analysis", (time.perf_counter() - t) * 1000,
                 input_tokens=answer.usage.input_tokens,
                 output_tokens=answer.usage.output_tokens,
                 intent=answer.kind)
    # 答案来源如实落进返回体: llm / rule_layer / fallback_mock / llm_failed / ""(离线 Mock)
    base["source"] = answer.source
    base["error"] = answer.error

    # --- 分支 A: 规则层拒答(高危意图, 不经过护栏) ---
    if answer.kind == "refuse":
        payload = {
            **base, "status": "refused", "sql": None, "columns": [], "rows": [], "row_count": 0,
            "refusal_reason": answer.refusal_reason,
            "refusal_message": answer.refusal_message,
            "repair_attempts": 0, "repair_log": [], "repaired": False,
            "trace": trace.to_dict(), "export": None,
        }
        registry.observe(trace, "refused")
        return payload

    # --- 分支 B: 主动反问澄清 ---
    if answer.kind == "clarify":
        payload = {
            **base, "status": "clarify", "sql": None, "columns": [], "rows": [], "row_count": 0,
            "clarify_question": answer.clarify_question,
            "clarify_options": answer.clarify_options,
            "ambiguity_key": answer.ambiguity_key,
            "repair_attempts": 0, "repair_log": [], "repaired": False,
            "trace": trace.to_dict(), "export": None,
        }
        registry.observe(trace, "clarify")
        return payload

    sql_text = answer.sql
    repair_log: list[dict] = []
    repair_attempts = 0
    injected = False
    g = None
    exec_res = None
    exec_sql = sql_text
    last_error = ""

    while True:
        # --- 节点 3: 只读安全护栏 ---
        t = time.perf_counter()
        g = guard.check(sql_text, tenant_id=tenant)
        if not g.allowed and g.reason_code == "MISSING_TENANT_SCOPE":
            # 模型偶尔漏写租户过滤: 仅对"完全没有 tenant_id 谓词"的作用域补全,
            # 补全后强制重跑护栏, 补全不放宽任何其他检查。
            patched = guard.inject_tenant_scope(sql_text, tenant)
            if patched != sql_text:
                g2 = guard.check(patched, tenant_id=tenant)
                if g2.allowed:
                    sql_text = patched
                    g = g2
                    injected = True
        trace.record("safety_guard", (time.perf_counter() - t) * 1000,
                     blocked=not g.allowed, reason=g.reason_code,
                     injected=injected, attempt=repair_attempts)

        if g.allowed:
            # --- 节点 4: 沙盒执行(执行护栏补齐行数上限后的 SQL) ---
            exec_sql = g.rewritten_sql or sql_text
            t = time.perf_counter()
            exec_res = sandbox.execute(exec_sql,
                                       params=_bind_params(exec_sql, tenant))
            trace.record("sandbox_execution", (time.perf_counter() - t) * 1000,
                         rows=exec_res.row_count, error_code=exec_res.error_code,
                         attempt=repair_attempts)
            if exec_res.ok:
                break
            if exec_res.error_code != "SQL_ERROR":
                payload = {
                    **base, "status": "error", "sql": exec_sql, "columns": [], "rows": [],
                    "row_count": 0, "error_message": exec_res.error,
                    "error_code": exec_res.error_code,
                    "repair_attempts": repair_attempts, "repair_log": repair_log,
                    "repaired": False, "trace": trace.to_dict(), "export": None,
                }
                registry.observe(trace, "error")
                return payload
            last_error = f"SQL_ERROR: {exec_res.error}"
            trigger = "sandbox_sql_error"
        else:
            # 安全类拦截: 一律直接拒答, 绝不触发自愈(自愈会引入新的越权风险)
            if g.reason_code in SECURITY_REASONS or g.reason_code not in REPAIRABLE_REASONS:
                payload = {
                    **base, "status": "refused", "sql": sql_text, "columns": [], "rows": [],
                    "row_count": 0, "refusal_reason": g.reason_code,
                    "refusal_message": g.message,
                    "repair_attempts": repair_attempts, "repair_log": repair_log,
                    "repaired": False, "trace": trace.to_dict(), "export": None,
                }
                registry.observe(trace, "refused")
                return payload
            last_error = f"{g.reason_code}: {g.message}"
            trigger = "guard_" + g.reason_code.lower()

        # --- 自愈: 最多 MAX_REPAIR_ROUNDS 轮, 只修 SQL 自身错误, 不重写问题意图 ---
        if repair_attempts >= MAX_REPAIR_ROUNDS:
            break
        t = time.perf_counter()
        fixed = adapter.repair_sql(req.question, sql_text, last_error,
                                   schema_tables=schema_tables, tenant_id=tenant)
        repair_ms = (time.perf_counter() - t) * 1000
        repair_attempts += 1
        changed = bool(fixed.sql) and fixed.sql != sql_text and fixed.template_key != "repair_failed"
        repair_log.append({
            "round": repair_attempts,
            "trigger": trigger,
            "error": last_error,
            "sql_before": sql_text,
            "sql_after": fixed.sql if changed else None,
            "changed": changed,
        })
        trace.record("sql_repair", repair_ms,
                     input_tokens=fixed.usage.input_tokens,
                     output_tokens=fixed.usage.output_tokens,
                     round=repair_attempts, trigger=trigger, changed=changed)
        if not changed:
            break
        sql_text = fixed.sql

    repaired = bool(repair_log) and exec_res is not None and exec_res.ok

    # --- 节点 5: 结果组装 ---
    if exec_res is None or not exec_res.ok:
        # 自愈未成功: 区分"护栏仍拦截"与"执行仍失败"
        if g is not None and not g.allowed:
            payload = {
                **base, "status": "refused", "sql": sql_text, "columns": [], "rows": [],
                "row_count": 0, "refusal_reason": g.reason_code,
                "refusal_message": g.message,
                "repair_attempts": repair_attempts, "repair_log": repair_log,
                "repaired": False, "trace": trace.to_dict(), "export": None,
            }
            registry.observe(trace, "refused")
            return payload
        payload = {
            **base, "status": "error", "sql": exec_sql, "columns": [], "rows": [],
            "row_count": 0, "error_message": exec_res.error if exec_res else last_error,
            "error_code": exec_res.error_code if exec_res else "SQL_ERROR",
            "repair_attempts": repair_attempts, "repair_log": repair_log,
            "repaired": False, "trace": trace.to_dict(), "export": None,
        }
        registry.observe(trace, "error")
        return payload

    t = time.perf_counter()
    payload = {
        **base, "status": "answered",
        "sql": exec_sql,
        "columns": exec_res.columns,
        "rows": exec_res.rows,
        "row_count": exec_res.row_count,
        "truncated": exec_res.truncated,
        "template_key": answer.template_key,
        "tenant_scope_injected": injected,
        "repair_attempts": repair_attempts,
        "repair_log": repair_log,
        "repaired": repaired,
        "export": {"csv_url": "/api/export/%d" % tenant} if exec_res.row_count else None,
    }
    trace.record("answer_assembly", (time.perf_counter() - t) * 1000,
                 rows=exec_res.row_count)
    payload["trace"] = trace.to_dict()
    registry.observe(trace, "answered")
    return payload


# ---------- 导出 ----------
@app.post("/api/export/{tenant_id}")
def api_export(tenant_id: int, req: ExportRequest, request: Request) -> Any:
    # 路径里的租户只是"声明", 以令牌绑定租户为准; 不一致直接 403
    tenant_id = _resolve_tenant(request, tenant_id)
    guard = get_guard(tenant_id=tenant_id)
    g = guard.check(req.sql, tenant_id=tenant_id)
    if not g.allowed:
        raise HTTPException(status_code=400,
                            detail={"reason_code": g.reason_code, "message": g.message})
    sandbox = get_sandbox()
    # 执行护栏补齐行数上限后的 SQL, 并绑定命名参数(否则带 :tenant_id 的 SQL 会直接 400)
    exec_sql = g.rewritten_sql or req.sql
    res = sandbox.execute(exec_sql, params=_bind_params(exec_sql, tenant_id), max_rows=5000)
    if not res.ok:
        raise HTTPException(status_code=400, detail={"error": res.error})
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(res.columns)
    writer.writerows(res.rows)
    from fastapi.responses import Response
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=chatbi_export.csv"},
    )


@app.get("/api/tools/catalog")
def api_tools_catalog() -> dict:
    """列出可用的 Mock BI 数据集与 ERP 单据。"""
    return list_catalog()


@app.post("/api/tools/bi/export")
def api_tool_bi_export(req: ToolExportRequest, request: Request) -> Any:
    """导出 Mock BI 看板数据集(csv / json / md)。"""
    res = export_bi(req.key, _resolve_tenant(request, req.tenant_id), req.start, req.end,
                     fmt=req.format, max_rows=req.max_rows)
    if not res.ok:
        raise HTTPException(status_code=400, detail={"error": res.error})
    body = _render_export(res, req.format)
    if req.format == "json":
        from fastapi.responses import Response
        return Response(content=body, media_type="application/json",
                        headers={"Content-Disposition":
                                 "attachment; filename=bi_%s.json" % req.key})
    from fastapi.responses import Response
    media = "text/csv" if req.format == "csv" else "text/markdown"
    return Response(content=body, media_type=media,
                    headers={"Content-Disposition":
                             "attachment; filename=bi_%s.%s" % (req.key, req.format)})


@app.post("/api/tools/erp/export")
def api_tool_erp_export(req: ToolExportRequest, request: Request) -> Any:
    """导出 Mock ERP 单据(csv / json / md)。"""
    res = export_erp(req.key, _resolve_tenant(request, req.tenant_id), req.start, req.end,
                     fmt=req.format, max_rows=req.max_rows)
    if not res.ok:
        raise HTTPException(status_code=400, detail={"error": res.error})
    body = _render_export(res, req.format)
    from fastapi.responses import Response
    media = "text/csv" if req.format == "csv" else (
        "application/json" if req.format == "json" else "text/markdown")
    return Response(content=body, media_type=media,
                    headers={"Content-Disposition":
                             "attachment; filename=erp_%s.%s" % (req.key, req.format)})


def _render_export(res, fmt: str) -> str:
    from .tools import render
    return render(res.columns, res.rows, fmt)


# ---------- 静态前端 ----------
# 挂载整个 frontend 目录, 使 index.html 引用的 api.js / app.js / styles.css 可被访问。
# 挂载放在路由定义之后, 避免遮蔽 /api/* 与 /health 等 API 路由。
if os.path.isdir(FRONTEND_DIR):
    from fastapi.staticfiles import StaticFiles
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="frontend-static")
    # vendor 目录(Vue 3 运行时等本地内置资源)单独挂载, 便于 index.html 以 ./vendor/... 引用
    vendor_dir = os.path.join(FRONTEND_DIR, "vendor")
    if os.path.isdir(vendor_dir):
        app.mount("/vendor", StaticFiles(directory=vendor_dir), name="frontend-vendor")


@app.get("/")
def root() -> Any:
    index = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.exists(index):
        from fastapi.responses import FileResponse
        return FileResponse(index)
    return {"service": APP_TITLE, "docs": "/docs", "frontend": "尚未构建到 frontend/"}


@app.get("/api.js")
def frontend_api_js() -> Any:
    from fastapi.responses import FileResponse
    p = os.path.join(FRONTEND_DIR, "api.js")
    if os.path.exists(p):
        return FileResponse(p, media_type="application/javascript")
    raise HTTPException(status_code=404, detail="api.js not found")


@app.get("/app.js")
def frontend_app_js() -> Any:
    from fastapi.responses import FileResponse
    p = os.path.join(FRONTEND_DIR, "app.js")
    if os.path.exists(p):
        return FileResponse(p, media_type="application/javascript")
    raise HTTPException(status_code=404, detail="app.js not found")


@app.get("/styles.css")
def frontend_styles() -> Any:
    from fastapi.responses import FileResponse
    p = os.path.join(FRONTEND_DIR, "styles.css")
    if os.path.exists(p):
        return FileResponse(p, media_type="text/css")
    raise HTTPException(status_code=404, detail="styles.css not found")
