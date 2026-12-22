"""P1-7 可观测性测试：Prometheus /metrics、指标埋点、OTel trace 贯穿与 Token 保护。"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "services" / "api", ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from app import config, metrics, otel  # noqa: E402
from app import llm as llm_mod  # noqa: E402
from app.main import create_app  # noqa: E402

GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])
ANALYST = {"Authorization": "Bearer dev-analyst-token"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("VALUATION_REDIS_URL", raising=False)
    monkeypatch.delenv("VALUATION_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("VALUATION_OTEL_ENABLED", raising=False)
    monkeypatch.setattr(config, "object_store_dir", lambda: tmp_path / "objects")
    app = create_app(
        db_path=str(tmp_path / "test.db"),
        checkpoint_path=str(tmp_path / "ckpt.sqlite"),
    )
    with TestClient(app) as c:
        yield c


def _post_run(client: TestClient, body: dict) -> dict:
    r = client.post("/api/v1/agent/runs", json=body, headers=ANALYST)
    assert r.status_code == 201, r.text
    return r.json()


class _BadJsonLLM:
    def complete_json(self, system: str, user: str, *, timeout_s: float = 30.0) -> str:
        return "这不是合法 JSON {"


# --------------------------------------------------------------------------- #
# /metrics 与 /healthz
# --------------------------------------------------------------------------- #
def test_metrics_endpoint_exposes_metric_families_and_healthz(client):
    body = client.get("/metrics").text
    for name in (
        "valuation_http_requests_total",
        "valuation_http_request_duration_seconds",
        "valuation_agent_runs_total",
        "valuation_agent_run_duration_seconds",
        "valuation_agent_phase_duration_seconds",
        "valuation_tool_calls_total",
        "valuation_tool_latency_seconds",
        "valuation_reflection_blocks_total",
        "valuation_llm_fallbacks_total",
        "valuation_rate_limit_degraded_total",
        "valuation_authz_denied_total",
        "valuation_param_release_gate_total",
        "valuation_outbox_pending",
        "valuation_outbox_dead",
        "valuation_dead_letters",
        "valuation_audit_chain_valid",
    ):
        assert name in body, f"/metrics 缺少指标 {name}"

    h = client.get("/healthz")
    assert h.status_code == 200
    data = h.json()
    assert data["status"] == "ok" and data["version"] == "1.0.0"
    assert data["observability"] == {
        "otel_enabled": False, "prometheus": True, "metrics_path": "/metrics",
    }
    assert data["limiter_backend"] == "memory"
    assert data["checkpointer_backend"] == "sqlite"

    before = metrics.sample("valuation_http_requests_total", {"method": "GET", "path": "/healthz", "status": "200"})
    client.get("/healthz")
    after = metrics.sample("valuation_http_requests_total", {"method": "GET", "path": "/healthz", "status": "200"})
    assert after == before + 1
    # /metrics 自身不计入 HTTP 指标
    assert metrics.sample("valuation_http_requests_total", {"method": "GET", "path": "/metrics", "status": "200"}) == 0.0
    # 指标端点刷新了审计链与 outbox Gauge
    assert metrics.sample("valuation_audit_chain_valid") == 1.0
    assert "valuation_audit_chain_valid 1.0" in client.get("/metrics").text


def test_metrics_token_protection(client, monkeypatch):
    monkeypatch.setenv("VALUATION_METRICS_TOKEN", "s3cret-metrics")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok1 = client.get("/metrics", headers={"Authorization": "Bearer s3cret-metrics"})
    assert ok1.status_code == 200 and "valuation_http_requests_total" in ok1.text
    ok2 = client.get("/metrics", headers={"X-Metrics-Token": "s3cret-metrics"})
    assert ok2.status_code == 200


def test_authz_denied_metric_increments(client):
    before = metrics.sample("valuation_authz_denied_total", {"action": "audit.read"})
    r = client.get("/api/v1/audit-logs", headers=ANALYST)
    assert r.status_code == 403
    after = metrics.sample("valuation_authz_denied_total", {"action": "audit.read"})
    assert after == before + 1


# --------------------------------------------------------------------------- #
# Agent / 工具 / 反思 / LLM 回退指标
# --------------------------------------------------------------------------- #
def test_agent_run_metrics_and_http_route_labels(client):
    before_runs = metrics.sample("valuation_agent_runs_total", {"status": "succeeded"})
    before_tools = metrics.sample("valuation_tool_latency_seconds_count", {"tool": "valuation_calc"})
    before_http = metrics.sample("valuation_http_requests_total", {"method": "POST", "path": "/api/v1/agent/runs", "status": "201"})
    out = _post_run(client, {"input": SAMPLE})
    assert out["status"] == "succeeded"

    assert metrics.sample("valuation_agent_runs_total", {"status": "succeeded"}) == before_runs + 1
    assert metrics.sample("valuation_tool_latency_seconds_count", {"tool": "valuation_calc"}) == before_tools + 1
    assert metrics.sample("valuation_http_requests_total", {"method": "POST", "path": "/api/v1/agent/runs", "status": "201"}) == before_http + 1
    assert metrics.sample("valuation_agent_phase_duration_seconds_count", {"phase": "tools"}) >= 1.0
    assert metrics.sample("valuation_tool_calls_total", {"tool": "valuation_calc", "status": "ok", "error_code": ""}) >= 1.0
    # 详情路由使用模板标签，不因 run_id 高基数膨胀
    r = client.get(f"/api/v1/agent/runs/{out['run_id']}", headers=ANALYST)
    assert r.status_code == 200
    assert metrics.sample("valuation_http_requests_total", {"method": "GET", "path": "/api/v1/agent/runs/{run_id}", "status": "200"}) >= 1.0


def test_llm_fallback_metric_increments(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "object_store_dir", lambda: tmp_path / "objects")
    llm_mod.breaker().reset()
    before_llm = metrics.sample("valuation_llm_fallbacks_total", {"reason": "LLM_FALLBACK"})
    before_plan = metrics.sample("valuation_llm_fallbacks_total", {"reason": "PLAN_FALLBACK"})
    app = create_app(
        db_path=str(tmp_path / "llm.db"), checkpoint_path=str(tmp_path / "llm.ck"),
        llm_client=_BadJsonLLM(),
    )
    with TestClient(app) as c:
        out = _post_run(c, {"input": SAMPLE})
        assert out["status"] == "succeeded"
    assert metrics.sample("valuation_llm_fallbacks_total", {"reason": "LLM_FALLBACK"}) == before_llm + 1
    assert metrics.sample("valuation_llm_fallbacks_total", {"reason": "PLAN_FALLBACK"}) == before_plan + 1


def test_reflection_block_metric_increments(tmp_path, monkeypatch):
    from ac03_catalog import Patches, build_cases, make_calc_patch, make_fee_patch
    from app import tools

    monkeypatch.setattr(config, "object_store_dir", lambda: tmp_path / "objects")
    case = build_cases(copy.deepcopy(SAMPLE))[0]
    before = metrics.sample("valuation_reflection_blocks_total", {"layer": "L1"}) + metrics.sample(
        "valuation_reflection_blocks_total", {"layer": "L2"}
    )
    p = Patches()
    if case.get("fee_patch"):
        import valuation_engine.calculator as calc_mod

        p.set(calc_mod, "calc_patent_fee_yuan", make_fee_patch(case["fee_patch"]))
    if case.get("calc_patch"):
        p.set(tools, "calculate", make_calc_patch(case["calc_patch"]))
    app = create_app(db_path=str(tmp_path / "refl.db"), checkpoint_path=str(tmp_path / "refl.ck"))
    with p, TestClient(app) as c:
        body = {"input": case["input"]}
        if case.get("extraction") is not None:
            body["extraction"] = case["extraction"]
        if case.get("doc_text") is not None:
            body["doc_text"] = case["doc_text"]
        out = _post_run(c, body)
    assert out["status"] == "blocked"
    after = metrics.sample("valuation_reflection_blocks_total", {"layer": "L1"}) + metrics.sample(
        "valuation_reflection_blocks_total", {"layer": "L2"}
    )
    assert after >= before + 1


# --------------------------------------------------------------------------- #
# OpenTelemetry：X-Trace-Id、traceparent 透传、工具子 span 归属同一 trace
# --------------------------------------------------------------------------- #
def test_otel_trace_context_and_response_header(tmp_path, monkeypatch):
    monkeypatch.delenv("VALUATION_REDIS_URL", raising=False)
    monkeypatch.setattr(config, "object_store_dir", lambda: tmp_path / "objects")
    monkeypatch.setenv("VALUATION_OTEL_ENABLED", "1")
    allowed = False
    try:
        otel.reset_for_tests()
        allowed = otel.setup(service_name="valuation-otel-test")
        assert allowed is True
        exporter = None
        try:
            from opentelemetry import trace as otrace
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

            exporter = InMemorySpanExporter()
            otrace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
        except Exception:  # pragma: no cover - 缺少 sdk 内部导出器时只验证响应头
            exporter = None

        app = create_app(db_path=str(tmp_path / "otel.db"), checkpoint_path=str(tmp_path / "otel.ck"))
        with TestClient(app) as c:
            traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
            r = c.get("/healthz", headers={"traceparent": traceparent})
            assert r.status_code == 200
            assert r.headers["X-Trace-Id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
            assert r.headers["X-Request-Id"]
            assert c.get("/healthz").json()["observability"]["otel_enabled"] is True

            create_resp = c.post("/api/v1/agent/runs", json={"input": SAMPLE}, headers=ANALYST)
            assert create_resp.status_code == 201, create_resp.text
            run = create_resp.json()
            assert run["status"] == "succeeded"
            create_trace = create_resp.headers.get("X-Trace-Id", "")
            assert len(create_trace) == 32
            run_detail = c.get(f"/api/v1/agent/runs/{run['run_id']}", headers=ANALYST)
            assert len(run_detail.headers.get("X-Trace-Id", "")) == 32
            if exporter is not None:
                spans = exporter.get_finished_spans()
                http_spans = [s for s in spans if s.name.startswith("HTTP GET /healthz")]
                assert http_spans
                assert any(format(s.context.trace_id, "032x") == "4bf92f3577b34da6a3ce929d0e0e4736" for s in http_spans)
                tool_spans = [s for s in spans if s.name == "tool.valuation_calc" and s.attributes.get("valuation.run_id") == run["run_id"]]
                assert tool_spans, "工具子 span 应带 valuation.run_id 且归属同一 HTTP trace"
                assert any(format(s.context.trace_id, "032x") == create_trace for s in tool_spans), "工具子 span 应归属创建运行请求的同一 trace"

        # 业务异常经 otel.span 后原样抛出，不被追踪层吞掉
        with pytest.raises(RuntimeError, match="boom"):
            with otel.span("boom"):
                raise RuntimeError("boom")
        assert otel.enabled() is True
    finally:
        otel.reset_for_tests()