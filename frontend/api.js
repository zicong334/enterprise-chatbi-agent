/* Enterprise ChatBI · 前端 API 封装层
 * 零依赖实现：仅使用浏览器内置 fetch / AbortController。
 * 与后端 FastAPI (http://127.0.0.1:8000) 的接口契约一一对应。
 */
(function (global) {
  'use strict';

  var DEFAULT_TIMEOUT = 45000; /* 真实模型实测 P95 约 25.3s, 20s 会掐死慢题 */

  /* 服务令牌: 后端 /api/* 要求 token→tenant 绑定的演示令牌(app/auth.py)。
   * 优先级: 实例构造参数 > window.__CHATBI_TOKEN__ > ?token= 参数 > 演示内置 demo-token-<租户ID>。
   * 生产部署应把这里的兜底演示令牌替换为网关注入的真实凭据。
   */
  function resolveTokenOption(options) {
    if (options && options.token) { return String(options.token); }
    var injected = global.__CHATBI_TOKEN__;
    if (injected) { return String(injected); }
    try {
      var q = new URLSearchParams(global.location.search).get('token');
      if (q) { return q; }
    } catch (err) { /* ignore */ }
    return null;
  }
  function demoTokenFor(tenantId) {
    return 'demo-token-' + (tenantId || 1);
  }

  /* 基址解析优先级:
   *   1) window.__CHATBI_API_BASE__ 显式注入(可用 ?api= 参数覆盖)
   *   2) 同源(页面由 FastAPI 托管时自动用当前 origin, 任意端口都可用)
   *   3) 回退到 127.0.0.1:8000(前端被单独用静态服务器打开时的兜底)
   */
  function resolveBaseUrl(options) {
    options = options || {};
    if (options.baseUrl) {
      return String(options.baseUrl).replace(/\/+$/, '');
    }
    var injected = global.__CHATBI_API_BASE__;
    if (injected) {
      return String(injected).replace(/\/+$/, '');
    }
    try {
      var q = new URLSearchParams(global.location.search).get('api');
      if (q) { return q.replace(/\/+$/, ''); }
    } catch (err) { /* URLSearchParams 不可用时忽略 */ }
    if (global.location && global.location.protocol && global.location.protocol.indexOf('http') === 0) {
      return global.location.origin;
    }
    return 'http://127.0.0.1:8000';
  }

  /* ---------- 错误类型 ---------- */
  function ApiError(message, kind, detail) {
    this.name = 'ApiError';
    this.message = message;
    this.kind = kind;              // 'network' | 'timeout' | 'http'
    this.detail = detail || null;
  }
  ApiError.prototype = Object.create(Error.prototype);
  ApiError.prototype.constructor = ApiError;

  function ChatBIApi(options) {
    options = options || {};
    this.baseUrl = resolveBaseUrl(options);
    this.timeout = options.timeout || DEFAULT_TIMEOUT;
    this.tokenOverride = resolveTokenOption(options);
  }

  ChatBIApi.prototype.tokenFor = function (tenantId) {
    return this.tokenOverride || demoTokenFor(tenantId);
  };

  function buildHttpErrorMessage(status, text, parsed, labelPath) {
    var fallback = '接口返回 HTTP ' + status + '（' + labelPath + '）';
    var obj = (parsed && parsed.detail && typeof parsed.detail === 'object') ? parsed.detail : parsed;
    var code = obj && (obj.reason_code || obj.error) ? String(obj.reason_code || obj.error) : '';
    var msg = '';
    if (obj && obj.message) {
      msg = String(obj.message);
    } else if (parsed && typeof parsed.detail === 'string') {
      msg = parsed.detail;
    } else if (parsed && typeof parsed.message === 'string') {
      msg = parsed.message;
    }
    var out = (code ? '「' + code + '」' : '') + (msg || fallback);
    if (status === 403 && out.indexOf('租户') >= 0 && out.indexOf('切换') < 0) {
      out += '（请切换对应租户或检查访问令牌）';
    } else if (status === 403 && !msg) {
      out += '（请切换对应租户或检查访问令牌）';
    }
    return out;
  }

  /* ---------- 内部请求器 ---------- */
  ChatBIApi.prototype.request = function (path, opts) {
    opts = opts || {};
    var self = this;
    var url = this.baseUrl + path;
    var controller = (typeof AbortController === 'function') ? new AbortController() : null;
    var timer = null;
    var externalAborted = false;
    var timeout = opts.timeout || this.timeout;
    if (opts.signal && opts.signal.aborted) {
      return Promise.reject(new ApiError('请求已取消（' + (opts.label || path) + '）', 'aborted', null));
    }
    if (controller) {
      timer = setTimeout(function () { controller.abort(); }, timeout);
      if (opts.signal && typeof opts.signal.addEventListener === 'function') {
        opts.signal.addEventListener('abort', function () {
          externalAborted = true;
          controller.abort();
        }, { once: true });
      }
    }
    var init = {
      method: opts.method || 'GET',
      mode: 'cors',
      credentials: 'omit',
      headers: {}
    };
    /* 服务令牌: 优先显式传入, 其次全局覆盖, 再次按租户取演示内置 demo-token-<id> */
    var token = opts.token || this.tokenFor(opts.tenantId);
    if (token) { init.headers['Authorization'] = 'Bearer ' + token; }
    if (controller) { init.signal = controller.signal; }
    if (opts.accept) { init.headers['Accept'] = opts.accept; }
    if (opts.body !== undefined && opts.body !== null) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    return fetch(url, init).then(function (res) {
      if (timer) { clearTimeout(timer); }
      if (res.status === 204) { return null; }
      if (!res.ok) {
        return res.text().then(function (text) {
          var parsed = null;
          if (text) { try { parsed = JSON.parse(text); } catch (e) { parsed = null; } }
          throw new ApiError(
            buildHttpErrorMessage(res.status, text, parsed, opts.label || path),
            'http',
            { status: res.status, body: text, parsed: parsed }
          );
        }, function () {
          throw new ApiError(
            '接口返回 HTTP ' + res.status + '（' + (opts.label || path) + '）',
            'http',
            { status: res.status, body: '', parsed: null }
          );
        });
      }
      if (opts.raw) { return res.text(); }
      var ctype = res.headers.get('content-type') || '';
      if (ctype.indexOf('json') === -1) { return res.text(); }
      return res.json();
    }).catch(function (err) {
      if (timer) { clearTimeout(timer); }
      if (err instanceof ApiError) { throw err; }
      if (err && err.name === 'AbortError') {
        if (externalAborted) {
          throw new ApiError('请求已取消（' + (opts.label || path) + '）', 'aborted', null);
        }
        throw new ApiError('请求超时（' + timeout + 'ms）：' + (opts.label || path), 'timeout', null);
      }
      throw new ApiError(
        '无法连接后端服务 ' + self.baseUrl + '，请确认 FastAPI 已启动（' + (opts.label || path) + '）',
        'network',
        null
      );
    });
  };

  /* ---------- 1) 健康检查 ---------- */
  ChatBIApi.prototype.getHealth = function () {
    return this.request('/health', { label: '健康检查' });
  };

  /* ---------- 2) Schema 全量 ---------- */
  ChatBIApi.prototype.getSchema = function () {
    return this.request('/api/schema', { label: 'Schema 目录' });
  };

  /* ---------- 3) Schema 检索 ---------- */
  ChatBIApi.prototype.searchSchema = function (query, topK, signal) {
    return this.request('/api/schema/search', {
      method: 'POST',
      body: { query: query, top_k: topK || 5 },
      signal: signal,
      label: 'Schema 检索'
    });
  };

  /* ---------- 4) 自然语言查询 ---------- */
  ChatBIApi.prototype.ask = function (payload) {
    var body = {
      question: payload.question,
      tenant_id: payload.tenantId,
      session_id: payload.sessionId
    };
    /* 澄清后重问: 带上用户选定的口径, 后端据此跳过再次反问 */
    if (payload.resolvedOption) { body.resolved_option = payload.resolvedOption; }
    return this.request('/api/query', {
      method: 'POST',
      body: body,
      tenantId: payload.tenantId,
      label: '自然语言查询'
    });
  };

  /* ---------- 5) 运行指标 ---------- */
  ChatBIApi.prototype.getMetrics = function () {
    return this.request('/api/metrics', { label: '运行指标' });
  };

  /* ---------- 6) 评测汇总 ---------- */
  ChatBIApi.prototype.getEvalSummary = function () {
    return this.request('/api/eval/summary', { label: '评测汇总' });
  };

  /* ---------- 7) CSV 导出 ----------
   * 契约：POST /api/export/{tenant_id}  body {sql, format:'csv'} → text/csv
   * 若后端仅提供查询响应中的 export.csv_url（GET 形态），在 POST 不可用时回退。
   */
  ChatBIApi.prototype.exportCsv = function (tenantId, sql, csvUrl) {
    var self = this;
    var endpoint = '/api/export/' + encodeURIComponent(tenantId);
    return this.request(endpoint, {
      method: 'POST',
      body: { sql: sql, format: 'csv' },
      tenantId: tenantId,
      raw: true,
      accept: 'text/csv',
      label: '导出 CSV'
    }).catch(function (err) {
      var canFallback = err && err.kind === 'http' && csvUrl &&
        err.detail && (err.detail.status === 404 || err.detail.status === 405);
      if (!canFallback) { throw err; }
      var path = csvUrl.charAt(0) === '/' ? csvUrl : '/' + csvUrl;
      return self.request(path, { raw: true, accept: 'text/csv', label: '导出 CSV' });
    });
  };

  /* ---------- 浏览器下载 ---------- */
  function downloadText(text, filename) {
    var blob = new Blob(['\ufeff' + text], { type: 'text/csv;charset=utf-8' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = filename || 'chatbi_export.csv';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1500);
  }

  global.ChatBIApi = ChatBIApi;
  global.ChatBIApiError = ApiError;
  global.ChatBIApiDownload = downloadText;
})(typeof window !== 'undefined' ? window : this);
