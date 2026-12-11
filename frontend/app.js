/* Enterprise ChatBI · 主逻辑
 * Vue 3 应用（Composition API / setup() 组合式写法）。
 * 运行时来自本地 vendor/vue.global.prod.js，完全离线、零构建、解压即用。
 * 模板写在 index.html 的 #app 内部，由 Vue 运行时编译器就地编译。
 */
(function () {
  'use strict';

  /* 降级保护：vendor/vue.global.prod.js 缺失时给出明确提示，而不是白屏 */
  if (!window.Vue) {
    var host = document.getElementById('app');
    if (host) {
      host.removeAttribute('v-cloak');
      host.innerHTML = '<div class="app-shell"><div class="offline-banner show">' +
        '<span class="offline-icon" aria-hidden="true">!</span>' +
        '<div class="offline-text"><strong>前端运行时缺失</strong>' +
        '<span>未找到 vendor/vue.global.prod.js（Vue 3 运行时）。' +
        '请按 frontend/README.md 的「降级与恢复」小节恢复该文件后刷新页面。</span></div>' +
        '</div></div>';
    }
    return;
  }

  var API = new window.ChatBIApi();
  var POLL_INTERVAL = 5000;

  var TENANTS = [
    { id: 1, name: '极光跨境' },
    { id: 2, name: '汉唐优选' },
    { id: 3, name: '富士白袜' },
    { id: 4, name: '英伦优选' },
    { id: 5, name: '星河智造' }
  ];

  var NODE_LABELS = {
    schema_retrieval: 'Schema 检索',
    intent_analysis: '意图与口径分析',
    sql_generation: 'SQL 生成',
    safety_guard: '只读安全护栏',
    sandbox_execution: '沙盒执行',
    answer_assembly: '结果组装',
    sql_repair: 'SQL 自愈纠错',
    intent_analysis_clarify: '口径澄清'
  };

  var SUGGESTIONS = [
    '统计极光跨境2026年第一季度各渠道的GMV',
    '各渠道的退款率是多少',
    '统计7日留存率',
    '各仓库库存周转情况',
    '按供应商统计逾期采购单',
    '2026年3月GMV同比'
  ];

  /* ================= 工具函数 ================= */
  function fmtInt(n) {
    if (typeof n !== 'number' || !isFinite(n)) { return '--'; }
    return n.toLocaleString('zh-CN');
  }
  function fmtMs(n) {
    if (typeof n !== 'number' || !isFinite(n)) { return '--'; }
    return n >= 100 ? n.toFixed(0) : n.toFixed(1);
  }
  /* 数字单元格：千分位 + 浮点保留 2 位 */
  function fmtCell(v) {
    if (v === null || v === undefined) { return '—'; }
    if (typeof v === 'number') {
      if (Number.isInteger(v)) { return v.toLocaleString('zh-CN'); }
      return v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    return String(v);
  }
  function isNumeric(v) { return typeof v === 'number' && isFinite(v); }

  var app = Vue.createApp({
    setup: function () {
      var apiBase = API.baseUrl;
      var sessionId = 'web-' + Math.random().toString(36).slice(2, 10);

      /* ---------- 响应式状态 ---------- */
      var healthState = Vue.ref('checking');   // checking | ok | down
      var health = Vue.ref(null);
      var metrics = Vue.ref(null);
      var offlineDetail = Vue.ref('无法访问 ' + apiBase + '，请先启动 FastAPI 服务后重试。');

      var tenantId = Vue.ref(1);
      var questionInput = Vue.ref('');
      var pending = Vue.ref(false);
      var turns = Vue.reactive([]);

      var schema = Vue.ref({ tables: [], byName: {}, loaded: false, error: null });
      var expanded = Vue.reactive({});
      var search = Vue.reactive({ query: '', results: [], loading: false, error: null, searched: false });
      var searchInput = Vue.ref('');
      var showAllTables = Vue.ref(false);

      var evalSummary = Vue.ref(null);
      var evalError = Vue.ref(null);
      var evalCaption = Vue.ref('240 条用例');

      var toasts = Vue.reactive([]);
      var toastSeq = 0;

      var questionInputEl = Vue.ref(null);
      var transcriptEl = Vue.ref(null);

      /* ---------- 派生状态 ---------- */
      var connected = Vue.computed(function () { return healthState.value === 'ok'; });

      var statTables = Vue.computed(function () {
        var h = health.value || {};
        return typeof h.tables === 'number' ? fmtInt(h.tables) : '--';
      });
      var statRows = Vue.computed(function () {
        var h = health.value || {};
        return typeof h.rows === 'number' ? fmtInt(h.rows) : '--';
      });
      var statRequests = Vue.computed(function () {
        var m = metrics.value || {};
        return typeof m.requests === 'number' ? fmtInt(m.requests) : '--';
      });
      var statP95 = Vue.computed(function () {
        var m = metrics.value || {};
        return typeof m.p95_duration_ms === 'number' ? fmtMs(m.p95_duration_ms) + ' ms' : '--';
      });
      var healthLabel = Vue.computed(function () {
        if (healthState.value === 'ok') { return '已连接'; }
        if (healthState.value === 'down') { return '未连接'; }
        return '检测中';
      });
      var healthDotClass = Vue.computed(function () {
        if (healthState.value === 'ok') { return 'dot-ok'; }
        if (healthState.value === 'down') { return 'dot-down'; }
        return '';
      });

      var evalCategories = Vue.computed(function () {
        var s = evalSummary.value;
        return (s && s.categories) || {};
      });
      var evalByCategory = Vue.computed(function () {
        var s = evalSummary.value;
        return (s && s.by_category) || {};
      });
      var evalKeys = Vue.computed(function () { return Object.keys(evalCategories.value); });
      var evalMax = Vue.computed(function () {
        var cats = evalCategories.value, max = 0;
        Object.keys(cats).forEach(function (k) { if (cats[k] > max) { max = cats[k]; } });
        return max;
      });
      var evalTotal = Vue.computed(function () {
        var s = evalSummary.value;
        return s && typeof s.total === 'number' ? s.total : 0;
      });
      var evalPassed = Vue.computed(function () {
        var s = evalSummary.value;
        return s && typeof s.passed === 'number' ? s.passed : 0;
      });
      var evalRate = Vue.computed(function () {
        return evalTotal.value > 0 ? (evalPassed.value / evalTotal.value) * 100 : 0;
      });
      /* 真实模型分层基准与离线链路口径并列展示(/api/eval/summary 的 real_llm_benchmark) */
      var realLlm = Vue.computed(function () {
        var s = evalSummary.value;
        return (s && s.real_llm_benchmark) || null;
      });

      /* ---------- 提示 ---------- */
      function toast(msg, kind) {
        var id = ++toastSeq;
        toasts.push({ id: id, msg: msg, kind: kind || 'info', out: false });
        setTimeout(function () {
          var item = toasts.find(function (t) { return t.id === id; });
          if (item) { item.out = true; }
          setTimeout(function () {
            var idx = toasts.findIndex(function (t) { return t.id === id; });
            if (idx >= 0) { toasts.splice(idx, 1); }
          }, 260);
        }, 4200);
      }

      /* ---------- 数据加载 ---------- */
      var recovering = false;
      function loadHealth() {
        var prev = healthState.value;
        return API.getHealth().then(function (d) {
          healthState.value = 'ok';
          health.value = d || {};
          offlineDetail.value = '';
          if (prev === 'down' && !recovering) {
            recovering = true;
            Promise.all([loadSchema(), loadEval()]).then(function () {
              recovering = false;
            }, function () {
              recovering = false;
            });
          }
        }).catch(function (err) {
          healthState.value = 'down';
          health.value = null;
          offlineDetail.value = err.message;
        });
      }

      function loadMetrics() {
        return API.getMetrics().then(function (d) {
          metrics.value = d || {};
        }).catch(function () { /* 状态栏保留旧值，离线横幅已提示 */ });
      }

      function loadSchema() {
        return API.getSchema().then(function (d) {
          var tables = (d && d.tables) || [];
          var byName = {};
          tables.forEach(function (t) { byName[t.name] = t; });
          schema.value = { tables: tables, byName: byName, loaded: true, error: null };
        }).catch(function (err) {
          schema.value = { tables: [], byName: {}, loaded: false, error: err.message };
        });
      }

      function loadEval() {
        return API.getEvalSummary().then(function (d) {
          evalSummary.value = d || {};
          evalError.value = null;
          if (d && typeof d.total === 'number') {
            evalCaption.value = fmtInt(d.total) + ' 条用例';
          }
        }).catch(function (err) {
          evalError.value = err.message;
        });
      }

      var searchSeq = 0;
      var searchCtrl = null;
      function doSearch(query) {
        var q = (query || '').trim();
        var mySeq = ++searchSeq;
        if (searchCtrl) { searchCtrl.abort(); searchCtrl = null; }
        search.query = q;
        if (!q) {
          search.searched = false;
          search.loading = false;
          search.results = [];
          search.error = null;
          return;
        }
        search.searched = true;
        search.loading = true;
        search.error = null;
        searchCtrl = (typeof AbortController === 'function') ? new AbortController() : null;
        API.searchSchema(q, 5, searchCtrl ? searchCtrl.signal : undefined).then(function (d) {
          if (mySeq !== searchSeq) { return; }
          search.results = (d && d.results) || [];
          search.loading = false;
        }).catch(function (err) {
          if (mySeq !== searchSeq) { return; }
          search.loading = false;
          search.error = err.message;
        });
      }

      /* ---------- 交互动作 ---------- */
      function submitQuestion(question, tid, resolvedOption) {
        var q = (question === undefined || question === null ? questionInput.value : question) || '';
        q = q.trim();
        if (!q) { toast('请输入要分析的问题', 'warn'); return; }
        if (pending.value) { toast('上一条请求仍在执行中，请稍候', 'warn'); return; }

        var tenant = tid || tenantId.value;
        turns.push({
          kind: 'pending', question: q, tenantId: tenant,
          payload: null, message: '', resolvedOption: resolvedOption || ''
        });
        var idx = turns.length - 1;
        pending.value = true;
        if (question === undefined || question === null) {
          questionInput.value = '';
        }

        API.ask({
          question: q,
          tenantId: tenant,
          sessionId: sessionId,
          resolvedOption: resolvedOption || ''
        }).then(function (payload) {
          var turn = turns[idx];
          turn.kind = 'done';
          turn.payload = payload || {};
          if (!payload || !payload.status) {
            turn.kind = 'error';
            turn.message = '后端返回了非预期的响应结构。';
          }
        }).catch(function (err) {
          var turn = turns[idx];
          turn.kind = 'error';
          turn.message = err.message;
          toast(err.message, 'danger');
        }).then(function () {
          pending.value = false;
          loadMetrics();
        });
      }

      function canExport(payload) {
        if (!payload || !payload.sql) { return false; }
        if (typeof payload.row_count === 'number') { return payload.row_count > 0; }
        return Array.isArray(payload.rows) && payload.rows.length > 0;
      }

      function exportCsv(payload, tid) {
        var sql = payload && payload.sql ? payload.sql : '';
        if (!sql) { toast('没有可导出的 SQL', 'warn'); return; }
        if (!canExport(payload)) { toast('查询返回 0 行，没有可导出的数据', 'warn'); return; }
        var url = payload.export && payload.export.csv_url;
        API.exportCsv(tid || tenantId.value, sql, url).then(function (csv) {
          if (typeof csv !== 'string' || !csv.length) {
            toast('导出内容为空', 'warn');
            return;
          }
          window.ChatBIApiDownload(csv, 'chatbi_export.csv');
          toast('CSV 已开始下载', 'ok');
        }).catch(function (err) {
          toast('导出失败：' + err.message, 'danger');
        });
      }

      function copySql(sql) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(sql || '').then(
            function () { toast('SQL 已复制到剪贴板', 'ok'); },
            function () { toast('复制失败，请手动选择复制', 'warn'); }
          );
        } else { toast('当前浏览器不支持剪贴板 API', 'warn'); }
      }

      /* SQL 高亮：先整体转义再做单遍分词，模型输出不会被当作 HTML 执行 */
      var SQL_TOKEN_RE = /('[^']*')|(--[^\n]*)|\b(SELECT|FROM|WHERE|GROUP\s+BY|ORDER\s+BY|LIMIT|JOIN|LEFT|RIGHT|INNER|OUTER|FULL|CROSS|ON|AS|AND|OR|NOT|IN|IS|NULL|CASE|WHEN|THEN|ELSE|END|DISTINCT|HAVING|UNION|ALL|WITH|BETWEEN|LIKE|ILIKE|EXISTS|ASC|DESC|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|COUNT|SUM|AVG|MIN|MAX|ROUND|COALESCE|CAST|DATE|INTERVAL)\b|(\b\d+(?:\.\d+)?\b)/gi;
      function escapeHtml(s) {
        return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      }
      function sqlHtml(sql) {
        if (!sql) { return ''; }
        return escapeHtml(sql).replace(SQL_TOKEN_RE, function (m, str, com, kw, num) {
          if (str) { return '<span class="tok-str">' + str + '</span>'; }
          if (com) { return '<span class="tok-com">' + com + '</span>'; }
          if (kw) { return '<span class="tok-kw">' + kw + '</span>'; }
          return '<span class="tok-num">' + num + '</span>';
        });
      }

      function statusLabel(status) {
        if (status === 'answered') { return '已回答'; }
        if (status === 'clarify') { return '待澄清'; }
        if (status === 'refused') { return '已拒绝'; }
        return '错误';
      }

      function reconnect() {
        toast('正在重新连接后端…', 'info');
        loadHealth().then(function () { loadMetrics(); loadSchema(); loadEval(); });
      }

      function useSuggestion(s) {
        questionInput.value = s;
        if (questionInputEl.value) { questionInputEl.value.focus(); }
      }

      function toggleTables() { showAllTables.value = !showAllTables.value; }

      function toggleTableDetail(name) {
        expanded[name] = !expanded[name];
      }

      var searchTimer = null;
      function onSearchInput(e) {
        var v = e && e.target ? e.target.value : searchInput.value;
        if (searchTimer) { clearTimeout(searchTimer); }
        searchTimer = setTimeout(function () { doSearch(v); }, 280);
      }

      /* ---------- 模板辅助 ---------- */
      function tenantName(id) {
        for (var i = 0; i < TENANTS.length; i++) { if (TENANTS[i].id === id) { return TENANTS[i].name; } }
        return '租户 ' + id;
      }

      function nodeLabel(name) { return NODE_LABELS[name] || name; }

      function scoreText(score) {
        return typeof score === 'number' ? score.toFixed(1) : score;
      }

      function hasRowCount(r) {
        return r && typeof r.row_count === 'number';
      }

      function statusKey(t) {
        if (!t || t.kind === 'pending') { return 'pending'; }
        if (t.kind === 'error') { return 'error'; }
        var st = t.payload && t.payload.status;
        return (st === 'answered' || st === 'clarify' || st === 'refused') ? st : 'error';
      }

      function turnClass(t) {
        return 'turn-' + statusKey(t);
      }

      function rowCountText(p) {
        var rows = (p && p.rows) || [];
        return fmtInt(typeof p.row_count === 'number' ? p.row_count : rows.length);
      }

      function traceMax(trace) {
        var nodes = (trace && trace.nodes) || [], max = 0;
        nodes.forEach(function (n) { if (n.duration_ms > max) { max = n.duration_ms; } });
        return max;
      }

      function traceBarWidth(n, trace) {
        var max = traceMax(trace);
        var pct = max > 0 ? Math.max((n.duration_ms / max) * 100, 1.5) : 0;
        return pct.toFixed(2);
      }

      function evalDetail(k) { return evalByCategory.value[k] || {}; }

      function evalBarHeight(k) {
        var cats = evalCategories.value;
        var cnt = cats[k] || 0;
        var max = evalMax.value;
        var hPct = max > 0 ? (cnt / max) * 100 : 0;
        return Math.max(hPct, 3).toFixed(2);
      }

      function evalOkWidth(k) {
        var detail = evalDetail(k);
        var cnt = evalCategories.value[k] || 0;
        var p = typeof detail.passed === 'number' ? detail.passed : null;
        var okPct = (p !== null && cnt > 0) ? (p / cnt) * 100 : null;
        return (okPct === null ? 0 : okPct).toFixed(2);
      }

      function evalBadWidth(k) {
        var detail = evalDetail(k);
        var cnt = evalCategories.value[k] || 0;
        var p = typeof detail.passed === 'number' ? detail.passed : null;
        var okPct = (p !== null && cnt > 0) ? (p / cnt) * 100 : null;
        return (okPct === null ? 100 : (100 - okPct)).toFixed(2);
      }

      function evalSplitText(k) {
        var detail = evalDetail(k);
        var p = typeof detail.passed === 'number' ? detail.passed : null;
        var f = typeof detail.failed === 'number' ? detail.failed : null;
        return p === null ? '—' : ('通过 ' + fmtInt(p) + (f === null ? '' : ' / 未通过 ' + fmtInt(f)));
      }

      /* ---------- 会话区自动滚动 ---------- */
      function alignLastTurnTop() {
        var host = transcriptEl.value;
        if (!host || !host.lastElementChild) { return; }
        var last = host.lastElementChild;
        host.scrollTop += last.getBoundingClientRect().top - host.getBoundingClientRect().top;
      }

      Vue.watch(function () { return turns.length; }, function () {
        Vue.nextTick(alignLastTurnTop);
      }, { flush: 'post' });

      Vue.watch(function () {
        return turns.length ? turns[turns.length - 1].kind : '';
      }, function (nextKind, prevKind) {
        if (prevKind === 'pending' && (nextKind === 'done' || nextKind === 'error')) {
          Vue.nextTick(alignLastTurnTop);
        }
      }, { flush: 'post' });

      /* ---------- 生命周期 ---------- */
      Vue.onMounted(function () {
        loadHealth();
        loadMetrics();
        loadSchema();
        loadEval();
        setInterval(function () {
          loadHealth();
          loadMetrics();
        }, POLL_INTERVAL);
      });

      /* 模型标识: 由 /health 的 model_mode 驱动, 真实模型与离线 Mock 一致显示 */
      var modelLabel = Vue.computed(function () {
        var h = health.value || {};
        var mode = h.model_mode || '';
        if (mode === 'real') {
          return (h.model || '真实模型') + '（真实模型通道，失败自动降级到离线 Mock）';
        }
        return '离线 Mock LLM（规则式适配器，零外部 API Key）';
      });

      return {
        apiBase: apiBase,
        vueVersion: Vue.version,
        modelLabel: modelLabel,

        connected: connected,
        healthLabel: healthLabel,
        healthDotClass: healthDotClass,
        offlineDetail: offlineDetail,
        reconnect: reconnect,

        statTables: statTables,
        statRows: statRows,
        statRequests: statRequests,
        statP95: statP95,

        tenants: TENANTS,
        tenantId: tenantId,
        questionInput: questionInput,
        questionInputEl: questionInputEl,
        pending: pending,
        submitQuestion: submitQuestion,
        suggestions: SUGGESTIONS,
        useSuggestion: useSuggestion,

        turns: turns,
        transcriptEl: transcriptEl,
        statusKey: statusKey,
        turnClass: turnClass,
        tenantName: tenantName,
        copySql: copySql,
        sqlHtml: sqlHtml,
        statusLabel: statusLabel,
        canExport: canExport,
        exportCsv: exportCsv,
        fmtCell: fmtCell,
        fmtInt: fmtInt,
        fmtMs: fmtMs,
        isNumeric: isNumeric,
        rowCountText: rowCountText,
        nodeLabel: nodeLabel,
        traceBarWidth: traceBarWidth,

        schema: schema,
        expanded: expanded,
        search: search,
        searchInput: searchInput,
        onSearchInput: onSearchInput,
        showAllTables: showAllTables,
        toggleTables: toggleTables,
        toggleTableDetail: toggleTableDetail,
        scoreText: scoreText,
        hasRowCount: hasRowCount,

        evalSummary: evalSummary,
        evalError: evalError,
        evalCaption: evalCaption,
        evalRate: evalRate,
        realLlm: realLlm,
        evalPassed: evalPassed,
        evalTotal: evalTotal,
        evalKeys: evalKeys,
        evalCategories: evalCategories,
        evalBarHeight: evalBarHeight,
        evalDetail: evalDetail,
        evalOkWidth: evalOkWidth,
        evalBadWidth: evalBadWidth,
        evalSplitText: evalSplitText,

        toasts: toasts
      };
    }
  });

  app.mount('#app');
})();
