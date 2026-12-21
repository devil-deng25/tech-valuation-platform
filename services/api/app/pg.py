"""PostgreSQL 适配层（psycopg 3）：让 `db.py` 的 SQLite 风格 SQL 在 PostgreSQL 上运行。

设计：
- `db.connect(db_path)` 在 `db_path` 为 `postgresql://...` 时走本模块；否则仍走单文件 SQLite（默认，零依赖）。
- 兼容层只做最小且确定的翻译：
  - `?` 占位符 → `%s`（有参数时才转义字面 `%`）；
  - `INTEGER PRIMARY KEY AUTOINCREMENT` → `BIGSERIAL PRIMARY KEY`（DDL）；
  - `INSERT OR IGNORE INTO` → `INSERT INTO ... ON CONFLICT DO NOTHING`；
  - `INSERT ...` 且未带 RETURNING 时自动追加 `RETURNING id`，以模拟 `cursor.lastrowid`；
  - `PRAGMA ...` 语句直接忽略（SQLite 专有）；
  - Python `bool` 参数按 `int` 传入（兼容 INTEGER 0/1 列）；
  - 行对象为 dict（支持 `row["col"]` 与 `dict(row)`）。
- 异常映射：PG 唯一约束/检查约束 → `sqlite3.IntegrityError`；连接/运维错误 → `sqlite3.OperationalError`，
  使 `main.py` 的异常处理器在两种后端上行为一致。
- 仅主业务库支持 PG；LangGraph 检查点（SqliteSaver）仍使用本地 SQLite 文件。
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

_PG_PREFIXES = ("postgresql://", "postgres://", "postgresql+psycopg://")
_AUTOINC_RE = re.compile(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", re.I)
_OR_IGNORE_RE = re.compile(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", re.I)


def is_postgres(db_path: Any) -> bool:
    return isinstance(db_path, str) and db_path.startswith(_PG_PREFIXES)


def _dsn(db_path: str) -> str:
    return db_path.replace("postgresql+psycopg://", "postgresql://", 1)


def translate_sql(sql: str, *, has_params: bool) -> tuple[str, bool, bool]:
    """返回 (pg_sql, 是否 INSERT OR IGNORE, 是否应追加 RETURNING id)。"""
    s = sql.strip()
    if s.upper().startswith("PRAGMA"):
        return "", False, False
    or_ignore = bool(_OR_IGNORE_RE.search(s))
    s = re.sub(r"\bBEGIN\s+(IMMEDIATE|EXCLUSIVE|DEFERRED)\b", "BEGIN", s, flags=re.I)
    s = _AUTOINC_RE.sub("BIGSERIAL PRIMARY KEY", s)
    s = _OR_IGNORE_RE.sub("INSERT INTO", s)
    if or_ignore:
        low = s.lower()
        if "on conflict" not in low and "returning" not in low:
            s = s.rstrip().rstrip(";") + (" " if not s.endswith("\n") else "") + "ON CONFLICT DO NOTHING"
    want_returning = False
    low = s.lower()
    if low.startswith("insert into") and " on conflict" not in low and "returning" not in low:
        want_returning = True
    if has_params:
        s = s.replace("%", "%%").replace("?", "%s")
    return s, or_ignore, want_returning


def _adapt_params(params: Any) -> Any:
    if params is None:
        return None
    def conv(p: Any) -> Any:
        return int(p) if isinstance(p, bool) else p
    if isinstance(params, (tuple, list)):
        return tuple(conv(p) for p in params)
    return params


def _wrap_error(exc: Exception) -> Exception:
    name = type(exc).__name__
    msg = str(exc).splitlines()[0][:300] if str(exc) else name
    if "Unique" in name or "Integrity" in name or "Check" in name or "NotNull" in name or "ForeignKey" in name:
        return sqlite3.IntegrityError(msg)
    return sqlite3.OperationalError(f"postgres: {msg}")


class _PgResult:
    """包装 psycopg 游标，暴露与 sqlite3.Cursor 相近的接口（fetchone/fetchall/lastrowid/rowcount）。"""

    def __init__(self, cur: Any, lastrowid: Any = None) -> None:
        self._cur = cur
        self.lastrowid = lastrowid

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount) if self._cur.rowcount is not None else -1

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    def __iter__(self) -> Iterator[Any]:
        return iter(self._cur)


class PgConnection:
    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def execute(self, sql: str, params: Any = None) -> _PgResult:
        pg_sql, _or_ignore, want_returning = translate_sql(sql, has_params=params is not None)
        if not pg_sql:
            return _PgResult(_EmptyCursor())
        if want_returning:
            pg_sql = pg_sql.rstrip().rstrip(";") + " RETURNING id"
        try:
            cur = self._raw.cursor()
            cur.execute(pg_sql, _adapt_params(params))
            lastrowid: Any = None
            if want_returning:
                row = cur.fetchone()
                if row:
                    v = row["id"]
                    try:
                        lastrowid = int(v)
                    except (TypeError, ValueError):
                        lastrowid = v  # TEXT 主键（如 run_xxx / ev_xxx）
            return _PgResult(cur, lastrowid)
        except Exception as exc:  # noqa: BLE001 - 统一映射为 sqlite3 异常族
            self._raw.rollback()
            raise _wrap_error(exc) from exc

    def executescript(self, script: str) -> None:
        for stmt in script.split(";"):
            if stmt.strip():
                self.execute(stmt)

    def commit(self) -> None:
        self._raw.commit()

    def rollback(self) -> None:
        self._raw.rollback()

    def close(self) -> None:
        try:
            self._raw.close()
        except Exception:  # noqa: BLE001
            pass


class _EmptyCursor:
    lastrowid = None
    rowcount = -1

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[Any]:
        return []


@contextmanager
def connect(db_path: str) -> Iterator[PgConnection]:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:  # pragma: no cover - 缺驱动时给出明确指引
        raise sqlite3.OperationalError("PostgreSQL 驱动未安装：请安装 psycopg[binary]（pip install 'psycopg[binary]'）") from exc
    try:
        raw = psycopg.connect(_dsn(db_path), row_factory=dict_row, connect_timeout=10)
    except Exception as exc:  # noqa: BLE001
        raise sqlite3.OperationalError(f"postgres connect failed: {str(exc)[:200]}") from exc
    conn = PgConnection(raw)
    try:
        yield conn
    finally:
        conn.close()


__all__ = ["PgConnection", "connect", "is_postgres", "translate_sql"]