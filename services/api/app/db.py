"""SQLite 持久层：评估记录、防篡改审计链、幂等键。

设计：
- 单文件 SQLite（WAL），零外部依赖，便于本地/CI 运行；生产可平滑迁移 PostgreSQL。
- audit_log 采用哈希链（prev_hash + entry_hash），任何记录被篡改都可通过 verify_audit_chain 发现。
- **业务写入与审计写入同事务**（create_evaluation_atomic / confirm_evaluation_atomic）：
  审计不可写时整体回滚（fail-closed），不会出现「有业务数据、无审计」的半条记录。
- 故障注入钩子（AC-02）：db_locked / db_io / audit_fail / idem_fail，默认关闭。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import faults
from .errors import AuditUnavailable, IdempotencyUnavailable

GENESIS_HASH = "GENESIS"

SCHEMA = """
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    engine_version TEXT NOT NULL,
    data_version TEXT NOT NULL,
    input_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    eval_value TEXT NOT NULL,
    request_id TEXT,
    idempotency_key TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_tenant_created ON evaluations(tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    request_id TEXT,
    tenant_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT,
    outcome TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_tenant_id ON audit_log(tenant_id, id DESC);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    tenant_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, endpoint, key)
);

CREATE TABLE IF NOT EXISTS alert_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    tenant_id TEXT,
    actor_id TEXT,
    actor_role TEXT,
    request_id TEXT,
    resource_type TEXT,
    resource_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_alert_tenant_id ON alert_log(tenant_id, id DESC);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    # 故障注入：模拟 SQLite 写锁超时 / 磁盘 IO 错误（默认关闭）
    fc = faults.controller()
    if fc.hit("db_locked"):
        raise sqlite3.OperationalError("database is locked (fault-injected)")
    if fc.hit("db_io"):
        raise sqlite3.OperationalError("disk I/O error (fault-injected)")
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        conn.commit()


# --------------------------------------------------------------------------- #
# 审计链
# --------------------------------------------------------------------------- #
def _audit_hash(
    prev_hash: str,
    ts: str,
    request_id: str | None,
    tenant_id: str,
    actor_id: str,
    actor_role: str,
    action: str,
    resource_type: str,
    resource_id: str | None,
    outcome: str,
    detail_json: str,
) -> str:
    parts = [prev_hash, ts, request_id or "", tenant_id, actor_id, actor_role, action, resource_type, resource_id or "", outcome, detail_json]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _append_audit_in_tx(
    conn: sqlite3.Connection,
    *,
    ts: str,
    request_id: str | None,
    tenant_id: str,
    actor_id: str,
    actor_role: str,
    action: str,
    resource_type: str,
    resource_id: str | None,
    outcome: str,
    detail_json: str,
) -> tuple[int, str]:
    """在调用方已开启的事务内追加一条审计记录（哈希链 -> 上一条 entry_hash）。"""
    row = conn.execute("SELECT entry_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = row["entry_hash"] if row else GENESIS_HASH
    entry_hash = _audit_hash(
        prev_hash, ts, request_id, tenant_id, actor_id, actor_role, action, resource_type, resource_id, outcome, detail_json
    )
    cur = conn.execute(
        """INSERT INTO audit_log
           (ts, request_id, tenant_id, actor_id, actor_role, action, resource_type, resource_id, outcome, detail_json, prev_hash, entry_hash)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ts, request_id, tenant_id, actor_id, actor_role, action, resource_type, resource_id, outcome, detail_json, prev_hash, entry_hash),
    )
    return int(cur.lastrowid), entry_hash


def append_audit(
    db_path: str | Path,
    *,
    request_id: str | None,
    tenant_id: str,
    actor_id: str,
    actor_role: str,
    action: str,
    resource_type: str,
    resource_id: str | None,
    outcome: str,
    detail: dict[str, Any] | None = None,
) -> tuple[int, str]:
    if faults.controller().hit("audit_fail"):
        raise AuditUnavailable()
    ts = utc_now()
    detail_json = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        audit_id, entry_hash = _append_audit_in_tx(
            conn, ts=ts, request_id=request_id, tenant_id=tenant_id, actor_id=actor_id,
            actor_role=actor_role, action=action, resource_type=resource_type,
            resource_id=resource_id, outcome=outcome, detail_json=detail_json,
        )
        conn.commit()
    return audit_id, entry_hash


def verify_audit_chain(db_path: str | Path) -> dict[str, Any]:
    """校验整条审计链；返回 {valid, checked, broken_id}。"""
    prev = GENESIS_HASH
    checked = 0
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id ASC").fetchall()
    for r in rows:
        checked += 1
        expected = _audit_hash(
            prev, r["ts"], r["request_id"], r["tenant_id"], r["actor_id"], r["actor_role"],
            r["action"], r["resource_type"], r["resource_id"], r["outcome"], r["detail_json"],
        )
        if r["prev_hash"] != prev or r["entry_hash"] != expected:
            return {"valid": False, "checked": checked, "broken_id": r["id"]}
        prev = r["entry_hash"]
    return {"valid": True, "checked": checked, "broken_id": None}


def audit_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["detail"] = json.loads(d.pop("detail_json"))
    except (ValueError, TypeError):
        d["detail"] = {}
    return d


# --------------------------------------------------------------------------- #
# 评估记录
# --------------------------------------------------------------------------- #
def insert_evaluation(
    db_path: str | Path,
    *,
    ev_id: str,
    tenant_id: str,
    created_by: str,
    status: str,
    engine_version: str,
    data_version: str,
    input_data: dict,
    result_data: dict,
    eval_value: str,
    request_id: str | None,
    idempotency_key: str | None,
) -> None:
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute(
            """INSERT INTO evaluations
               (id, tenant_id, created_by, created_at, updated_at, status, engine_version, data_version,
                input_json, result_json, eval_value, request_id, idempotency_key)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ev_id, tenant_id, created_by, now, now, status, engine_version, data_version,
                json.dumps(input_data, ensure_ascii=False), json.dumps(result_data, ensure_ascii=False),
                eval_value, request_id, idempotency_key,
            ),
        )
        conn.commit()


def get_evaluation(db_path: str | Path, ev_id: str) -> sqlite3.Row | None:
    with connect(db_path) as conn:
        return conn.execute("SELECT * FROM evaluations WHERE id = ?", (ev_id,)).fetchone()


def list_evaluations(
    db_path: str | Path, tenant_id: str, created_by: str | None, limit: int, offset: int
) -> tuple[list[sqlite3.Row], int]:
    where = "tenant_id = ?"
    params: list[Any] = [tenant_id]
    if created_by is not None:
        where += " AND created_by = ?"
        params.append(created_by)
    with connect(db_path) as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM evaluations WHERE {where}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT id, tenant_id, created_by, created_at, updated_at, status, engine_version, data_version, eval_value FROM evaluations WHERE {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    return rows, int(total)


def set_evaluation_status(db_path: str | Path, ev_id: str, status: str) -> str:
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute("UPDATE evaluations SET status = ?, updated_at = ? WHERE id = ?", (status, now, ev_id))
        conn.commit()
    return now


def create_evaluation_atomic(
    db_path: str | Path,
    *,
    ev_id: str,
    tenant_id: str,
    created_by: str,
    status: str,
    engine_version: str,
    data_version: str,
    input_data: dict,
    result_data: dict,
    eval_value: str,
    request_id: str | None,
    idempotency_key: str | None,
    actor_role: str,
    audit_action: str = "evaluation.create",
    audit_detail: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """在同一事务内写入评估记录 + 审计，返回 (audit_id, entry_hash)。

    审计不可写（audit_fail 注入或真实故障）时抛 AuditUnavailable，事务回滚 →
    不会留下「有记录、无审计」的半条数据（AC-02 F07 的 fail-closed 契约）。
    """
    if faults.controller().hit("audit_fail"):
        raise AuditUnavailable()
    now = utc_now()
    detail_json = json.dumps(audit_detail or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO evaluations
               (id, tenant_id, created_by, created_at, updated_at, status, engine_version, data_version,
                input_json, result_json, eval_value, request_id, idempotency_key)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ev_id, tenant_id, created_by, now, now, status, engine_version, data_version,
                json.dumps(input_data, ensure_ascii=False), json.dumps(result_data, ensure_ascii=False),
                eval_value, request_id, idempotency_key,
            ),
        )
        audit_id, entry_hash = _append_audit_in_tx(
            conn, ts=now, request_id=request_id, tenant_id=tenant_id, actor_id=created_by,
            actor_role=actor_role, action=audit_action, resource_type="evaluation",
            resource_id=ev_id, outcome="success", detail_json=detail_json,
        )
        conn.commit()
    return audit_id, entry_hash


def confirm_evaluation_atomic(
    db_path: str | Path,
    *,
    ev_id: str,
    tenant_id: str,
    actor_id: str,
    actor_role: str,
    request_id: str | None,
) -> tuple[str, int, str]:
    """状态流转 + 审计同事务；返回 (updated_at, audit_id, entry_hash)。"""
    if faults.controller().hit("audit_fail"):
        raise AuditUnavailable()
    now = utc_now()
    detail_json = json.dumps({"from_status": "draft", "to_status": "confirmed"}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE evaluations SET status = ?, updated_at = ? WHERE id = ? AND status = 'draft'",
            ("confirmed", now, ev_id),
        )
        if cur.rowcount == 0:
            conn.rollback()
            raise sqlite3.IntegrityError("evaluation_not_draft")
        audit_id, entry_hash = _append_audit_in_tx(
            conn, ts=now, request_id=request_id, tenant_id=tenant_id, actor_id=actor_id,
            actor_role=actor_role, action="evaluation.confirm", resource_type="evaluation",
            resource_id=ev_id, outcome="success", detail_json=detail_json,
        )
        conn.commit()
    return now, audit_id, entry_hash


def list_audit_logs(db_path: str | Path, tenant_id: str, limit: int, offset: int) -> tuple[list[sqlite3.Row], int]:
    with connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM audit_log WHERE tenant_id = ?", (tenant_id,)).fetchone()["c"]
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE tenant_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (tenant_id, limit, offset),
        ).fetchall()
    return rows, int(total)


# --------------------------------------------------------------------------- #
# 幂等键
# --------------------------------------------------------------------------- #
def get_idempotency(db_path: str | Path, tenant_id: str, endpoint: str, key: str) -> sqlite3.Row | None:
    with connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM idempotency_keys WHERE tenant_id = ? AND endpoint = ? AND key = ?",
            (tenant_id, endpoint, key),
        ).fetchone()


def save_idempotency(
    db_path: str | Path, *, tenant_id: str, endpoint: str, key: str, request_hash: str,
    status_code: int, response: dict,
) -> None:
    if faults.controller().hit("idem_fail"):
        raise IdempotencyUnavailable()
    with connect(db_path) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO idempotency_keys
               (tenant_id, endpoint, key, request_hash, status_code, response_json, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (tenant_id, endpoint, key, request_hash, status_code, json.dumps(response, ensure_ascii=False), utc_now()),
        )
        conn.commit()

# --------------------------------------------------------------------------- #
# 安全告警
# --------------------------------------------------------------------------- #
def insert_alert(
    db_path: str | Path,
    *,
    ts: str,
    alert_type: str,
    severity: str,
    tenant_id: str | None,
    actor_id: str | None,
    actor_role: str | None,
    request_id: str | None,
    resource_type: str | None,
    resource_id: str | None,
    detail: dict[str, Any] | None = None,
) -> int:
    detail_json = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with connect(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO alert_log
               (ts, alert_type, severity, tenant_id, actor_id, actor_role, request_id, resource_type, resource_id, detail_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (ts, alert_type, severity, tenant_id, actor_id, actor_role, request_id, resource_type, resource_id, detail_json),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_alerts(db_path: str | Path, tenant_id: str, limit: int, offset: int) -> tuple[list[sqlite3.Row], int]:
    with connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM alert_log WHERE tenant_id = ?", (tenant_id,)).fetchone()["c"]
        rows = conn.execute(
            "SELECT * FROM alert_log WHERE tenant_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (tenant_id, limit, offset),
        ).fetchall()
    return rows, int(total)


def alert_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["detail"] = json.loads(d.pop("detail_json"))
    except (ValueError, TypeError):
        d["detail"] = {}
    return d
