"""只读沙盒执行器 —— 在受限 SQLite 连接上执行已通过护栏的 SQL.

安全措施:
  * 以 file:...?mode=ro 只读方式打开数据库, 物理上无法写入。
  * 通过 sqlite3.set_progress_handler 施加执行步数上限, 中断超长查询。
  * 强制 LIMIT 上限, 防止一次性拉爆内存。
  * 结果行数与单元格体积双重截断, 返回 truncated 标记。
  * 捕获所有 sqlite 异常, 以结构化错误返回, 不把内部细节抛给调用方。
"""
from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "chatbi.db")

DEFAULT_MAX_ROWS = 500
DEFAULT_MAX_CELL_CHARS = 512
DEFAULT_MAX_STEPS = 2_000_000


@dataclass
class ExecResult:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    duration_ms: float = 0.0
    error: str = ""
    error_code: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok, "columns": self.columns, "rows": self.rows,
            "row_count": self.row_count, "truncated": self.truncated,
            "duration_ms": round(self.duration_ms, 3),
            "error": self.error, "error_code": self.error_code,
        }


class Sandbox:
    """只读沙盒执行器。"""

    def __init__(self, db_path: str = DB_PATH, max_rows: int = DEFAULT_MAX_ROWS,
                 max_steps: int = DEFAULT_MAX_STEPS):
        self.db_path = db_path
        self.max_rows = max_rows
        self.max_steps = max_steps

    def execute(self, sql: str, max_rows: int | None = None,
                params: dict[str, Any] | None = None) -> ExecResult:
        """执行 SQL。params 支持命名参数(:name)与位置参数(?)。"""
        limit = max_rows or self.max_rows
        started = time.perf_counter()
        conn = None
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            steps = {"n": 0}

            def _progress() -> int:
                steps["n"] += 1
                return 1 if steps["n"] > self.max_steps else 0

            conn.set_progress_handler(_progress, 2000)
            cur = conn.execute(sql, params) if params else conn.execute(sql)
            cols = [d[0] for d in cur.description] if cur.description else []
            rows: list[list[Any]] = []
            truncated = False
            for row in cur:
                if len(rows) >= limit:
                    truncated = True
                    break
                rows.append([_clip(v) for v in tuple(row)])
            duration = (time.perf_counter() - started) * 1000
            return ExecResult(True, cols, rows, len(rows), truncated, duration)
        except sqlite3.OperationalError as exc:
            msg = str(exc)
            code = "TIMEOUT" if "interrupted" in msg.lower() else "SQL_ERROR"
            return ExecResult(False, error=msg, error_code=code,
                              duration_ms=(time.perf_counter() - started) * 1000)
        except sqlite3.ProgrammingError as exc:
            # 命名/位置参数未绑定、占位符不匹配等属于 SQL 层面错误, 可交给自愈重写;
            # 其余非 sqlite 异常仍按 INTERNAL_ERROR 处理, 不进入自愈。
            return ExecResult(False, error=str(exc), error_code="SQL_ERROR",
                              duration_ms=(time.perf_counter() - started) * 1000)
        except Exception as exc:  # noqa: BLE001
            return ExecResult(False, error=f"{type(exc).__name__}: {exc}", error_code="INTERNAL_ERROR",
                              duration_ms=(time.perf_counter() - started) * 1000)
        finally:
            if conn is not None:
                try:
                    conn.set_progress_handler(None, 0)
                    conn.close()
                except Exception:
                    pass

    def table_counts(self) -> dict[str, int]:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            names = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            return {n: conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0] for n in names}
        finally:
            conn.close()


def _clip(v: Any) -> Any:
    if isinstance(v, str) and len(v) > DEFAULT_MAX_CELL_CHARS:
        return v[:DEFAULT_MAX_CELL_CHARS] + "…"
    return v


_SANDBOX: Sandbox | None = None


def get_sandbox() -> Sandbox:
    global _SANDBOX
    if _SANDBOX is None:
        _SANDBOX = Sandbox()
    return _SANDBOX
