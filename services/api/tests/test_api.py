"""API 集成测试：认证、RBAC、租户隔离、幂等、审计链、错误码、参数查询、数据质量接口。"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from app.main import create_app
from fastapi.testclient import TestClient
from valuation_engine import ENGINE_VERSION, calculate, get_default_store

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE_INPUT = GOLDEN["cases"][0]["input"]


def hdr(token: str = "dev-analyst-token", **extra) -> dict:
    h = {"Authorization": f"Bearer {token}"}
    h.update(extra)
    return h


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def test_healthz_no_auth(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["engine_version"] == ENGINE_VERSION
    assert body["data_version"] == get_default_store().data_version


def test_calc_requires_auth(client):
    r = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "AUTH_REQUIRED"

    r2 = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT, headers=hdr("not-a-token"))
    assert r2.status_code == 401


def test_calc_success_matches_engine(client):
    r = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT, headers=hdr())
    assert r.status_code == 200, r.text
    body = r.json()

    engine_result = calculate(SAMPLE_INPUT)
    # 金额以字符串返回，避免浮点丢精度
    assert isinstance(body["detail"]["eval_value"], str)
    assert body["detail"]["eval_value"] == str(engine_result.detail.eval_value)
    assert body["engine_version"] == ENGINE_VERSION
    assert body["data_version"] == get_default_store().data_version
    assert body["ok"] is True
    assert [s["key"] for s in body["steps"]] == [s.key for s in engine_result.steps]
    assert body["pricing"]["transfer"] == str(engine_result.pricing.transfer)
    assert isinstance(body["audit_id"], int)
    assert body["request_id"].startswith("req_")
    assert body["elapsed_ms"] >= 0
    assert r.headers["X-Request-Id"] == body["request_id"]


def test_calc_business_errors_and_stale_override(client):
    base = copy.deepcopy(SAMPLE_INPUT)

    # 1) 寿命超过法定上限 → 422 E1002
    bad = dict(base, life_years=99)
    r = client.post("/api/v1/evaluations/calc", json=bad, headers=hdr())
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "E1002"
    assert r.json()["error"]["field"] == "life_years"

    # 2) 非法月份格式 → 422
    bad = dict(base, base_date="2026-13")
    r = client.post("/api/v1/evaluations/calc", json=bad, headers=hdr())
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "E1002"

    # 3) 基准月超出参数覆盖且未显式允许 → 409 E2002
    stale = dict(base, base_date="2026-12", allow_stale=False)
    r = client.post("/api/v1/evaluations/calc", json=stale, headers=hdr())
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "E2002"

    # 4) 显式 allow_stale=True → 200，带 DATA_STALE high 告警且 requires_confirmation=True
    stale_ok = dict(base, base_date="2026-12", allow_stale=True)
    r = client.post("/api/v1/evaluations/calc", json=stale_ok, headers=hdr())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["requires_confirmation"] is True
    assert "DATA_STALE" in [w["code"] for w in body["warnings"]]
    assert body["detail"]["base_month_used"] == "2026-07"

    # 5) 未知字段被拒绝（extra=forbid）
    r = client.post("/api/v1/evaluations/calc", json={**base, "hack": 1}, headers=hdr())
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "E1002"


def test_rbac_denials_are_audited(client):
    # viewer 无 calc:run → 403
    r = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT, headers=hdr("dev-viewer-token"))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FORBIDDEN"

    # analyst 无 audit:read / dq:read → 403
    assert client.get("/api/v1/audit-logs", headers=hdr()).status_code == 403
    assert client.get("/api/v1/dq/issues", headers=hdr()).status_code == 403

    # reviewer 可看审计；拒绝记录已写入且哈希链完整
    r = client.get("/api/v1/audit-logs", headers=hdr("dev-reviewer-token"))
    assert r.status_code == 200, r.text
    body = r.json()
    denied = [i for i in body["items"] if i["outcome"] == "denied"]
    assert len(denied) >= 1
    assert any(i["actor_role"] == "viewer" and i["action"] == "calc.evaluation" for i in denied)
    assert body["chain"]["valid"] is True
    assert body["chain"]["checked"] >= len(body["items"])


def test_evaluation_lifecycle_and_tenant_isolation(client):
    # analyst 创建
    r = client.post("/api/v1/evaluations", json={"input": SAMPLE_INPUT}, headers=hdr())
    assert r.status_code == 201, r.text
    ev = r.json()
    ev_id = ev["id"]
    assert ev["status"] == "draft"
    assert ev["created_by"] == "u_analyst"

    # analyst 自己可查看 & 列表
    assert client.get(f"/api/v1/evaluations/{ev_id}", headers=hdr()).status_code == 200
    lst = client.get("/api/v1/evaluations", headers=hdr()).json()
    assert lst["total"] == 1 and lst["items"][0]["id"] == ev_id

    # 同租户另一 analyst：列表为空，直查 403（对象级权限）
    lst2 = client.get("/api/v1/evaluations", headers=hdr("dev-analyst2-token")).json()
    assert lst2["total"] == 0
    r = client.get(f"/api/v1/evaluations/{ev_id}", headers=hdr("dev-analyst2-token"))
    assert r.status_code == 403

    # 跨租户 analyst：404（不暴露资源存在）
    r = client.get(f"/api/v1/evaluations/{ev_id}", headers=hdr("dev-other-tenant-token"))
    assert r.status_code == 404
    assert client.get("/api/v1/evaluations", headers=hdr("dev-other-tenant-token")).json()["total"] == 0

    # reviewer 可看租户内全部
    r = client.get(f"/api/v1/evaluations/{ev_id}", headers=hdr("dev-reviewer-token"))
    assert r.status_code == 200
    assert r.json()["result"]["detail"]["eval_value"] == ev["eval_value"]

    # analyst 不能复核确认 → 403；reviewer 可以 → confirmed；重复确认 → 409
    r = client.post(f"/api/v1/evaluations/{ev_id}/confirm", headers=hdr())
    assert r.status_code == 403
    r = client.post(f"/api/v1/evaluations/{ev_id}/confirm", headers=hdr("dev-reviewer-token"))
    assert r.status_code == 200
    assert r.json()["status"] == "confirmed"
    r = client.post(f"/api/v1/evaluations/{ev_id}/confirm", headers=hdr("dev-reviewer-token"))
    assert r.status_code == 409

    # 审计链完整，且包含 create / confirm / denied(not_owner)
    audit = client.get("/api/v1/audit-logs", params={"limit": 200}, headers=hdr("dev-reviewer-token")).json()
    assert audit["chain"]["valid"] is True
    actions = [(i["action"], i["outcome"]) for i in audit["items"]]
    assert ("evaluation.create", "success") in actions
    assert ("evaluation.confirm", "success") in actions
    assert ("evaluation.read", "denied") in actions


def test_idempotency_for_create_and_calc(client):
    # ---- 创建评估：相同 key + 相同请求体 → 回放同一记录 ----
    r1 = client.post("/api/v1/evaluations", json={"input": SAMPLE_INPUT}, headers=hdr(**{"Idempotency-Key": "idem-create-1"}))
    assert r1.status_code == 201, r1.text
    r2 = client.post("/api/v1/evaluations", json={"input": SAMPLE_INPUT}, headers=hdr(**{"Idempotency-Key": "idem-create-1"}))
    assert r2.status_code == 201
    assert r2.headers.get("X-Idempotent-Replay") == "true"
    assert r2.json()["id"] == r1.json()["id"]
    assert client.get("/api/v1/evaluations", headers=hdr()).json()["total"] == 1

    # 相同 key + 不同请求体 → 409
    other = copy.deepcopy(SAMPLE_INPUT)
    other["name"] = "案例A-发明专利-改名"
    r3 = client.post("/api/v1/evaluations", json={"input": other}, headers=hdr(**{"Idempotency-Key": "idem-create-1"}))
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # ---- 测算：相同 key 回放同一 audit_id ----
    c1 = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT, headers=hdr(**{"Idempotency-Key": "idem-calc-1"}))
    c2 = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT, headers=hdr(**{"Idempotency-Key": "idem-calc-1"}))
    assert c1.status_code == 200 and c2.status_code == 200
    assert c2.headers.get("X-Idempotent-Replay") == "true"
    assert c2.json()["audit_id"] == c1.json()["audit_id"]
    assert c2.json()["detail"]["eval_value"] == c1.json()["detail"]["eval_value"]


def test_meta_params_and_dq_endpoints(client):
    # meta
    r = client.get("/api/v1/meta", headers=hdr())
    assert r.status_code == 200
    m = r.json()
    assert m["engine_version"] == ENGINE_VERSION
    assert m["data_version"] == "params-2026.07.2"
    assert m["quality"]["status"] == "passed"
    assert m["quality"]["waived_issues"] == 9 and m["quality"]["unwaived_issues"] == 0
    assert "calc:run" in m["permissions"]

    # 参数精确查询
    r = client.get("/api/v1/params/price_index", params={"month": "2026-07"}, headers=hdr())
    assert r.status_code == 200
    assert r.json()["value"] == "100.5"
    assert r.json()["data_version"] == "params-2026.07.2"

    # 修正后的 LPR：2024-01 应为 0.042（旧版误录为 0.035）
    r = client.get("/api/v1/params/lpr_5y", params={"month": "2024-01"}, headers=hdr())
    assert r.status_code == 200 and r.json()["value"] == "0.042"

    r = client.get("/api/v1/params/nuclear", params={"month": "2024-05"}, headers=hdr())
    assert r.status_code == 200
    assert set(r.json()["value"].keys()) == {"convert", "license", "equity"}

    # 过期 → 409 E2002；早于覆盖 → 409 E2003；未知参数集 → 404
    r = client.get("/api/v1/params/price_index", params={"month": "2026-12"}, headers=hdr())
    assert r.status_code == 409 and r.json()["error"]["code"] == "E2002"
    r = client.get("/api/v1/params/price_index", params={"month": "2013-12"}, headers=hdr())
    assert r.status_code == 409 and r.json()["error"]["code"] == "E2003"
    r = client.get("/api/v1/params/unknown_ds", params={"month": "2026-07"}, headers=hdr())
    assert r.status_code == 404

    # DQ 问题清单（reviewer）
    r = client.get("/api/v1/dq/issues", headers=hdr("dev-reviewer-token"))
    assert r.status_code == 200
    dq = r.json()
    assert dq["available"] is True
    assert dq["summary"]["total"] == 9
    assert dq["summary"]["unwaived"] == 0
    assert dq["summary"]["waived"] == 9
    assert dq["summary"]["status"] == "passed"
    # 高优先级 LPR 问题已通过 refresh_lpr 修正消除
    high = client.get("/api/v1/dq/issues", params={"severity": "high"}, headers=hdr("dev-reviewer-token")).json()
    assert high["total_filtered"] == 0
    # 剩余 9 条为已登记豁免的技术系数历史波动（medium）
    medium = client.get("/api/v1/dq/issues", params={"severity": "medium"}, headers=hdr("dev-reviewer-token")).json()
    assert medium["total_filtered"] == 9
    assert all(i["rule_id"] == "DQ-005" and i["waived"] is True for i in medium["issues"])


def test_request_id_echo(client):
    r = client.post("/api/v1/evaluations/calc", json=SAMPLE_INPUT, headers=hdr(**{"X-Request-Id": "rid-test-123"}))
    assert r.status_code == 200
    assert r.headers["X-Request-Id"] == "rid-test-123"
    assert r.json()["request_id"] == "rid-test-123"