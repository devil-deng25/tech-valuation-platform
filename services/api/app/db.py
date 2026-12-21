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

from . import faults, pg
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

-- ---------------------------------------------------------------------------
-- Phase 3：Agent 编排 / 工具网关 / 反思 / 报告 / 补偿（规划文档 §8）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS agent_run (
    id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    user_role TEXT NOT NULL DEFAULT '',
    intent TEXT NOT NULL,
    status TEXT NOT NULL,
    plan_json TEXT NOT NULL DEFAULT '[]',
    plan_version INTEGER NOT NULL DEFAULT 1,
    current_seq INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    trace_id TEXT,
    input_json TEXT NOT NULL DEFAULT '{}',
    extraction_json TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    error_json TEXT,
    phase_ms_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    latency_ms REAL
);
CREATE INDEX IF NOT EXISTS idx_agent_run_org ON agent_run(org_id, started_at DESC);

CREATE TABLE IF NOT EXISTS agent_step (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    thought_summary TEXT,
    tool_name TEXT,
    args_json TEXT,
    args_hash TEXT,
    observation_json TEXT,
    status TEXT NOT NULL,
    latency_ms REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_step_run ON agent_step(run_id, id);

CREATE TABLE IF NOT EXISTS plan_snapshot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    plan_json TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (run_id, version)
);

CREATE TABLE IF NOT EXISTS tool_call_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    step_seq INTEGER,
    org_id TEXT,
    user_id TEXT,
    user_role TEXT,
    tool_name TEXT NOT NULL,
    args_hash TEXT,
    args_safe_json TEXT,
    policy_decision TEXT NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    latency_ms REAL,
    trace_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_call_org ON tool_call_log(org_id, id DESC);

CREATE TABLE IF NOT EXISTS reflection_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    round INTEGER NOT NULL,
    source TEXT NOT NULL,
    rule_id TEXT,
    severity TEXT NOT NULL,
    issue TEXT NOT NULL,
    evidence_json TEXT,
    action TEXT,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reflection_run ON reflection_log(run_id, id);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dead_letter (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL,
    replayed_at TEXT,
    replay_count INTEGER NOT NULL DEFAULT 0,
    last_replay_error TEXT
);

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    ev_id TEXT,
    run_id TEXT,
    tenant_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    status TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT 'html',
    template_version TEXT NOT NULL DEFAULT 'report-v1',
    content TEXT,
    sha256 TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS param_releases (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    data_version TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    payload_json TEXT NOT NULL DEFAULT '{}',
    note TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    approved_by TEXT,
    approved_role TEXT,
    approved_at TEXT,
    effective_from TEXT,
    effective_until TEXT,
    report_json TEXT NOT NULL DEFAULT '{}',
    candidate_path TEXT,
    revoked_by TEXT,
    revoked_at TEXT,
    revoke_reason TEXT
);
"""

# 旧库平滑迁移（SQLite / PostgreSQL 通用追加列）：表名 → ((列名, 列定义), ...)
_SCHEMA_MIGRATIONS: dict[str, tuple[tuple[str, str], ...]] = {
    # P1-6 参数发布闭环
    "param_releases": (
        ("effective_from", "TEXT"),
        ("effective_until", "TEXT"),
        ("report_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("candidate_path", "TEXT"),
        ("revoked_by", "TEXT"),
        ("revoked_at", "TEXT"),
        ("revoke_reason", "TEXT"),
    ),
    # P1-8 死信重放
    "dead_letter": (
        ("replayed_at", "TEXT"),
        ("replay_count", "INTEGER NOT NULL DEFAULT 0"),
        ("last_replay_error", "TEXT"),
    ),
}


def _migrate_schema(conn: Any, *, is_pg: bool = False) -> None:
    for table, specs in _SCHEMA_MIGRATIONS.items():
        if is_pg:
            rows = conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ?", (table,)
            ).fetchall()
            existing = {r["column_name"] for r in rows}
        else:
            rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
            existing = {r["name"] for r in rows}
        for col, ddl in specs:
            if col not in existing:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                except Exception:  # noqa: BLE001 - 并发迁移时忽略重复列错误
                    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect(db_path: str | Path) -> Iterator[Any]:
    """连接上下文：`postgresql://` 开头走 PostgreSQL 适配层（pg.py），其余走单文件 SQLite。"""
    # 故障注入：模拟写锁超时 / 磁盘 IO 错误（默认关闭）
    fc = faults.controller()
    if fc.hit("db_locked"):
        raise sqlite3.OperationalError("database is locked (fault-injected)")
    if fc.hit("db_io"):
        raise sqlite3.OperationalError("disk I/O error (fault-injected)")
    if pg.is_postgres(db_path):
        with pg.connect(str(db_path)) as pg_conn:
            yield pg_conn
        return
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_path: str | Path) -> None:
    if pg.is_postgres(db_path):
        with connect(db_path) as conn:
            conn.executescript(SCHEMA)
            _migrate_schema(conn, is_pg=True)
            conn.commit()
        return
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _migrate_schema(conn, is_pg=False)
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


def list_alerts(
    db_path: str | Path, tenant_id: str, limit: int, offset: int, *, include_global: bool = False,
) -> tuple[list[sqlite3.Row], int]:
    """按租户查询告警；include_global=True 时同时返回系统级告警（tenant_id IS NULL，如 OUTBOX_BACKLOG）。"""
    where = "(tenant_id = ? OR tenant_id IS NULL)" if include_global else "tenant_id = ?"
    with connect(db_path) as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM alert_log WHERE {where}", (tenant_id,)).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM alert_log WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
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


# --------------------------------------------------------------------------- #
# Phase 3：Agent run / step / plan / tool_call / reflection / outbox / report
# --------------------------------------------------------------------------- #
def _json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def insert_agent_run(
    db_path: str | Path,
    *,
    run_id: str,
    org_id: str,
    user_id: str,
    user_role: str,
    intent: str,
    status: str,
    input_data: dict[str, Any],
    extraction: dict[str, Any] | None = None,
    trace_id: str | None = None,
) -> None:
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute(
            """INSERT INTO agent_run
               (id, org_id, user_id, user_role, intent, status, input_json, extraction_json, trace_id, started_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, org_id, user_id, user_role, intent, status,
                json.dumps(input_data, ensure_ascii=False),
                json.dumps(extraction, ensure_ascii=False) if extraction is not None else None,
                trace_id, now,
            ),
        )
        conn.commit()


def update_agent_run(db_path: str | Path, run_id: str, **fields: Any) -> None:
    """按白名单字段更新 agent_run；dict/list 自动 JSON 序列化。"""
    allowed = {
        "status", "plan_json", "plan_version", "current_seq", "tokens_used", "result_json",
        "error_json", "phase_ms_json", "finished_at", "latency_ms",
    }
    sets: list[str] = []
    params: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            raise ValueError(f"cannot update agent_run.{k}")
        if k in ("plan_json", "result_json", "error_json", "phase_ms_json") and not isinstance(v, str):
            v = json.dumps(v, ensure_ascii=False)
        sets.append(f"{k} = ?")
        params.append(v)
    if not sets:
        return
    params.append(run_id)
    with connect(db_path) as conn:
        conn.execute(f"UPDATE agent_run SET {', '.join(sets)} WHERE id = ?", params)
        conn.commit()


def finish_agent_run(db_path: str | Path, run_id: str, *, status: str, result: dict | None = None, error: dict | None = None) -> None:
    now = utc_now()
    with connect(db_path) as conn:
        row = conn.execute("SELECT started_at FROM agent_run WHERE id = ?", (run_id,)).fetchone()
        latency_ms = None
        if row is not None and row["started_at"]:
            try:
                started = datetime.fromisoformat(row["started_at"])
                latency_ms = round((datetime.now(timezone.utc) - started).total_seconds() * 1000, 3)
            except ValueError:
                latency_ms = None
        conn.execute(
            "UPDATE agent_run SET status = ?, result_json = COALESCE(?, result_json), error_json = ?, finished_at = ?, latency_ms = ? WHERE id = ?",
            (
                status,
                json.dumps(result, ensure_ascii=False) if result is not None else None,
                json.dumps(error, ensure_ascii=False) if error is not None else None,
                now, latency_ms, run_id,
            ),
        )
        conn.commit()


def get_agent_run(db_path: str | Path, run_id: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM agent_run WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["plan"] = _json_loads(d.pop("plan_json", None), [])
    d["input"] = _json_loads(d.pop("input_json", None), {})
    d["extraction"] = _json_loads(d.pop("extraction_json", None), None)
    d["result"] = _json_loads(d.pop("result_json", None), {})
    d["error"] = _json_loads(d.pop("error_json", None), None)
    d["phase_ms"] = _json_loads(d.pop("phase_ms_json", None), {})
    d.pop("input_json", None)
    return d


def list_agent_runs(db_path: str | Path, org_id: str, user_id: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
    where = "org_id = ?"
    params: list[Any] = [org_id]
    if user_id is not None:
        where += " AND user_id = ?"
        params.append(user_id)
    with connect(db_path) as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM agent_run WHERE {where}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT id, org_id, user_id, user_role, intent, status, plan_version, current_seq, started_at, finished_at, latency_ms, result_json FROM agent_run WHERE {where} ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        res = _json_loads(d.pop("result_json", None), {})
        d["eval_value"] = (res or {}).get("eval_value")
        d["ev_id"] = (res or {}).get("ev_id")
        out.append(d)
    return out, int(total)


def insert_agent_step(
    db_path: str | Path,
    *,
    run_id: str,
    seq: int,
    kind: str,
    status: str,
    thought_summary: str | None = None,
    tool_name: str | None = None,
    args: dict[str, Any] | None = None,
    args_hash: str | None = None,
    observation: dict[str, Any] | None = None,
    latency_ms: float | None = None,
) -> int:
    with connect(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO agent_step
               (run_id, seq, kind, thought_summary, tool_name, args_json, args_hash, observation_json, status, latency_ms, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, seq, kind, thought_summary, tool_name,
                json.dumps(args, ensure_ascii=False) if args is not None else None,
                args_hash,
                json.dumps(observation, ensure_ascii=False) if observation is not None else None,
                status, latency_ms, utc_now(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_agent_steps(db_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM agent_step WHERE run_id = ? ORDER BY id ASC", (run_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["args"] = _json_loads(d.pop("args_json", None), None)
        d["observation"] = _json_loads(d.pop("observation_json", None), None)
        out.append(d)
    return out


def insert_plan_snapshot(db_path: str | Path, *, run_id: str, version: int, plan: list[dict], source: str) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO plan_snapshot (run_id, version, plan_json, source, created_at) VALUES (?,?,?,?,?)",
            (run_id, version, json.dumps(plan, ensure_ascii=False), source, utc_now()),
        )
        conn.commit()


def list_plan_snapshots(db_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM plan_snapshot WHERE run_id = ? ORDER BY version ASC", (run_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["plan"] = _json_loads(d.pop("plan_json", None), [])
        out.append(d)
    return out


def insert_tool_call(
    db_path: str | Path,
    *,
    run_id: str | None,
    step_seq: int | None,
    org_id: str | None,
    user_id: str | None,
    user_role: str | None,
    tool_name: str,
    args_hash: str | None,
    args_safe: dict[str, Any] | None,
    policy_decision: str,
    status: str,
    error_code: str | None,
    latency_ms: float,
    trace_id: str | None,
) -> int:
    with connect(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO tool_call_log
               (run_id, step_seq, org_id, user_id, user_role, tool_name, args_hash, args_safe_json, policy_decision, status, error_code, latency_ms, trace_id, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, step_seq, org_id, user_id, user_role, tool_name, args_hash,
                json.dumps(args_safe or {}, ensure_ascii=False), policy_decision, status,
                error_code, latency_ms, trace_id, utc_now(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_tool_calls(db_path: str | Path, org_id: str, limit: int, offset: int, run_id: str | None = None) -> tuple[list[dict[str, Any]], int]:
    where = "org_id = ?"
    params: list[Any] = [org_id]
    if run_id:
        where += " AND run_id = ?"
        params.append(run_id)
    with connect(db_path) as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM tool_call_log WHERE {where}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM tool_call_log WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["args_safe"] = _json_loads(d.pop("args_safe_json", None), {})
        out.append(d)
    return out, int(total)


def insert_reflection(
    db_path: str | Path,
    *,
    run_id: str,
    round_no: int,
    source: str,
    rule_id: str | None,
    severity: str,
    issue: str,
    evidence: dict[str, Any] | None,
    action: str | None,
    resolved: bool = False,
) -> int:
    with connect(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO reflection_log (run_id, round, source, rule_id, severity, issue, evidence_json, action, resolved, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, round_no, source, rule_id, severity, issue,
                json.dumps(evidence or {}, ensure_ascii=False), action, 1 if resolved else 0, utc_now(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_reflections(db_path: str | Path, run_id: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM reflection_log WHERE run_id = ? ORDER BY id ASC", (run_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["evidence"] = _json_loads(d.pop("evidence_json", None), {})
        d["resolved"] = bool(d.get("resolved"))
        out.append(d)
    return out


def insert_outbox(db_path: str | Path, task_type: str, payload: dict[str, Any]) -> int:
    now = utc_now()
    with connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO outbox (task_type, payload_json, status, attempts, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (task_type, json.dumps(payload, ensure_ascii=False), "pending", 0, now, now),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_outbox(db_path: str | Path, status: str | None = None) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        if status:
            rows = conn.execute("SELECT * FROM outbox WHERE status = ? ORDER BY id ASC", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM outbox ORDER BY id ASC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = _json_loads(d.pop("payload_json", None), {})
        out.append(d)
    return out


def mark_outbox(db_path: str | Path, outbox_id: int, *, status: str, last_error: str | None = None) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE outbox SET status = ?, attempts = attempts + 1, last_error = ?, updated_at = ? WHERE id = ?",
            (status, last_error, utc_now(), outbox_id),
        )
        conn.commit()


def insert_dead_letter(db_path: str | Path, *, source: str, payload: dict[str, Any], error: str) -> int:
    with connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO dead_letter (source, payload_json, error, created_at) VALUES (?,?,?,?)",
            (source, json.dumps(payload, ensure_ascii=False), error, utc_now()),
        )
        conn.commit()
        return int(cur.lastrowid)


def _dead_letter_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = _json_loads(d.pop("payload_json", None), {})
    return d


def get_dead_letter(db_path: str | Path, dead_letter_id: int) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM dead_letter WHERE id = ?", (dead_letter_id,)).fetchone()
    return _dead_letter_dict(row) if row is not None else None


def mark_dead_letter_replayed(db_path: str | Path, dead_letter_id: int, *, replayed: bool, error: str | None = None) -> None:
    """记录死信重放结果：成功置 replayed_at 并累加 replay_count；失败仅记录 last_replay_error。"""
    now = utc_now() if replayed else None
    with connect(db_path) as conn:
        if replayed:
            conn.execute(
                "UPDATE dead_letter SET replayed_at = ?, replay_count = replay_count + 1, last_replay_error = NULL WHERE id = ?",
                (now, dead_letter_id),
            )
        else:
            conn.execute(
                "UPDATE dead_letter SET last_replay_error = ? WHERE id = ?",
                ((error or "")[:500], dead_letter_id),
            )
        conn.commit()


def list_dead_letters(db_path: str | Path) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM dead_letter ORDER BY id ASC").fetchall()
    out = []
    for r in rows:
        out.append(_dead_letter_dict(r))
    return out


def insert_report(
    db_path: str | Path,
    *,
    report_id: str,
    ev_id: str | None,
    run_id: str | None,
    tenant_id: str,
    created_by: str,
    status: str,
    content: str | None = None,
    sha256: str | None = None,
    error: str | None = None,
    template_version: str = "report-v1",
) -> None:
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute(
            """INSERT INTO reports (id, ev_id, run_id, tenant_id, created_by, status, format, template_version, content, sha256, error, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (report_id, ev_id, run_id, tenant_id, created_by, status, "html", template_version, content, sha256, error, now, now),
        )
        conn.commit()


def update_report(db_path: str | Path, report_id: str, **fields: Any) -> None:
    allowed = {"status", "content", "sha256", "error"}
    sets, params = [], []
    for k, v in fields.items():
        if k not in allowed:
            raise ValueError(f"cannot update reports.{k}")
        sets.append(f"{k} = ?")
        params.append(v)
    if not sets:
        return
    sets.append("updated_at = ?")
    params.append(utc_now())
    params.append(report_id)
    with connect(db_path) as conn:
        conn.execute(f"UPDATE reports SET {', '.join(sets)} WHERE id = ?", params)
        conn.commit()


def get_report(db_path: str | Path, report_id: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    return dict(row) if row is not None else None


# --------------------------------------------------------------------------- #
# 参数发布审批流（Phase 2）：草稿 → 双人复核 → 生效
# --------------------------------------------------------------------------- #
def insert_param_release(
    db_path: str | Path, *, release_id: str, tenant_id: str, data_version: str, payload: dict[str, Any],
    note: str, created_by: str, effective_from: str | None = None, effective_until: str | None = None,
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO param_releases (id, tenant_id, data_version, status, payload_json, note, created_by, created_at, effective_from, effective_until) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (release_id, tenant_id, data_version, "draft", json.dumps(payload, ensure_ascii=False), note, created_by,
             utc_now(), effective_from, effective_until),
        )
        conn.commit()


def _param_release_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = _json_loads(d.pop("payload_json", None), {})
    d["report"] = _json_loads(d.pop("report_json", None), {})
    return d


def get_param_release(db_path: str | Path, release_id: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM param_releases WHERE id = ?", (release_id,)).fetchone()
    return _param_release_dict(row) if row is not None else None


def list_param_releases(db_path: str | Path, tenant_id: str, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    with connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM param_releases WHERE tenant_id = ?", (tenant_id,)).fetchone()["c"]
        rows = conn.execute(
            "SELECT * FROM param_releases WHERE tenant_id = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (tenant_id, limit, offset),
        ).fetchall()
    return [_param_release_dict(r) for r in rows], int(total)


def approve_param_release(db_path: str | Path, release_id: str, *, approver_id: str, approver_role: str) -> str:
    """第二人复核：草稿需由与创建人不同的审批人批准后生效。返回新状态；不满足条件抛 sqlite3.IntegrityError。"""
    now = utc_now()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM param_releases WHERE id = ?", (release_id,)).fetchone()
        if row is None or row["status"] != "draft":
            conn.rollback()
            raise sqlite3.IntegrityError("release_not_draft")
        if row["created_by"] == approver_id:
            conn.rollback()
            raise sqlite3.IntegrityError("self_approval_forbidden")
        conn.execute(
            "UPDATE param_releases SET status = 'effective', approved_by = ?, approved_role = ?, approved_at = ? WHERE id = ?",
            (approver_id, approver_role, now, release_id),
        )
        conn.commit()
    return "effective"


def update_param_release_result(
    db_path: str | Path, release_id: str, *, status: str, report: dict[str, Any], candidate_path: str | None = None,
) -> None:
    """回写发布门禁结果（effective / gate_failed）与候选报告。"""
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE param_releases SET status = ?, report_json = ?, candidate_path = COALESCE(?, candidate_path) WHERE id = ?",
            (status, json.dumps(report, ensure_ascii=False), candidate_path, release_id),
        )
        conn.commit()


def revoke_param_release(
    db_path: str | Path, release_id: str, *, revoked_by: str, reason: str = "",
) -> str:
    """撤回已生效参数发布单：仅 effective 可撤回 → revoked。不可撤回抛 sqlite3.IntegrityError。"""
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM param_releases WHERE id = ?", (release_id,)).fetchone()
        if row is None or row["status"] != "effective":
            conn.rollback()
            raise sqlite3.IntegrityError("release_not_effective")
        conn.execute(
            "UPDATE param_releases SET status = 'revoked', revoked_by = ?, revoked_at = ?, revoke_reason = ? WHERE id = ?",
            (revoked_by, utc_now(), (reason or "")[:500], release_id),
        )
        conn.commit()
    return "revoked"


def expire_param_releases(db_path: str | Path, *, as_of_month: str | None = None) -> int:
    """把已过生效窗口（effective_until < 当前月）的 effective 发布单置为 expired；返回数量。"""
    if as_of_month is None:
        as_of_month = datetime.now(timezone.utc).strftime("%Y-%m")
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id FROM param_releases WHERE status = 'effective' AND effective_until IS NOT NULL AND effective_until < ?",
            (as_of_month,),
        ).fetchall()
        for r in rows:
            conn.execute("UPDATE param_releases SET status = 'expired' WHERE id = ?", (r["id"],))
        conn.commit()
    return len(rows)


def get_active_param_release(db_path: str | Path, tenant_id: str, *, month: str | None = None) -> dict[str, Any] | None:
    """返回指定月份（默认当前 UTC 月）处于生效窗口内、最新批准的 effective 发布单。"""
    m = month or datetime.now(timezone.utc).strftime("%Y-%m")
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM param_releases WHERE tenant_id = ? AND status = 'effective' ORDER BY approved_at DESC, id DESC",
            (tenant_id,),
        ).fetchall()
    for r in rows:
        d = _param_release_dict(r)
        ef, un = d.get("effective_from"), d.get("effective_until")
        if (not ef or ef <= m) and (not un or m <= un):
            return d
    return None


def reject_param_release(db_path: str | Path, release_id: str, *, approver_id: str, approver_role: str, note: str | None = None) -> str:
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM param_releases WHERE id = ?", (release_id,)).fetchone()
        if row is None or row["status"] != "draft":
            conn.rollback()
            raise sqlite3.IntegrityError("release_not_draft")
        conn.execute(
            "UPDATE param_releases SET status = 'rejected', approved_by = ?, approved_role = ?, approved_at = ?, note = COALESCE(?, note) WHERE id = ?",
            (approver_id, approver_role, utc_now(), note, release_id),
        )
        conn.commit()
    return "rejected"
