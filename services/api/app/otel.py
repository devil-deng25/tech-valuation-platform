"""OpenTelemetry 链路追踪（P1-7）：可开关、可降级。

- 开关：`VALUATION_OTEL_ENABLED=1`（默认关闭）；关闭时所有 span 为空操作，不影响功能与性能；
- 配置：`VALUATION_OTEL_SERVICE_NAME`（默认 valuation-api）、`VALUATION_OTEL_SAMPLE_RATIO`（默认 1.0）、
  `VALUATION_OTEL_EXPORTER_OTLP_ENDPOINT`（设置且安装了 opentelemetry-exporter-otlp-proto-http 时导出 OTLP/HTTP）；
- `run_id` / `request_id` 贯穿：HTTP 中间件创建根 span 并把 `valuation.request_id` / `valuation.run_id` 写入属性，
  子 span（Agent 运行、工具调用）挂在当前上下文下，日志与响应头 `X-Trace-Id` 可关联到同一 trace。
- 依赖缺失（未安装 opentelemetry-sdk）时自动退化为空操作并记录一次 warning，不阻断启动。
"""
from __future__ import annotations

import contextlib
import logging
import os
from typing import Any, Iterator

logger = logging.getLogger("valuation.otel")

_enabled = False
_initialized = False
_tracer: Any = None
_available = False


class SpanHandle:
    """统一的 span 句柄：trace_id 为 32 位十六进制字符串（未启用/未采样时为 None）。"""

    __slots__ = ("span", "trace_id", "name")

    def __init__(self, span: Any = None, trace_id: str | None = None, name: str = "") -> None:
        self.span = span
        self.trace_id = trace_id
        self.name = name

    def set_attribute(self, key: str, value: Any) -> None:
        if self.span is not None:
            try:
                self.span.set_attribute(key, value)
            except Exception:  # pragma: no cover
                pass

    def set_status_error(self, message: str = "") -> None:
        if self.span is None:
            return
        try:
            from opentelemetry.trace import Status, StatusCode

            self.span.set_status(Status(StatusCode.ERROR, message))
        except Exception:  # pragma: no cover
            pass


def _env_flag(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def setup(*, service_name: str | None = None, sample_ratio: float | None = None) -> bool:
    """按环境变量初始化全局 TracerProvider（幂等）。返回是否启用追踪。"""
    global _enabled, _initialized, _tracer, _available
    if _initialized:
        return _enabled
    _initialized = True
    _enabled = _env_flag("VALUATION_OTEL_ENABLED", "0")
    if not _enabled:
        return False
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    except Exception as exc:  # noqa: BLE001 - 缺依赖 → 降级为空操作
        logger.warning("OTEL 已启用但依赖不可用，降级为空操作：%s", exc)
        _enabled = False
        return False
    name = service_name or os.environ.get("VALUATION_OTEL_SERVICE_NAME", "valuation-api")
    if sample_ratio is None:
        try:
            sample_ratio = float(os.environ.get("VALUATION_OTEL_SAMPLE_RATIO", "1.0"))
        except ValueError:
            sample_ratio = 1.0
    ratio = min(1.0, max(0.0, sample_ratio))
    provider = TracerProvider(
        resource=Resource.create({"service.name": name, "service.version": "0.5.0"}),
        sampler=ParentBased(TraceIdRatioBased(ratio)),
    )
    endpoint = os.environ.get("VALUATION_OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        except Exception as exc:  # noqa: BLE001 - 未安装 OTLP exporter：仅保留进程内 trace 上下文
            logger.warning("OTLP exporter 不可用（%s），trace 仅保留上下文与 trace_id", exc)
    try:
        trace.set_tracer_provider(provider)
        from opentelemetry import propagate

        propagate.set_global_textmap(TraceContextTextMapPropagator())
    except Exception as exc:  # pragma: no cover
        logger.warning("OTEL 初始化失败，降级为空操作：%s", exc)
        _enabled = False
        return False
    _tracer = trace.get_tracer("valuation.api")
    _available = True
    return True


def enabled() -> bool:
    return _enabled and _available


def reset_for_tests() -> None:  # pragma: no cover - 仅测试使用
    global _enabled, _initialized, _tracer, _available
    _enabled = _initialized = _available = False
    _tracer = None


@contextlib.contextmanager
def span(
    name: str,
    *,
    kind: str = "internal",
    attributes: dict[str, Any] | None = None,
    headers: Any = None,
    parent: Any = None,
) -> Iterator[SpanHandle]:
    """创建子 span；未启用时为空操作。`headers` 支持 W3C traceparent 提取。

    业务异常会记录到 span 后原样抛出，绝不被追踪层吞掉。
    """
    if not enabled():
        yield SpanHandle(span=None, trace_id=None, name=name)
        return
    cm: Any = None
    handle = SpanHandle(span=None, trace_id=None, name=name)
    try:
        from opentelemetry.propagate import extract
        from opentelemetry.trace import SpanKind

        kind_map = {"server": SpanKind.SERVER, "client": SpanKind.CLIENT,
                    "producer": SpanKind.PRODUCER, "consumer": SpanKind.CONSUMER}
        ctx = parent
        if ctx is None and headers is not None:
            try:
                carrier = {str(k).lower(): str(v) for k, v in dict(headers).items()}
                ctx = extract(carrier)
            except Exception:  # pragma: no cover
                ctx = None
        cm = _tracer.start_as_current_span(
            name,
            context=ctx,
            kind=kind_map.get(kind, SpanKind.INTERNAL),
            attributes={k: v for k, v in (attributes or {}).items() if v is not None},
        )
        sp = cm.__enter__()
        sc = sp.get_span_context()
        trace_id = format(sc.trace_id, "032x") if sc and sc.trace_id else None
        handle = SpanHandle(span=sp, trace_id=trace_id, name=name)
    except Exception:  # pragma: no cover - 追踪初始化失败绝不影响业务
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass
        yield SpanHandle(span=None, trace_id=None, name=name)
        return
    try:
        yield handle
    except BaseException as exc:
        handle.set_status_error(type(exc).__name__)
        try:
            handle.span.record_exception(exc)
        except Exception:  # pragma: no cover
            pass
        try:
            cm.__exit__(type(exc), exc, exc.__traceback__)
        except Exception:  # pragma: no cover
            pass
        raise
    else:
        try:
            cm.__exit__(None, None, None)
        except Exception:  # pragma: no cover
            pass


def current_trace_id() -> str | None:
    if not enabled():
        return None
    try:
        from opentelemetry import trace

        sc = trace.get_current_span().get_span_context()
        return format(sc.trace_id, "032x") if sc and sc.trace_id else None
    except Exception:  # pragma: no cover
        return None


def current_span() -> SpanHandle:
    """返回当前活动 span 的句柄（供工具/Agent 打属性）；未启用时为空句柄。"""
    if not enabled():
        return SpanHandle(span=None, trace_id=None, name="")
    try:
        from opentelemetry import trace

        sp = trace.get_current_span()
        sc = sp.get_span_context()
        tid = format(sc.trace_id, "032x") if sc and sc.trace_id else None
        return SpanHandle(span=sp if sc and sc.is_valid else None, trace_id=tid, name="")
    except Exception:  # pragma: no cover
        return SpanHandle(span=None, trace_id=None, name="")


def add_span_attributes(attributes: dict[str, Any]) -> None:
    if not enabled():
        return
    h = current_span()
    for k, v in attributes.items():
        if v is not None:
            h.set_attribute(k, v)


__all__ = [
    "setup", "enabled", "span", "SpanHandle", "current_trace_id", "current_span",
    "add_span_attributes", "reset_for_tests",
]