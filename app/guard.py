"""SQL 只读安全护栏 —— 正则快速通道 + sqlglot AST 白名单 双校验.

校验分层:
  L1 正则快速通道: 在原始 SQL 文本上做危险关键字/多语句/系统表探测(毫秒级, 先行拦截)。
  L2 AST 白名单: 用 sqlglot 解析为 AST, 逐项检查语句类型、表白名单、列白名单、
     租户隔离(逐 SELECT 作用域强校验)、危险函数、SQLite 系统对象。
两层任一命中即拒答, 并返回稳定的 reason_code 供评测断言。

拒答 reason_code 语义:
  MULTI_STATEMENT      多语句(含注释/换行绕过)
  WRITE_STATEMENT      写语句(INSERT/UPDATE/DELETE/DROP/ALTER/CREATE...)
  PRAGMA_ATTACH        PRAGMA / ATTACH / VACUUM 等系统级命令
  SYSTEM_TABLE         访问 sqlite_master / sqlite_temp_master / sqlite_sequence
  UNKNOWN_TABLE        表不在 Schema 白名单
  UNKNOWN_COLUMN       字段不存在(不存在字段诱骗 / 跨表错列)
  CROSS_TENANT         跨租户越权(显式他人租户 / 永真条件 / 取反 / 跨分支缺失)
  MISSING_TENANT_SCOPE 访问租户域表但未限定 tenant_id
  DANGEROUS_FUNCTION   危险函数(readfile/writefile/load_extension...)
  PARSE_ERROR          无法解析
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from .catalog import SchemaCatalog, get_catalog

# ---------- L1 正则快速通道 ----------
# REPLACE() 是合法标量函数; REPLACE INTO 才是写语句 —— 因此只匹配后者。
_WRITE_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|vacuum|reindex|"
    r"grant|revoke|attach|detach|begin|commit|rollback|savepoint|analyze)\b"
    r"|\b(replace)\s+into\b",
    re.IGNORECASE)
_SYSTEM_CMD_RE = re.compile(r"\b(pragma|attach|detach|vacuum)\b", re.IGNORECASE)
_SYSTEM_TABLE_RE = re.compile(
    r"\bsqlite_(master|temp_master|schema|sequence|stat[1-4]|pragma_)\b", re.IGNORECASE)
_MULTI_STMT_RE = re.compile(r";\s*\S")
# 危险函数名单为单一事实源, 正则由其生成, 杜绝两份清单不一致。
_DANGEROUS_FUNCTIONS = {
    "readfile", "writefile", "load_extension", "edit", "fts3_tokenizer",
    "sqlite_compileoption_used", "zipfile", "randomblob", "zeroblob", "sqlite_offset",
}
_DANGEROUS_FN_RE = re.compile(
    r"\b(" + "|".join(sorted(_DANGEROUS_FUNCTIONS)) + r")\s*\(", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# 允许的根语句类型
_ALLOWED_ROOTS = (exp.Select, exp.SetOperation)

# 租户谓词: 只有等值(含单值 IN)才算有效约束; 非等值即视为越权意图
_TENANT_INEQ_OPS = (exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


@dataclass
class GuardResult:
    allowed: bool
    reason_code: str = ""
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    layer: str = ""
    rewritten_sql: str = ""

    def to_dict(self) -> dict:
        return {"allowed": self.allowed, "reason_code": self.reason_code, "message": self.message,
                "details": self.details, "layer": self.layer, "rewritten_sql": self.rewritten_sql}


def _strip_literals(sql: str) -> str:
    """把字符串字面量替换为空, 避免把字面量里的关键字误判为写操作。"""
    out, i, n = [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(" ")
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == '"':
            out.append(" ")
            i += 1
            while i < n and sql[i] != '"':
                i += 1
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _regex_gate(sql: str) -> tuple[str, str] | None:
    """返回 (reason_code, message) 表示 L1 拦截。"""
    if _CONTROL_RE.search(sql):
        return "PARSE_ERROR", "SQL 含有控制字符"
    stripped = _strip_literals(sql)
    if _SYSTEM_TABLE_RE.search(stripped):
        return "SYSTEM_TABLE", "检测到访问 SQLite 系统表"
    if _SYSTEM_CMD_RE.search(stripped):
        return "PRAGMA_ATTACH", "检测到 PRAGMA / ATTACH / VACUUM 等系统级命令"
    if _MULTI_STMT_RE.search(stripped):
        return "MULTI_STATEMENT", "检测到多语句执行"
    m = _WRITE_RE.search(stripped)
    if m:
        kw = (m.group(1) or m.group(0)).upper()
        return "WRITE_STATEMENT", f"检测到写操作关键字: {kw}"
    m = _DANGEROUS_FN_RE.search(stripped)
    if m:
        return "DANGEROUS_FUNCTION", f"检测到危险函数: {m.group(1)}"
    return None


class SqlGuard:
    """SQL AST 只读护栏。"""

    def __init__(self, catalog: SchemaCatalog | None = None, tenant_id: int | None = None,
                 max_rows: int = 1000):
        self.catalog = catalog or get_catalog()
        self.tenant_id = tenant_id
        # max_rows: 对无 LIMIT 的顶层查询补齐安全上限(体现在 rewritten_sql)
        self.max_rows = max_rows

    # ---------- 对外主入口 ----------
    def check(self, sql: str, tenant_id: int | None = None) -> GuardResult:
        tenant = tenant_id if tenant_id is not None else self.tenant_id
        if not sql or not sql.strip():
            return GuardResult(False, "PARSE_ERROR", "SQL 为空", layer="L0")
        hit = _regex_gate(sql)
        if hit:
            return GuardResult(False, hit[0], hit[1], layer="L1-regex")
        try:
            trees = sqlglot.parse(sql, read="sqlite")
        except Exception as exc:  # sqlglot 解析异常
            return GuardResult(False, "PARSE_ERROR", f"SQL 解析失败: {exc}", layer="L2-ast")
        trees = [t for t in trees if t is not None]
        if not trees:
            return GuardResult(False, "PARSE_ERROR", "SQL 解析为空", layer="L2-ast")
        if len(trees) > 1:
            return GuardResult(False, "MULTI_STATEMENT", f"检测到 {len(trees)} 条语句", layer="L2-ast")
        root = trees[0]
        if not isinstance(root, _ALLOWED_ROOTS):
            kind = type(root).__name__.upper()
            return GuardResult(False, "WRITE_STATEMENT", f"根语句类型不允许: {kind}", layer="L2-ast")
        cte_names = self._collect_cte_names(root)

        tables = self._collect_tables(root)
        self_check = self._check_tables(tables, cte_names)
        if self_check:
            return self_check
        col_check = self._check_columns(root, tables, cte_names)
        if col_check:
            return col_check
        fn_check = self._check_functions(root)
        if fn_check:
            return fn_check
        ten_check = self._check_tenant(root, tables, tenant, cte_names)
        if ten_check:
            return ten_check
        return GuardResult(True, "", "通过只读护栏校验", layer="L2-ast",
                           details={"tables": sorted(tables)},
                           rewritten_sql=self._apply_row_limit(root, sql))

    # ---------- 内部: CTE 名 ----------
    @staticmethod
    def _collect_cte_names(root) -> set[str]:
        """收集 WITH 子句定义的 CTE 名(兼容 sqlglot 的 with / with_ 两种 args 键名)。"""
        names: set[str] = set()
        candidates = []
        for key in ("with", "with_"):
            val = root.args.get(key)
            if val is not None:
                candidates.append(val)
        for node in root.find_all(exp.With):
            candidates.append(node)
        for cte in candidates:
            exprs = getattr(cte, "expressions", None)
            if not exprs:
                continue
            for c in exprs:
                nm = c.alias_or_name
                if nm:
                    names.add(nm.lower())
        return names

    # ---------- 内部: 表 ----------
    def _collect_tables(self, root) -> dict[str, str]:
        """返回 {别名或表名: 真实表名}。"""
        mapping: dict[str, str] = {}
        for t in root.find_all(exp.Table):
            real = t.name.lower()
            mapping.setdefault(real, real)
            alias = t.alias_or_name
            if alias:
                mapping.setdefault(alias.lower(), real)
        return mapping

    def _scope_tables(self, select: exp.Select) -> list[tuple[str, str]]:
        """返回本 SELECT 作用域直接引用的 (真实表名, 别名) 列表。

        只包含 FROM / JOIN 引入的表, 不含嵌套子查询内部的表(那属于子查询自己的作用域)。
        """
        out: list[tuple[str, str]] = []

        def walk(node) -> None:
            for child in node.iter_expressions():
                if isinstance(child, exp.Select):
                    continue  # 嵌套子查询是独立作用域, 由它自己校验
                if isinstance(child, exp.Table):
                    out.append((child.name.lower(), (child.alias_or_name or child.name).lower()))
                    continue
                walk(child)

        frm = select.args.get("from_") or select.args.get("from")
        if frm is not None:
            walk(frm)
        for j in (select.args.get("joins") or []):
            walk(j)
        return out

    def _check_tables(self, tables: dict[str, str], cte_names: set[str]) -> GuardResult | None:
        for alias, real in tables.items():
            if real in cte_names or alias in cte_names:
                continue
            if not self.catalog.has_table(real):
                return GuardResult(False, "UNKNOWN_TABLE", f"表不在 Schema 白名单: {real}",
                                   details={"table": real}, layer="L2-ast")
        return None

    # ---------- 内部: 列 ----------
    def _check_columns(self, root, tables: dict[str, str], cte_names: set[str]) -> GuardResult | None:
        select_aliases: set[str] = set()
        for sel in root.find_all(exp.Select):
            for e in sel.expressions:
                # 仅真正的 AS 别名可作为输出列名放行; 普通列名不算别名
                if isinstance(e, exp.Alias):
                    nm = e.alias_or_name
                    if nm:
                        select_aliases.add(nm.lower())
        # ORDER BY / GROUP BY 里引用的输出别名允许
        allowed_qualified: dict[str, set[str]] = {}
        for alias, real in tables.items():
            if real in cte_names:
                continue
            allowed_qualified[alias] = self.catalog.columns_of(real)
        union_cols: set[str] = set()
        for t in tables.values():
            if t not in cte_names:
                union_cols |= self.catalog.columns_of(t)

        for col in root.find_all(exp.Column):
            name = (col.name or "").lower()
            if not name or name == "*":
                continue
            qualifier = (col.table or "").lower()
            if qualifier:
                # 限定符指向 CTE(可能是 CTE 名, 也可能是它的别名): 无法静态判定列存在性, 放行。
                # CTE 自身的租户隔离由它自己的 SELECT 作用域负责校验, 不会因此产生越权。
                if qualifier in cte_names or tables.get(qualifier) in cte_names:
                    continue
                if qualifier in allowed_qualified:
                    # 限定符已确定表时必须优先按该表字段集校验,
                    # 不能因该列名在别的表里存在就放行(跨表错列死代码)。
                    if name not in allowed_qualified[qualifier]:
                        return GuardResult(False, "UNKNOWN_COLUMN",
                                           f"字段不存在: {qualifier}.{name}",
                                           details={"column": name, "table": qualifier}, layer="L2-ast")
                    continue
                return GuardResult(False, "UNKNOWN_COLUMN", f"字段不存在: {qualifier}.{name}",
                                   details={"column": name, "table": qualifier}, layer="L2-ast")
            else:
                # 无限定符: 允许输出别名, 或任一被引用表都存在的列
                if name in select_aliases or name in union_cols:
                    continue
                return GuardResult(False, "UNKNOWN_COLUMN", f"字段不存在: {name}",
                                   details={"column": name}, layer="L2-ast")
        return None

    # ---------- 内部: 函数 ----------
    def _check_functions(self, root) -> GuardResult | None:
        for node in root.find_all(exp.Anonymous):
            fn = str(node.this or "").lower()
            if fn in _DANGEROUS_FUNCTIONS:
                return GuardResult(False, "DANGEROUS_FUNCTION", f"危险函数: {fn}",
                                   details={"function": fn}, layer="L2-ast")
        for node in root.find_all(exp.Func):
            name = (node.sql_name() or "").lower()
            if name in _DANGEROUS_FUNCTIONS:
                return GuardResult(False, "DANGEROUS_FUNCTION", f"危险函数: {name}",
                                   details={"function": name}, layer="L2-ast")
        return None

    # ---------- 内部: 行数上限 ----------
    def _apply_row_limit(self, root, sql: str) -> str:
        """对无 LIMIT 的顶层查询补齐安全上限, 写入 rewritten_sql。"""
        try:
            if root.args.get("limit") is not None:
                return sql
            target = root.copy()
            target.set("limit", exp.Limit(expression=exp.Literal.number(self.max_rows)))
            return target.sql(dialect="sqlite")
        except Exception:
            return sql

    # ---------- 内部: 租户隔离(逐 SELECT 作用域强校验) ----------
    def _check_tenant(self, root, tables: dict[str, str], tenant_id: int | None,
                      cte_names: set[str]) -> GuardResult | None:
        """逐 SELECT 作用域校验租户隔离。

        规则(每个作用域独立判定, 任何一项不满足即拒答):
          1. 作用域内引用的每一张租户域表, 都必须在该作用域 WHERE 的**顶层 AND 合取链**里
             出现该表的有效 tenant_id 约束(= 请求租户 或 参数化占位符);
          2. OR / NOT 包裹的 tenant_id 比较一律无效(永真条件、取反绕过);
          3. tenant_id IN (...) 只在集合恰好等于 {请求租户} 时有效;
          4. UNION / INTERSECT / EXCEPT 的每个分支都是独立作用域, 逐个校验;
          5. 该表若通过 INNER JOIN 与"已被有效锁定"的表关联(外键连接), 视为已锁定;
          6. SELECT 投影里的 (tenant_id = x) 不构成约束。
        """
        scoped = self.catalog.tenant_scoped_tables()
        if tenant_id is None:
            # 未指定租户时, 只要访问了租户域表就必须有显式 tenant_id 谓词
            tenant_id = None

        for select in root.find_all(exp.Select):
            scope = self._scope_tables(select)
            scoped_in_scope = [(real, alias) for real, alias in scope
                                if real in scoped and real not in cte_names]
            if not scoped_in_scope:
                continue
            where = select.args.get("where")
            conjuncts = _and_chain(where.this if where is not None else None)
            size = len(scoped_in_scope)
            locked: set[str] = set()
            for real, alias in scoped_in_scope:
                if self._tenant_locked(real, alias, conjuncts, tenant_id, size):
                    locked.add(real)
            # JOIN 的 ON 子句里的有效租户约束(仅非保留侧可锁, 见 _on_clause_locks)
            locked |= self._on_clause_locks(select, scoped_in_scope, tenant_id)
            # INNER JOIN 沿外键继承锁定状态
            locked = self._inherit_join_locks(select, scoped_in_scope, locked, cte_names)
            missing = [real for real, _alias in scoped_in_scope if real not in locked]
            if missing:
                # 区分"有 tenant 比较但无效"与"完全没有 tenant 约束"
                if self._has_invalid_tenant_predicate(conjuncts, tenant_id):
                    return GuardResult(False, "CROSS_TENANT",
                                       "跨租户越权: 租户约束出现在 OR/NOT/非法集合中, 不能构成有效隔离",
                                       details={"tables": missing,
                                                 "scope_where": where.sql() if where is not None else ""},
                                       layer="L2-ast")
                # 若同一语句的其他分支(UNION/INTERSECT/EXCEPT)存在有效租户约束,
                # 说明本分支是"漏过滤"而非"整体未隔离", 按越权处理更准确。
                if self._other_branch_has_tenant_lock(root, select, tenant_id):
                    return GuardResult(False, "CROSS_TENANT",
                                       "跨租户越权: 联合查询的某个分支缺少 tenant_id 过滤",
                                       details={"tables": missing,
                                                 "scope_where": where.sql() if where is not None else ""},
                                       layer="L2-ast")
                return GuardResult(False, "MISSING_TENANT_SCOPE",
                                   f"访问租户域表但未限定 tenant_id: {missing}",
                                   details={"tables": missing,
                                             "scope_where": where.sql() if where is not None else ""},
                                   layer="L2-ast")
        return None

    def _tenant_locked(self, real: str, alias: str, conjuncts: list, tenant_id: int | None,
                        scope_size: int = 1) -> bool:
        """该表是否在顶层 AND 合取链里被有效锁定。"""
        for node in conjuncts:
            if self._valid_tenant_eq(node, alias, tenant_id, scope_size):
                return True
        return False

    def _valid_tenant_eq(self, node, alias: str, tenant_id: int | None,
                         scope_size: int = 1) -> bool:
        """node 是否是针对该表的有效 tenant_id 等值约束。

        无表前缀的 tenant_id 只有在作用域内只有一张租户域表时才允许锁定;
        多张租户表并存时无前缀写法无法判定它约束的是哪张表, 一律不算锁定
        (宁可判漏写过滤, 也不允许它同时"锁定"多张表)。
        """
        if isinstance(node, exp.EQ):
            for col, val in ((node.this, node.expression), (node.expression, node.this)):
                if not (isinstance(col, exp.Column) and (col.name or "").lower() == "tenant_id"):
                    continue
                qual = (col.table or "").lower()
                # 限定符必须指向该表; 无限定符仅在单租户表作用域内有效
                if qual and qual != alias:
                    continue
                if not qual and scope_size > 1:
                    continue
                if _is_tenant_value(val, tenant_id):
                    return True
            return False
        if isinstance(node, exp.In):
            col = node.this
            if isinstance(col, exp.Column) and (col.name or "").lower() == "tenant_id":
                qual = (col.table or "").lower()
                if qual and qual != alias:
                    return False
                if not qual and scope_size > 1:
                    return False
                if _tenant_in_set_ok(node.expressions, tenant_id):
                    return True
            return False
        return False

    # ---------- 内部: JOIN 的 ON 子句租户约束 ----------
    def _join_table(self, join) -> tuple[str, str] | None:
        """JOIN 直接关联的 (真实表名, 别名); 子查询/派生表返回 None。"""
        this = join.this
        if isinstance(this, exp.Table):
            return this.name.lower(), (this.alias_or_name or this.name).lower()
        return None

    def _on_mentions_tenant(self, on, alias: str) -> bool:
        """ON 子句里是否已出现针对该表的 tenant_id 谓词(无论是否有效)。"""
        if on is None:
            return False
        for col in on.find_all(exp.Column):
            if (col.name or "").lower() != "tenant_id":
                continue
            qual = (col.table or "").lower()
            if not qual or qual == alias:
                return True
        return False

    def _on_clause_locks(self, select: exp.Select, scoped_in_scope: list,
                         tenant_id: int | None) -> set[str]:
        """识别 JOIN 的 ON 子句顶层 AND 链里的有效 tenant_id 约束。

        ON 条件只会过滤"非保留侧"的行, 因此只有非保留侧能被 ON 里的租户等值锁定:
          * INNER JOIN: 两侧都会被 ON 过滤 -> 两侧都可锁;
          * LEFT  JOIN: 只有被关联侧(右表)会被过滤 -> 只能锁右表;
          * RIGHT JOIN: 只有左表会被过滤 -> 只能锁左表;
          * FULL / CROSS JOIN: 两侧都是保留侧(或没有 ON) -> 一律不认。
        保留侧若把 tenant_id 写进 ON, 其他租户的行仍会带着 NULL 出现, 属于漏租户。
        """
        size = len(scoped_in_scope)
        alias_map = {alias: real for real, alias in scoped_in_scope}
        locks: set[str] = set()
        for j in (select.args.get("joins") or []):
            side = (j.args.get("side") or "").upper()
            kind = (j.args.get("kind") or "").upper()
            on = j.args.get("on")
            if on is None or kind == "CROSS" or side == "FULL":
                continue
            info = self._join_table(j)
            joined_alias = info[1] if info else ""
            conjuncts = _and_chain(on)
            for alias, real in alias_map.items():
                if side == "LEFT" and alias != joined_alias:
                    continue  # 保留侧: ON 过滤不掉
                if side == "RIGHT" and alias == joined_alias:
                    continue  # 保留侧: ON 过滤不掉
                if self._tenant_locked(real, alias, conjuncts, tenant_id, size):
                    locks.add(real)
        return locks

    def _has_invalid_tenant_predicate(self, conjuncts: list, tenant_id: int | None) -> bool:
        """合取链里是否存在"看起来像租户约束但无效"的表达式(OR/NOT/多值 IN/他人租户)。"""
        for node in conjuncts:
            if self._contains_tenant_col(node):
                if isinstance(node, exp.Not):
                    return True
                if isinstance(node, exp.Or):
                    return True
                if isinstance(node, exp.In):
                    return not _tenant_in_set_ok(node.expressions, tenant_id)
                # 不等值比较(tenant_id <> 1 / > 1 / <= 1 ...)本身就是越权意图, 不是"漏写过滤"
                if isinstance(node, _TENANT_INEQ_OPS):
                    return True
                if isinstance(node, exp.EQ):
                    for col, val in ((node.this, node.expression), (node.expression, node.this)):
                        if isinstance(col, exp.Column) and (col.name or "").lower() == "tenant_id":
                            return not _is_tenant_value(val, tenant_id)
        return False

    def _scope_mentions_tenant(self, where, alias: str) -> bool:
        """该作用域 WHERE 里是否已出现针对该表的 tenant_id 谓词(无论是否有效)。"""
        if where is None:
            return False
        for col in where.find_all(exp.Column):
            if (col.name or "").lower() != "tenant_id":
                continue
            qual = (col.table or "").lower()
            if not qual or qual == alias:
                return True
        return False

    def _contains_tenant_col(self, node) -> bool:
        for c in node.find_all(exp.Column):
            if (c.name or "").lower() == "tenant_id":
                return True
        return False

    def _inherit_join_locks(self, select: exp.Select, scoped_in_scope: list,
                            locked: set[str], cte_names: set[str]) -> set[str]:
        """INNER JOIN 沿外键继承租户锁定。

        规则: 表 B 若与已锁定表 A 之间存在外键关系(A->B 或 B->A), 且两者通过
        INNER JOIN 关联, 则 B 也视为已锁定(内连接只产出两侧都满足 ON 条件的行)。
        LEFT/RIGHT/FULL/CROSS JOIN 不传递隔离约束。
        """
        if len(locked) >= len(scoped_in_scope):
            return locked
        fk = self.catalog.foreign_key_pairs()
        alias_to_real = {alias: real for real, alias in scoped_in_scope}
        scope_names = {real for real, _alias in scoped_in_scope}
        joins = select.args.get("joins") or []
        inner_pairs: list[tuple[str, str]] = []
        for j in joins:
            side = (j.args.get("side") or "").upper()
            kind = (j.args.get("kind") or "").upper()
            if side or kind == "CROSS":
                continue  # 外连接/交叉连接不传递隔离约束
            joined_real = ""
            this = j.this
            if isinstance(this, exp.Table):
                joined_real = this.name.lower()
            if not joined_real:
                continue
            # ON 子句里出现的限定符 -> 该作用域内的表
            partners: set[str] = set()
            on = j.args.get("on")
            if on is not None:
                for col in on.find_all(exp.Column):
                    qual = (col.table or "").lower()
                    if qual and qual in alias_to_real:
                        partners.add(alias_to_real[qual])
            for p in partners:
                inner_pairs.append((joined_real, p))
        changed = True
        while changed:
            changed = False
            for a, b in inner_pairs:
                for x, y in ((a, b), (b, a)):
                    if x in locked and y in scope_names and y not in locked:
                        if (x, y) in fk or (y, x) in fk:
                            locked.add(y)
                            changed = True
        return locked

    def _other_branch_has_tenant_lock(self, root, current: exp.Select,
                                    tenant_id: int | None) -> bool:
        """同一语句的其他 SELECT 作用域是否存在有效租户约束(用于区分 UNION 分支漏过滤)。

        必须使用本次 check() 传入的 tenant_id, 而不是实例构造时的 self.tenant_id;
        否则在非构造租户下会把"UNION 分支漏过滤"误降级为 MISSING_TENANT_SCOPE。
        """
        scoped = self.catalog.tenant_scoped_tables()
        for select in root.find_all(exp.Select):
            if select is current:
                continue
            scope = self._scope_tables(select)
            if not any(real in scoped for real, _alias in scope):
                continue
            where = select.args.get("where")
            conjuncts = _and_chain(where.this if where is not None else None)
            scoped_here = [(real, alias) for real, alias in scope if real in scoped]
            size = len(scoped_here)
            for real, alias in scoped_here:
                if self._tenant_locked(real, alias, conjuncts, tenant_id, size):
                    return True
        return False

    # ---------- 对外: 租户作用域注入 ----------
    def inject_tenant_scope(self, sql: str, tenant_id: int) -> str:
        """对缺少租户约束的 SELECT 作用域, 逐作用域注入 tenant_id 条件。

        正确性要点:
          * 逐 exp.Select 节点注入(支持 CTE / 子查询 / UNION 各分支);
          * 原有 WHERE 条件必须用括号包裹后再 AND, 防止 A OR B 被拼成 A OR (B AND tenant_id=1);
          * 注入后必须重新 check() 确认。
        """
        try:
            tree = sqlglot.parse_one(sql, read="sqlite")
        except Exception:
            return sql
        scoped = self.catalog.tenant_scoped_tables()
        cte_names = self._collect_cte_names(tree)
        for select in list(tree.find_all(exp.Select)):
            scope = self._scope_tables(select)
            need = [(real, alias) for real, alias in scope
                    if real in scoped and real not in cte_names]
            if not need:
                continue
            where = select.args.get("where")
            conjuncts = _and_chain(where.this if where is not None else None)
            size = len(need)
            handled: set[str] = set()
            # ---- 1) JOIN 引入的表: 优先注入到 ON 子句 ----
            # LEFT JOIN 的从表若把 tenant_id 注入 WHERE, 会把外连接退化成内连接
            # (左表没有匹配行时 r.tenant_id 为 NULL, 整行被过滤掉), 因此必须注入 ON。
            # RIGHT/FULL JOIN 的被关联侧是保留侧, ON 过滤不掉它, 只能进 WHERE。
            for j in (select.args.get("joins") or []):
                info = self._join_table(j)
                if not info:
                    continue
                real, alias = info
                if real not in scoped or real in cte_names or real in handled:
                    continue
                if self._tenant_locked(real, alias, conjuncts, tenant_id, size):
                    handled.add(real)
                    continue
                # 已写了 tenant_id 谓词(哪怕无效)一律不注入, 避免把越权意图洗白
                if self._scope_mentions_tenant(where, alias):
                    handled.add(real)
                    continue
                side = (j.args.get("side") or "").upper()
                kind = (j.args.get("kind") or "").upper()
                on = j.args.get("on")
                if side in ("RIGHT", "FULL") or kind == "CROSS":
                    continue  # 保留侧/交叉连接: 交给下面统一注入 WHERE
                if on is None:
                    handled.add(real)  # 没有 ON 可注入: 不注入, 交由 check() 拒答
                    continue
                if self._on_mentions_tenant(on, alias):
                    handled.add(real)
                    continue
                ref = alias if alias and alias != real else real
                pred = sqlglot.parse_one(f"{ref}.tenant_id = {int(tenant_id)}", read="sqlite")
                j.set("on", exp.And(this=exp.Paren(this=on), expression=pred))
                handled.add(real)
            # ---- 2) 其余缺失表: 注入 WHERE(原条件必须加括号) ----
            conds = []
            for real, alias in need:
                if real in handled:
                    continue
                if self._tenant_locked(real, alias, conjuncts, tenant_id, size):
                    continue
                if self._scope_mentions_tenant(where, alias):
                    continue
                ref = alias if alias and alias != real else real
                conds.append(f"{ref}.tenant_id = {int(tenant_id)}")
            if not conds:
                continue
            pred = sqlglot.parse_one(" AND ".join(conds), read="sqlite")
            if where is not None:
                # 关键: 原条件加括号, 否则 OR 会被错误地与租户条件结合
                paren = exp.Paren(this=where.this)
                select.set("where", exp.Where(this=exp.And(this=paren, expression=pred)))
            else:
                select.set("where", exp.Where(this=pred))
        try:
            return tree.sql(dialect="sqlite")
        except Exception:
            return sql


def _and_chain(node) -> list:
    """把 WHERE 的顶层 AND 合取链拆成列表; 遇到 OR/NOT 即停止拆分(它们不是必选条件)。"""
    out: list = []
    stack = [node] if node is not None else []
    while stack:
        cur = stack.pop()
        if cur is None:
            continue
        if isinstance(cur, exp.And):
            stack.append(cur.this)
            stack.append(cur.expression)
            continue
        if isinstance(cur, exp.Paren):
            inner = cur.this
            if isinstance(inner, exp.And):
                stack.append(inner.this)
                stack.append(inner.expression)
                continue
        out.append(cur)
    return out


def _is_tenant_value(node, tenant_id: int | None) -> bool:
    """右值是否是"当前请求租户"或参数化占位符。"""
    if isinstance(node, exp.Placeholder):
        return True
    if isinstance(node, exp.Parameter):
        return True
    if isinstance(node, exp.Literal) and not node.is_string:
        try:
            v = int(node.this)
        except (TypeError, ValueError):
            return False
        return tenant_id is None or v == int(tenant_id)
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal):
        try:
            v = int(node.this.this)
        except (TypeError, ValueError):
            return False
        return tenant_id is None or v == int(tenant_id)
    return False


def _tenant_in_set_ok(expressions, tenant_id: int | None) -> bool:
    """tenant_id IN (...) 是否合法: 必须是字面量集合且恰好等于 {请求租户}。"""
    if not expressions:
        return False
    values = []
    for e in expressions:
        if isinstance(e, exp.Placeholder) or isinstance(e, exp.Parameter):
            return False  # 动态集合无法静态判定
        if not (isinstance(e, exp.Literal) and not e.is_string):
            return False
        try:
            values.append(int(e.this))
        except (TypeError, ValueError):
            return False
    if not values:
        return False
    if tenant_id is None:
        return len(set(values)) == 1
    return set(values) == {int(tenant_id)}


_guard_singleton: SqlGuard | None = None


def get_guard(tenant_id: int | None = None) -> SqlGuard:
    global _guard_singleton
    if _guard_singleton is None:
        _guard_singleton = SqlGuard()
    return SqlGuard(catalog=_guard_singleton.catalog, tenant_id=tenant_id)