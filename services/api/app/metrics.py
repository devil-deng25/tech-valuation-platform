"""Prometheus 指标（P1-7）：统一在进程内注册，缺失 prometheus-client 时自动降级为空操作。

指标口径（对齐 P1 规划）：
- HTTP：`valuation_http_requests_total{method,path,status}` / `valuation_http_request_duration_seconds`
- Agent：`valuation_agent_runs_total{status}` / `valuation_agent_run_duration_seconds{status}` / `valuation_agent_phase_duration_seconds{phase}`
- 工具：`valuation_tool_calls_total{tool,status,error_code}` / `valuation_tool_latency_seconds{tool}`
- 反思阻断：`valuation_reflection_blocks_total{layer}`
- LLM 回退：`valuation_llm_fallbacks_total{reason}`
- 限流降级：`valuation_rate_limit_degraded_total{reason}`
- 补偿积压：`valuation_outbox_pending` / `valuation_outbox_dead` / `valuation_dead_letters`
- 审计链：`valuation_audit_chain_valid`（1/0）
"""
from __future__ import annotations

from typing import Any

try:  # pragma: no cover - 依赖缺失时退化为空操作
    from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, Histogram, generate_latest

    PROMETHEUS_AVAILABLE = True
except Exception:  # noqa: BLE001
    PROMETHEUS_AVAILABLE = False

if PROMETHEUS_AVAILABLE:
    HTTP_REQUESTS = Counter(
        "valuation_http_requests_total", "HTTP 请求总数", ["method", "path", "status"]
    )
    HTTP_LATENCY = Histogram(
        "valuation_http_request_duration_seconds", "HTTP 请求耗时（秒）", ["method", "path"],
        buckets=(0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
    )
    AGENT_RUNS = Counter("valuation_agent_runs_total", "Agent 运行终态计数", ["status"])
    AGENT_DURATION = Histogram(
        "valuation_agent_run_duration_seconds", "Agent 端到端耗时（秒）", ["status"],
        buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0),
    )
    AGENT_PHASE = Histogram(
        "valuation_agent_phase_duration_seconds", "Agent 各阶段耗时（秒）", ["phase"],
        buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 5.0, 10.0),
    )
    TOOL_CALLS = Counter(
        "valuation_tool_calls_total", "工具调用计数", ["tool", "status", "error_code"]
    )
    TOOL_LATENCY = Histogram(
        "valuation_tool_latency_seconds", "工具调用耗时（秒）", ["tool"],
        buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
    )
    REFLECTION_BLOCKS = Counter("valuation_reflection_blocks_total", "反思阻断计数", ["layer"])
    LLM_FALLBACKS = Counter("valuation_llm_fallbacks_total", "LLM 回退模板/规则计数", ["reason"])
    RATE_LIMIT_DEGRADED = Counter("valuation_rate_limit_degraded_total", "限流后端降级计数", ["reason"])
    AUTHZ_DENIED = Counter("valuation_authz_denied_total", "越权拒绝计数", ["action"])
    PARAM_RELEASES = Counter("valuation_param_release_gate_total", "参数发布门禁计数", ["result"])
    OUTBOX_PENDING = Gauge("valuation_outbox_pending", "outbox 待补偿任务数")
    OUTBOX_DEAD = Gauge("valuation_outbox_dead", "outbox 已转死信任务数")
    DEAD_LETTERS = Gauge("valuation_dead_letters", "dead_letter 表记录数")
    AUDIT_CHAIN_VALID = Gauge("valuation_audit_chain_valid", "审计哈希链校验（1 有效 / 0 无效）")


def observe_http(method: str, path: str, status: int, duration_s: float) -> None:
    if not PROMETHEUS_AVAILABLE:
        return
    try:
        HTTP_REQUESTS.labels(method=method, path=path, status=str(status)).inc()
        HTTP_LATENCY.labels(method=method, path=path).observe(max(0.0, duration_s))
    except Exception:  # pragma: no cover
        pass


def observe_agent(status: str, duration_s: float, phase_ms: dict[str, Any] | None = None) -> None:
    if not PROMETHEUS_AVAILABLE:
        return
    try:
        AGENT_RUNS.labels(status=status).inc()
        AGENT_DURATION.labels(status=status).observe(max(0.0, duration_s))
        for k, v in (phase_ms or {}).items():
            try:
                AGENT_PHASE.labels(phase=str(k)).observe(max(0.0, float(v) / 1000.0))
            except (TypeError, ValueError):
                continue
    except Exception:  # pragma: no cover
        pass


def observe_tool(tool: str, status: str, error_code: str | None, latency_ms: float) -> None:
    if not PROMETHEUS_AVAILABLE:
        return
    try:
        TOOL_CALLS.labels(tool=tool, status=status, error_code=error_code or "").inc()
        TOOL_LATENCY.labels(tool=tool).observe(max(0.0, latency_ms / 1000.0))
    except Exception:  # pragma: no cover
        pass


def inc_reflection_block(layer: str = "L1") -> None:
    if PROMETHEUS_AVAILABLE:
        try:
            REFLECTION_BLOCKS.labels(layer=layer).inc()
        except Exception:  # pragma: no cover
            pass


def inc_llm_fallback(reason: str) -> None:
    if PROMETHEUS_AVAILABLE:
        try:
            LLM_FALLBACKS.labels(reason=reason).inc()
        except Exception:  # pragma: no cover
            pass


def inc_rate_limit_degraded(reason: str = "redis_error") -> None:
    if PROMETHEUS_AVAILABLE:
        try:
            RATE_LIMIT_DEGRADED.labels(reason=reason).inc()
        except Exception:  # pragma: no cover
            pass


def inc_authz_denied(action: str) -> None:
    if PROMETHEUS_AVAILABLE:
        try:
            AUTHZ_DENIED.labels(action=action).inc()
        except Exception:  # pragma: no cover
            pass


def inc_param_release(result: str) -> None:
    if PROMETHEUS_AVAILABLE:
        try:
            PARAM_RELEASES.labels(result=result).inc()
        except Exception:  # pragma: no cover
            pass


def set_backlog(*, pending: int, dead: int, dead_letters: int) -> None:
    if not PROMETHEUS_AVAILABLE:
        return
    try:
        OUTBOX_PENDING.set(pending)
        OUTBOX_DEAD.set(dead)
        DEAD_LETTERS.set(dead_letters)
    except Exception:  # pragma: no cover
        pass


def set_audit_chain_valid(valid: bool) -> None:
    if PROMETHEUS_AVAILABLE:
        try:
            AUDIT_CHAIN_VALID.set(1 if valid else 0)
        except Exception:  # pragma: no cover
            pass


def render_metrics() -> tuple[bytes, str]:
    """返回 (body, content_type)；未安装 prometheus-client 时返回可用性说明（text/plain）。"""
    if not PROMETHEUS_AVAILABLE:
        return b"# prometheus-client not installed\n", "text/plain; version=0.0.4; charset=utf-8"
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def sample(name: str, labels: dict[str, str] | None = None) -> float:
    """测试辅助：读取当前指标样本值（未安装或不存在返回 0.0）。"""
    if not PROMETHEUS_AVAILABLE:
        return 0.0
    try:
        v = REGISTRY.get_sample_value(name, labels or {})
        return float(v or 0.0)
    except Exception:  # pragma: no cover
        return 0.0


__all__ = [
    "PROMETHEUS_AVAILABLE", "observe_http", "observe_agent", "observe_tool", "inc_reflection_block",
    "inc_llm_fallback", "inc_rate_limit_degraded", "inc_authz_denied", "inc_param_release",
    "set_backlog", "set_audit_chain_valid", "render_metrics", "sample",
]