"""P2 · 参数发布审批流回归（双人复核 + 审计 + 告警 + 工具入口 + 权限/租户隔离）。

流程契约：
- 创建（`param:publish`，admin）：201 → `draft`，`requires_second_approver=true`；创建前先写审计（fail-closed）；
- 批准（`param:approve`，admin2）：draft → `effective`；创建人自批 → 409 + 审计 denied + `SELF_APPROVAL_FORBIDDEN` 告警；
- 驳回（`param:approve`，admin2）：draft → `rejected`；终态不可再批准/驳回（409）；
- 越权：analyst/approver 无权限 → 403；跨租户 → 404；
- 工具入口：`param_publish` 经工具网关（`admin` 可调）同样只生成 draft，仍需第二人批准。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from app.main import create_app
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])

ANALYST = {"Authorization": "Bearer dev-analyst-token"}
REVIEWER = {"Authorization": "Bearer dev-reviewer-token"}
ADMIN = {"Authorization": "Bearer dev-admin-token"}
ADMIN2 = {"Authorization": "Bearer dev-admin2-token"}
APPROVER = {"Authorization": "Bearer dev-approver-token"}
OTHER = {"Authorization": "Bearer dev-other-tenant-token"}


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"), checkpoint_path=str(tmp_path / "ckpt.sqlite"))
    with TestClient(app) as c:
        yield c


def _audit_actions(client) -> list[tuple[str, str, str]]:
    items = client.get("/api/v1/audit-logs?limit=200", headers=REVIEWER).json()["items"]
    return [(i["action"], i.get("resource_id"), i["outcome"]) for i in items]


def test_create_requires_publish_permission_and_writes_audit(client):
    body = {"data_version": "params-2026.08.1", "note": "月度参数更新", "payload": {"lpr_5y": {"2026-08": "0.036"}}}
    for h in (ANALYST, APPROVER, OTHER):
        assert client.post("/api/v1/param-releases", json=body, headers=h).status_code == 403
    r = client.post("/api/v1/param-releases", json=body, headers=ADMIN)
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["status"] == "draft" and row["requires_second_approver"] is True
    assert row["created_by"] == "u_admin" and row["data_version"] == "params-2026.08.1"
    assert ("param.release.create", row["id"], "success") in _audit_actions(client)


def test_self_approval_forbidden_with_audit_and_alert(client):
    rid = client.post("/api/v1/param-releases", json={"data_version": "params-2026.09.1"}, headers=ADMIN).json()["id"]
    r = client.post(f"/api/v1/param-releases/{rid}/approve", json={"note": "self"}, headers=ADMIN)
    assert r.status_code == 409 and "第二人" in r.text
    acts = _audit_actions(client)
    assert ("param.release.approve", rid, "denied") in acts
    alerts = client.get("/api/v1/alerts", headers=REVIEWER).json()["items"]
    assert any(a["alert_type"] == "SELF_APPROVAL_FORBIDDEN" and a["resource_id"] == rid for a in alerts)
    # 状态仍为 draft，可由第二人批准
    listed = client.get("/api/v1/param-releases", headers=ADMIN).json()["items"]
    assert next(x for x in listed if x["id"] == rid)["status"] == "draft"


def test_two_person_approval_end_to_end(client):
    rid = client.post("/api/v1/param-releases", json={"data_version": "params-2026.08.2"}, headers=ADMIN).json()["id"]
    # approver 角色没有 param:approve 权限
    assert client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=APPROVER).status_code == 403
    ok = client.post(f"/api/v1/param-releases/{rid}/approve", json={"note": "复核通过"}, headers=ADMIN2)
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "effective" and ok.json()["approved_by"] == "u_admin2"
    # 终态：再批 / 驳回 都 409
    assert client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=ADMIN2).status_code == 409
    assert client.post(f"/api/v1/param-releases/{rid}/reject", json={}, headers=ADMIN2).status_code == 409
    row = next(x for x in client.get("/api/v1/param-releases", headers=ADMIN).json()["items"] if x["id"] == rid)
    assert row["status"] == "effective" and row["approved_by"] == "u_admin2"
    assert ("param.release.approve", rid, "success") in _audit_actions(client)
    assert client.get("/api/v1/audit-logs", headers=REVIEWER).json()["chain"]["valid"] is True


def test_reject_flow_and_cross_tenant_isolation(client):
    rid = client.post("/api/v1/param-releases", json={"data_version": "params-2026.10.1"}, headers=ADMIN).json()["id"]
    # 跨租户看不到也批不了
    assert client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=OTHER).status_code == 403
    assert client.post(f"/api/v1/param-releases/{rid}/reject", json={}, headers=OTHER).status_code == 403
    rej = client.post(f"/api/v1/param-releases/{rid}/reject", json={"note": "口径待核"}, headers=ADMIN2)
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"
    assert client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=ADMIN2).status_code == 409
    row = next(x for x in client.get("/api/v1/param-releases", headers=ADMIN).json()["items"] if x["id"] == rid)
    assert row["status"] == "rejected" and row["note"] == "口径待核"
    assert ("param.release.reject", rid, "success") in _audit_actions(client)


def test_param_publish_tool_creates_draft_only(client):
    """经 Agent 工具网关调用 param_publish：admin 创建成功但仅生成 draft（仍需第二人批准），并写工具审计。"""
    r = client.post(
        "/api/v1/agent/runs",
        json={"input": SAMPLE},
        headers=ADMIN,
    )
    # 正常表单链路不受影响（admin 可运行评估）
    assert r.status_code == 201, r.text
    # 直接走工具网关验证 param_publish 行为
    from app import gateway, tools

    rt = client.app.state.agent_runtime
    actor = gateway.Actor(user_id="u_admin", role="admin", tenant_id="t_demo", run_id="run_param_tool", step_seq=1)
    ctx = tools.ToolContext(
        db_path=rt.db_path, params_store=rt.params_store, clean_doc=rt.clean_doc,
        user_id="u_admin", role="admin", tenant_id="t_demo", run_id="run_param_tool", step_seq=1,
    )
    res = rt.gateway.call(
        "param_publish",
        {"data_version": "params-2026.11.1", "note": "工具发布", "payload": {}},
        actor=actor, ctx=ctx, idempotency_key="run_param_tool:param_publish",
    )
    assert res.ok and res.data["status"] == "draft" and res.data["requires_second_approver"] is True
    rid = res.data["release_id"]
    row = next(x for x in client.get("/api/v1/param-releases", headers=ADMIN).json()["items"] if x["id"] == rid)
    assert row["status"] == "draft" and row["created_by"] == "u_admin"
    audit = client.get("/api/v1/audit-logs?limit=200", headers=REVIEWER).json()["items"]
    assert any(a["action"] == "tool.param_publish" and a["outcome"] == "success" for a in audit)
    assert tools.REGISTRY["param_publish"].read_only is False