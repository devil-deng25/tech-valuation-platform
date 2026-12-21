"""AC-04 策略矩阵与安全告警测试：矩阵规模/唯一性、默认拒绝、状态维度、403/404 告警落库。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from app import policy
from app.main import create_app
from app.security import ROLE_PERMISSIONS
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE_INPUT = GOLDEN["cases"][0]["input"]


def hdr(token: str = "dev-analyst-token") -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def test_policy_matrix_size_uniqueness_and_coverage():
    m = policy.POLICY_MATRIX
    assert len(m) >= 30, "AC-04 要求权限矩阵不少于 30 条"
    # Phase 3：6 角色 × 27 权限 + 2 条状态维度拒绝规则 = 164；P1-8 新增 dead_letter:replay（6×28+2=170）
    assert len(m) == len(policy.ROLES) * len(policy.PERMISSION_SPECS) + 2 == 170
    keys = [(r.role, r.permission, r.resource, r.ownership, r.status) for r in m]
    assert len(keys) == len(set(keys)), "策略规则不能重复"
    # 每个角色 × 每项权限均有显式规则（allow 或 deny）
    for role in policy.ROLES:
        for perm, _, _ in policy.PERMISSION_SPECS:
            assert any(r.role == role and r.permission == perm for r in m), f"缺少规则 {role}/{perm}"
    # 状态维度规则存在（confirmed 明确拒绝复核）
    assert any(r.permission == "eval:review" and r.status == "confirmed" and r.effect == "deny" for r in m)


def test_policy_decisions_default_deny_and_status_dimension():
    assert policy.decide("analyst", "calc:run") is True
    assert policy.decide("viewer", "calc:run") is False
    assert policy.decide("analyst", "audit:read") is False
    assert policy.decide("reviewer", "audit:read") is True
    assert policy.decide("admin", "param:publish") is True
    assert policy.decide("reviewer", "param:publish") is False
    assert policy.decide("admin", "alert:read") is True
    assert policy.decide("analyst", "alert:read") is False

    # 状态维度：reviewer 可复核 draft，但 confirmed 明确拒绝；analyst 无复核权限
    assert policy.decide("reviewer", "eval:review", resource="evaluation", ownership="tenant", status="draft") is True
    assert policy.decide("reviewer", "eval:review", resource="evaluation", ownership="tenant", status="confirmed") is False
    assert policy.decide("analyst", "eval:review", resource="evaluation", ownership="tenant", status="draft") is False

    # 未知角色 / 未知权限 / 资源不匹配 → 默认拒绝
    assert policy.decide("hacker", "calc:run") is False
    assert policy.decide("admin", "unknown:perm") is False
    assert policy.decide("reviewer", "eval:review", resource="param", ownership="tenant", status="draft") is False

    # security.ROLE_PERMISSIONS 与矩阵派生结果一致
    for role in policy.ROLES:
        assert ROLE_PERMISSIONS[role] == policy.role_permissions(role)


def test_denied_calls_emit_alert_and_are_audited(client):
    # viewer 无 calc:run → 403
    r = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT, headers=hdr("dev-viewer-token"))
    assert r.status_code == 403

    # 越权拒绝已触发告警落库，reviewer 可查
    alerts = client.get("/api/v1/alerts", headers=hdr("dev-reviewer-token"))
    assert alerts.status_code == 200, alerts.text
    body = alerts.json()
    assert body["total"] >= 1
    a = body["items"][0]
    assert a["alert_type"] == "AUTHZ_DENIED"
    assert a["actor_id"] == "u_viewer" and a["actor_role"] == "viewer"
    assert a["detail"]["action"] == "calc.evaluation"
    assert a["detail"]["required_permission"] == "calc:run"

    # analyst 无 alert:read → 403（自身也会再触发一条告警）
    assert client.get("/api/v1/alerts", headers=hdr("dev-analyst-token")).status_code == 403
    # 审计链仍然完整
    audit = client.get("/api/v1/audit-logs", params={"limit": 200}, headers=hdr("dev-reviewer-token")).json()
    assert audit["chain"]["valid"] is True
    assert any(i["outcome"] == "denied" and i["actor_id"] == "u_viewer" for i in audit["items"])


def test_cross_tenant_404_and_owner_403_emit_alerts(client):
    r = client.post("/api/v1/evaluations", json={"input": SAMPLE_INPUT}, headers=hdr())
    assert r.status_code == 201
    ev_id = r.json()["id"]

    # 同租户非本人 → 403 AUTHZ_DENIED
    r = client.get(f"/api/v1/evaluations/{ev_id}", headers=hdr("dev-analyst2-token"))
    assert r.status_code == 403
    # 跨租户 → 404（不暴露存在）CROSS_TENANT_ACCESS，记到资源所属租户 t_demo
    r = client.get(f"/api/v1/evaluations/{ev_id}", headers=hdr("dev-other-tenant-token"))
    assert r.status_code == 404

    alerts = client.get("/api/v1/alerts", params={"limit": 100}, headers=hdr("dev-reviewer-token")).json()
    types = {(a["alert_type"], a["actor_id"], a["resource_id"]) for a in alerts["items"]}
    assert ("AUTHZ_DENIED", "u_analyst2", ev_id) in types
    assert ("CROSS_TENANT_ACCESS", "u_other", ev_id) in types
    cross = [a for a in alerts["items"] if a["alert_type"] == "CROSS_TENANT_ACCESS"][0]
    assert cross["severity"] == "high"
    assert cross["detail"]["actor_tenant"] == "t_other"
    assert cross["detail"]["resource_tenant"] == "t_demo"

    # 跨租户的越权者本身不能查看 t_demo 的告警（无 alert:read → 403）
    assert client.get("/api/v1/alerts", headers=hdr("dev-other-tenant-token")).status_code == 403


def test_security_headers(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert r.headers["Cache-Control"] == "no-store"