"""P1-6 · 参数发布闭环回归：候选生成 → DQ 严格门禁 → 黄金用例重生成/对齐 → 差异报告 → 撤回/窗口。

契约：
- 批准（双人复核）后自动执行发布门禁：DQ 存在未豁免 high → `gate_failed`；否则 67/67 黄金用例引擎对齐 → `effective`；
- 候选参数与完整报告落盘 `var/param_candidates/{release_id}/`（不覆盖线上参数文件），响应与详情接口可查 `gate`/`report`；
- 合法覆盖（如 price_index 2026-07）通过门禁，且差异报告列出受影响的黄金用例（基线值 → 候选值 → 差值）；
- 撤回：仅 effective 可撤回（→ revoked，写审计），其余状态 409；无权限 403；跨租户 404；
- 生效窗口：`effective_from/effective_until` 闭区间；过期发布单在列表/生效查询时自动置为 `expired`；
- ETL 集成：`scripts/param_release_check.py` 对当前参数文件跑同一门禁（DQ + 黄金重生成 + 差异报告），退出码 0。
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from app.main import create_app
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])

ANALYST = {"Authorization": "Bearer dev-analyst-token"}
REVIEWER = {"Authorization": "Bearer dev-reviewer-token"}
ADMIN = {"Authorization": "Bearer dev-admin-token"}
ADMIN2 = {"Authorization": "Bearer dev-admin2-token"}
OTHER = {"Authorization": "Bearer dev-other-tenant-token"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    cand_dir = tmp_path / "param_candidates"
    monkeypatch.setenv("VALUATION_PARAM_CANDIDATE_DIR", str(cand_dir))
    app = create_app(db_path=str(tmp_path / "test.db"), checkpoint_path=str(tmp_path / "ckpt.sqlite"))
    app.state.candidate_dir = cand_dir
    with TestClient(app) as c:
        yield c


def _create(client, body, headers=ADMIN):
    return client.post("/api/v1/param-releases", json=body, headers=headers)


def _audit(client):
    return [(i["action"], i.get("resource_id"), i["outcome"]) for i in client.get("/api/v1/audit-logs?limit=200", headers=REVIEWER).json()["items"]]


def test_create_validates_effective_window(client):
    ok = _create(client, {"data_version": "params-2026.08.1", "effective_from": "2026-08", "effective_until": "2026-12"})
    assert ok.status_code == 201, ok.text
    row = ok.json()
    assert row["effective_from"] == "2026-08" and row["effective_until"] == "2026-12" and row["status"] == "draft"
    bad_order = _create(client, {"data_version": "params-2026.08.2", "effective_from": "2026-09", "effective_until": "2026-08"})
    assert bad_order.status_code == 422
    bad_fmt = _create(client, {"data_version": "params-2026.08.3", "effective_from": "2026/09"})
    assert bad_fmt.status_code == 422


def test_approve_runs_pipeline_passes_with_diff_report(client):
    body = {
        "data_version": "params-2026.07.3",
        "note": "调整 2026-07 价格指数（演示发布闭环）",
        "payload": {"overrides": {"price_index": {"2026-07": "101.5"}}},
        "effective_from": "2026-07",
        "effective_until": "2027-06",
    }
    rid = _create(client, body).json()["id"]
    r = client.post(f"/api/v1/param-releases/{rid}/approve", json={"note": "复核通过"}, headers=ADMIN2)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "effective" and out["approved_by"] == "u_admin2"
    gate = out["gate"]
    assert gate["passed"] is True and gate["dq"]["passed"] is True and gate["golden"]["passed"] is True
    assert gate["golden"]["aligned"] == gate["golden"]["total"] == 67
    assert gate["golden"]["changed_vs_baseline_count"] > 0, "覆盖 2026-07 价格指数后应至少影响 1 条黄金用例"
    diff_rows = gate["golden"]["changed_vs_baseline"]
    assert diff_rows and {"id", "baseline", "candidate", "delta"} <= set(diff_rows[0])
    # 候选文件与完整报告落盘，不覆盖线上参数文件
    cand_path = Path(client.app.state.candidate_dir) / rid / "params_candidate.json"
    assert cand_path.exists()
    cand = json.loads(cand_path.read_text(encoding="utf-8"))
    assert cand["data_version"] == "params-2026.07.3" and cand["params"]["price_index"]["2026-07"] == "101.5"
    assert cand["source"]["candidate_of"] == "params-2026.07.2"
    live = json.loads((ROOT / "data" / "clean" / "params_clean.json").read_text(encoding="utf-8"))
    assert live["data_version"] == "params-2026.07.2"
    report_path = Path(client.app.state.candidate_dir) / rid / "release_report.json"
    assert report_path.exists() and json.loads(report_path.read_text(encoding="utf-8"))["passed"] is True
    # 详情接口返回持久化的报告
    detail = client.get(f"/api/v1/param-releases/{rid}", headers=ADMIN).json()
    assert detail["status"] == "effective" and detail["report"]["passed"] is True
    assert detail["candidate_path"].endswith(f"{rid}/params_candidate.json")
    # 审计：批准 + 门禁通过
    acts = _audit(client)
    assert ("param.release.approve", rid, "success") in acts
    assert ("param.release.gate", rid, "success") in acts
    assert client.get("/api/v1/audit-logs", headers=REVIEWER).json()["chain"]["valid"] is True
    # 生效窗口查询命中
    active = client.get("/api/v1/param-releases/active?month=2026-08", headers=ADMIN).json()
    assert active["item"] and active["item"]["id"] == rid
    future = client.get("/api/v1/param-releases/active?month=2027-07", headers=ADMIN).json()
    assert future["item"] is None


def test_gate_failed_on_dq_high_and_alert(client):
    body = {"data_version": "params-2026.07.4", "payload": {"overrides": {"lpr_5y": {"2026-07": "0.09"}}}}
    rid = _create(client, body).json()["id"]
    r = client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=ADMIN2)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "gate_failed" and out["gate"]["passed"] is False
    assert out["gate"]["dq"]["passed"] is False and out["gate"]["dq"]["high_unwaived_issues"] >= 1
    assert out["gate"]["golden"]["passed"] is True  # 黄金仍完成对齐，只是门禁整体不通过
    assert ("param.release.gate", rid, "failure") in _audit(client)
    alerts = client.get("/api/v1/alerts", headers=REVIEWER).json()["items"]
    assert any(a["alert_type"] == "PARAM_RELEASE_GATE_FAILED" and a["resource_id"] == rid for a in alerts)
    # gate_failed 不可撤回 / 不可再次批准
    assert client.post(f"/api/v1/param-releases/{rid}/revoke", json={}, headers=ADMIN2).status_code == 409
    assert client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=ADMIN2).status_code == 409


def test_gate_failed_on_invalid_override_payload(client):
    rid = _create(client, {"data_version": "params-x", "payload": {"overrides": {"no_such_dataset": {"2026-07": "1"}}}}).json()["id"]
    out = client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=ADMIN2).json()
    assert out["status"] == "gate_failed" and out["gate"]["error"]["code"] == "E6015"
    row = client.get(f"/api/v1/param-releases/{rid}", headers=ADMIN).json()
    assert row["status"] == "gate_failed" and row["report"]["error"]["code"] == "E6015"


def test_revoke_effective_release_and_permissions(client):
    rid = _create(client, {"data_version": "params-2026.07.5"}).json()["id"]
    out = client.post(f"/api/v1/param-releases/{rid}/approve", json={}, headers=ADMIN2).json()
    assert out["status"] == "effective" and out["gate"]["golden"]["changed_vs_baseline_count"] == 0
    # 越权 / 跨租户
    assert client.post(f"/api/v1/param-releases/{rid}/revoke", json={}, headers=ANALYST).status_code == 403
    assert client.post(f"/api/v1/param-releases/{rid}/revoke", json={}, headers=OTHER).status_code == 403
    assert client.get(f"/api/v1/param-releases/{rid}", headers=OTHER).status_code == 404
    rv = client.post(f"/api/v1/param-releases/{rid}/revoke", json={"reason": "口径回滚"}, headers=ADMIN2)
    assert rv.status_code == 200, rv.text
    assert rv.json()["status"] == "revoked" and rv.json()["revoked_by"] == "u_admin2"
    assert ("param.release.revoke", rid, "success") in _audit(client)
    detail = client.get(f"/api/v1/param-releases/{rid}", headers=ADMIN).json()
    assert detail["status"] == "revoked" and detail["revoke_reason"] == "口径回滚" and detail["revoked_by"] == "u_admin2"
    assert client.post(f"/api/v1/param-releases/{rid}/revoke", json={}, headers=ADMIN2).status_code == 409
    assert client.get("/api/v1/param-releases/active?month=2026-07", headers=ADMIN).json()["item"] is None


def test_effective_window_expires_old_releases(client):
    old_id = _create(client, {"data_version": "params-old", "effective_from": "2026-01", "effective_until": "2026-03"}).json()["id"]
    assert client.post(f"/api/v1/param-releases/{old_id}/approve", json={}, headers=ADMIN2).json()["status"] == "effective"
    # 列表查询触发过期处理（当前时间 2026-12 > 2026-03）
    items = client.get("/api/v1/param-releases", headers=ADMIN).json()["items"]
    assert next(x for x in items if x["id"] == old_id)["status"] == "expired"
    assert client.post(f"/api/v1/param-releases/{old_id}/revoke", json={}, headers=ADMIN2).status_code == 409
    # 未来窗口：生效但当前月不命中
    fut_id = _create(client, {"data_version": "params-future", "effective_from": "2027-01", "effective_until": "2027-12"}).json()["id"]
    assert client.post(f"/api/v1/param-releases/{fut_id}/approve", json={}, headers=ADMIN2).json()["status"] == "effective"
    assert client.get("/api/v1/param-releases/active?month=2026-12", headers=ADMIN).json()["item"] is None
    assert client.get("/api/v1/param-releases/active?month=2027-06", headers=ADMIN).json()["item"]["id"] == fut_id


def test_cli_param_release_check_on_baseline(tmp_path):
    out = tmp_path / "report.json"
    env = dict(os.environ, VALUATION_PARAM_CANDIDATE_DIR=str(tmp_path / "cand"))
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "param_release_check.py"), "--out", str(out), "--release-id", "cli-test"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["passed"] is True and report["status"] == "passed"
    assert report["golden"]["aligned"] == report["golden"]["total"] == 67
    assert report["golden"]["changed_vs_baseline_count"] == 0 and report["dq"]["high_unwaived_issues"] == 0