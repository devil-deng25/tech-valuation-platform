"""P2 · PostgreSQL 适配层测试。

- 单元测试（始终运行）：SQL 方言翻译规则；
- 集成测试（设置 `VALUATION_TEST_PG_DSN` 时运行，如 `postgresql:///valuation_test`）：
  在真实 PostgreSQL 上走完整链路——黄金用例评估（原子写 + 审计链 + 幂等）、Agent 编排（成功 / 反思阻断）、
  权限隔离、参数发布双人复核、工具调用审计。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest
from app import db, pg
from app.main import create_app
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])
EXPECTED_EVAL = str(GOLDEN["cases"][0]["expected"]["eval_value"])

ANALYST = {"Authorization": "Bearer dev-analyst-token"}
REVIEWER = {"Authorization": "Bearer dev-reviewer-token"}
ADMIN = {"Authorization": "Bearer dev-admin-token"}
ADMIN2 = {"Authorization": "Bearer dev-admin2-token"}
APPROVER = {"Authorization": "Bearer dev-approver-token"}
AUDITOR = {"Authorization": "Bearer dev-auditor-token"}

PG_DSN = os.environ.get("VALUATION_TEST_PG_DSN", "").strip()
requires_pg = pytest.mark.skipif(not PG_DSN, reason="未设置 VALUATION_TEST_PG_DSN，跳过 PostgreSQL 集成测试")


# --------------------------------------------------------------------------- #
# 方言翻译（纯单元）
# --------------------------------------------------------------------------- #
def test_translate_sql_rules():
    s, or_ignore, ret = pg.translate_sql("PRAGMA journal_mode=WAL", has_params=False)
    assert s == "" and not or_ignore and not ret

    s, _, ret = pg.translate_sql("BEGIN IMMEDIATE", has_params=False)
    assert s == "BEGIN"

    s, or_ignore, ret = pg.translate_sql(
        "INSERT OR IGNORE INTO plan_snapshot (run_id, version, plan_json, source, created_at) VALUES (?,?,?,?,?)",
        has_params=True,
    )
    assert or_ignore is True and ret is False
    assert s.startswith("INSERT INTO plan_snapshot") and s.endswith("ON CONFLICT DO NOTHING")
    assert "%s" in s and "?" not in s

    s, or_ignore, ret = pg.translate_sql("INSERT INTO alert_log (tenant_id, msg) VALUES (?,?)", has_params=True)
    assert or_ignore is False and ret is True and "%s" in s

    # 有参数时字面 % 转义为 %%
    s, _, _ = pg.translate_sql("SELECT * FROM t WHERE name LIKE '%foo?' AND id = ?", has_params=True)
    assert "%%foo%s" in s

    # 无参数不转义
    s, _, _ = pg.translate_sql("SELECT '100%' AS p", has_params=False)
    assert s == "SELECT '100%' AS p"

    # DDL：自增主键
    s, _, _ = pg.translate_sql("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, x TEXT)", has_params=False)
    assert "BIGSERIAL PRIMARY KEY" in s and "AUTOINCREMENT" not in s

    assert pg.is_postgres("postgresql://u@h/db") and pg.is_postgres("postgres://h/db") and pg.is_postgres("postgresql+psycopg://h/db")
    assert not pg.is_postgres("/tmp/x.db") and not pg.is_postgres(Path("/tmp/x.db"))


# --------------------------------------------------------------------------- #
# PostgreSQL 集成
# --------------------------------------------------------------------------- #
@pytest.fixture()
def pg_app(tmp_path):
    if not PG_DSN:
        pytest.skip("未设置 VALUATION_TEST_PG_DSN")
    with db.connect(PG_DSN) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.commit()
    app = create_app(db_path=PG_DSN, checkpoint_path=str(tmp_path / "ckpt.sqlite"))
    with TestClient(app) as c:
        yield c


@requires_pg
def test_pg_direct_evaluation_and_audit_chain(pg_app):
    c = pg_app
    headers = {**ANALYST, "Idempotency-Key": "pg-idem-1"}
    r = c.post("/api/v1/evaluations", json={"input": SAMPLE}, headers=headers)
    assert r.status_code == 201, r.text
    ev = r.json()
    assert str(ev["eval_value"]) == EXPECTED_EVAL
    # 幂等回放：同键同参 → 同一条记录
    r2 = c.post("/api/v1/evaluations", json={"input": SAMPLE}, headers=headers)
    assert r2.status_code == 201 and r2.json()["id"] == ev["id"]
    assert r2.headers.get("X-Idempotent-Replay") == "true"
    listed = c.get("/api/v1/evaluations", headers=REVIEWER).json()
    assert listed["total"] == 1
    audit = c.get("/api/v1/audit-logs", headers=REVIEWER).json()
    assert audit["chain"]["valid"] is True and audit["total"] >= 1
    # 确认（草稿 → confirmed）走原子写 + 审计
    conf = c.post(f"/api/v1/evaluations/{ev['id']}/confirm", json={"comment": "ok"}, headers=REVIEWER)
    assert conf.status_code == 200, conf.text
    assert c.get("/api/v1/evaluations/" + ev["id"], headers=ANALYST).json()["status"] == "confirmed"


@requires_pg
def test_pg_agent_golden_and_blocked(pg_app):
    c = pg_app
    r = c.post("/api/v1/agent/runs", json={"input": SAMPLE}, headers=ANALYST)
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["status"] == "succeeded" and str(b["eval_value"]) == EXPECTED_EVAL and b["report_id"]
    dl = c.get(b["report_download_url"], headers=ANALYST)
    assert dl.status_code == 200 and len(dl.headers.get("X-Report-Sha256", "")) == 64
    v = c.get(f"/api/v1/agent/runs/{b['run_id']}", headers=ANALYST).json()
    assert len(v["detail"]["steps"]) >= 7 and isinstance(v["detail"]["reflections"], list)

    # 反思阻断路径（旧指数）
    stale = dict(SAMPLE, base_date="2026-12")
    b2 = c.post("/api/v1/agent/runs", json={"input": stale}, headers=ANALYST).json()
    assert b2["status"] == "blocked" and b2["report_id"] is None
    assert any(f["rule_id"] == "RF-L1-010-STALE" and f["severity"] == "high" for f in b2["findings"])
    v2 = c.get(f"/api/v1/agent/runs/{b2['run_id']}", headers=ANALYST).json()
    assert any(lg["rule_id"] == "RF-L1-010-STALE" for lg in v2["detail"]["reflections"])

    # 工具调用审计与权限
    assert c.get("/api/v1/tool-calls", headers=AUDITOR).status_code == 200
    assert c.get("/api/v1/tool-calls", headers=ANALYST).status_code == 403


@requires_pg
def test_pg_param_release_two_person_rule(pg_app):
    c = pg_app
    assert c.post("/api/v1/param-releases", json={"data_version": "params-2026.08.1"}, headers=ANALYST).status_code == 403
    r = c.post("/api/v1/param-releases", json={"data_version": "params-2026.08.1", "note": "pg"}, headers=ADMIN)
    assert r.status_code == 201 and r.json()["status"] == "draft"
    pid = r.json()["id"]
    assert c.post(f"/api/v1/param-releases/{pid}/approve", json={}, headers=ADMIN).status_code == 409  # 不能自批
    assert c.post(f"/api/v1/param-releases/{pid}/approve", json={}, headers=APPROVER).status_code == 403
    ok = c.post(f"/api/v1/param-releases/{pid}/approve", json={"note": "ok"}, headers=ADMIN2)
    assert ok.status_code == 200 and ok.json()["status"] == "effective"
    assert c.post(f"/api/v1/param-releases/{pid}/approve", json={}, headers=ADMIN2).status_code == 409