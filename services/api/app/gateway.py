"""工具网关（规划文档 §6）：Agent 的任何工具调用都必须经过这里，固定 8 步流水线。

    1. schema 校验        输入模型校验（E4102），不合法直接拒绝，不触达 handler
    2. 策略鉴权           policy.decide(role, tool:<name>)；拒绝 → 审计 denied + 告警 AUTHZ_DENIED（AC-04）
    3. 限流               按 租户×用户×工具 滑动窗口（VALUATION_TOOL_RATE_LIMIT，默认 120/60s）→ E4104
    4. 幂等检查           写操作必须 idempotency_key；同 key 同参回放缓存结果，同 key 异参 E4107
    5. 执行（带超时）     线程池 + future.result(timeout)；超时 E4105，不泄漏堆栈
    6. 结果校验            输出模型校验 + 敏感字段脱敏（token/secret/password → ***）
    7. 审计落库            tool_call_log 只追加；写操作额外写 audit_log；写操作审计不可用 → fail-closed E4001
    8. 返回                不含异常堆栈 / 内部路径的 ToolResult

委托链：用户 SSO(Token) → run(run_id, user_id, org_id, roles) → 每次工具调用携带 actor={user_id, run_id, org_id, role}，
Agent 权限 ⊆ 用户权限（网关只认 actor.role，不认 Plan 里写的任何东西）。
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from . import alerts, config, db, faults, metrics, otel, policy, tools
from .limiter import SlidingWindowLimiter, build_limiter

logger = logging.getLogger("valuation.gateway")

_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tool-gw")
_SENSITIVE_PARTS = ("token", "secret", "password", "passwd", "api_key", "apikey", "authorization", "credential")
_RAW_TEXT_KEYS = ("text", "doc_text", "content")


@dataclass(frozen=True)
class Actor:
    user_id: str
    role: str
    tenant_id: str
    run_id: str | None = None
    step_seq: int | None = None
    trace_id: str | None = None


@dataclass
class ToolResult:
    ok: bool
    tool: str
    status: str  # ok | replay | denied | invalid | rate_limited | timeout | error
    error_code: str | None = None
    message: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    policy_decision: str = "allow"
    idempotent_replay: bool = False
    retry_after_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "tool": self.tool, "status": self.status, "error_code": self.error_code,
            "message": self.message, "data": self.data, "latency_ms": self.latency_ms,
            "policy_decision": self.policy_decision, "idempotent_replay": self.idempotent_replay,
        }


def _redact(obj: Any, *, _key: str = "", _depth: int = 0) -> Any:
    """结果/参数脱敏：敏感键 → ***；原始文档文本只保留长度与摘要；长字符串截断。"""
    if _depth > 8:
        return "..."
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if any(part in lk for part in _SENSITIVE_PARTS):
                out[k] = "***"
            elif lk in ("html", "content") and isinstance(v, str) and len(v) > 2000:
                out[k] = f"<redacted len={len(v)}>"
            else:
                out[k] = _redact(v, _key=str(k), _depth=_depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact(x, _key=_key, _depth=_depth + 1) for x in obj[:200]]
    if isinstance(obj, str):
        if _key in _RAW_TEXT_KEYS and len(obj) > 160:
            return obj[:160] + f"...(len={len(obj)})"
        return obj if len(obj) <= 2000 else obj[:2000] + "...(truncated)"
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return str(obj)


class ToolGateway:
    def __init__(self, db_path: str, registry: dict[str, tools.ToolSpec] | None = None) -> None:
        self.db_path = db_path
        self.registry = registry or tools.REGISTRY
        self.limiter = build_limiter()
        self.limiter_backend = getattr(self.limiter, "backend", "memory")

    # ------------------------------------------------------------------ #
    def _record(
        self, *, actor: Actor, tool_name: str, args_hash: str, args_safe: dict[str, Any],
        decision: str, status: str, error_code: str | None, latency_ms: float,
    ) -> None:
        try:
            db.insert_tool_call(
                self.db_path, run_id=actor.run_id, step_seq=actor.step_seq, org_id=actor.tenant_id,
                user_id=actor.user_id, user_role=actor.role, tool_name=tool_name, args_hash=args_hash,
                args_safe=args_safe, policy_decision=decision, status=status, error_code=error_code,
                latency_ms=round(latency_ms, 3), trace_id=actor.trace_id,
            )
        except Exception:  # pragma: no cover - 审计日志写入失败不应改变拒绝/降级结果
            logger.exception("tool_call_log write failed tool=%s", tool_name)

    def _audit_write(self, actor: Actor, tool_name: str, args_hash: str, data: dict[str, Any]) -> None:
        db.append_audit(
            self.db_path, request_id=actor.trace_id, tenant_id=actor.tenant_id, actor_id=actor.user_id,
            actor_role=actor.role, action=f"tool.{tool_name}", resource_type="tool",
            resource_id=actor.run_id, outcome="success",
            detail={"run_id": actor.run_id, "step_seq": actor.step_seq, "args_hash": args_hash,
                    "result_keys": sorted(data.keys())[:20]},
        )

    def _deny_side_effects(self, actor: Actor, tool_name: str, reason: str, args_hash: str) -> None:
        detail = {"tool": tool_name, "run_id": actor.run_id, "step_seq": actor.step_seq,
                  "role": actor.role, "args_hash": args_hash, "reason": reason}
        try:
            db.append_audit(
                self.db_path, request_id=actor.trace_id, tenant_id=actor.tenant_id, actor_id=actor.user_id,
                actor_role=actor.role, action=f"tool.{tool_name}", resource_type="tool",
                resource_id=actor.run_id, outcome="denied", detail=detail,
            )
        except Exception:  # pragma: no cover
            logger.exception("denied audit write failed")
        metrics.inc_authz_denied(f"tool.{tool_name}")
        try:
            alerts.emit_alert(
                self.db_path, alert_type="AUTHZ_DENIED", severity="medium", tenant_id=actor.tenant_id,
                actor_id=actor.user_id, actor_role=actor.role, request_id=actor.trace_id,
                resource_type="tool", resource_id=tool_name,
                detail={"action": f"tool.{tool_name}", "tool": tool_name, "reason": reason,
                        "run_id": actor.run_id, "step_seq": actor.step_seq},
            )
        except Exception:  # pragma: no cover
            logger.exception("denied alert emit failed")

    # ------------------------------------------------------------------ #
    def call(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        *,
        actor: Actor,
        ctx: tools.ToolContext,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        started = time.perf_counter()
        raw_args = args or {}
        args_hash = tools.canonical_hash(raw_args)
        args_safe = _redact(raw_args)
        span_cm = otel.span(f"tool.{tool_name}", attributes={
            "valuation.tool": tool_name, "valuation.run_id": actor.run_id,
            "valuation.tenant_id": actor.tenant_id, "valuation.role": actor.role,
        })
        span_handle = span_cm.__enter__()
        span_closed = False

        def finish(res: ToolResult, *, record: bool = True) -> ToolResult:
            nonlocal span_closed
            res.latency_ms = round((time.perf_counter() - started) * 1000, 3)
            if record:
                self._record(
                    actor=actor, tool_name=tool_name, args_hash=args_hash, args_safe=args_safe,
                    decision=res.policy_decision, status=res.status, error_code=res.error_code,
                    latency_ms=res.latency_ms,
                )
            metrics.observe_tool(tool_name, res.status, res.error_code, res.latency_ms)
            span_handle.set_attribute("valuation.status", res.status)
            if res.error_code:
                span_handle.set_status_error(res.error_code)
            if not span_closed:
                span_closed = True
                try:
                    span_cm.__exit__(None, None, None)
                except Exception:  # pragma: no cover
                    pass
            return res

        # ---- 工具存在性 ----
        spec = self.registry.get(tool_name)
        if spec is None:
            return finish(ToolResult(ok=False, tool=tool_name, status="denied", error_code="E4101",
                                     message=f"未注册的工具：{tool_name}", policy_decision="deny:unknown_tool"))

        # ---- 1. schema 校验 ----
        try:
            params = spec.input_model.model_validate(raw_args)
        except ValidationError as exc:
            errs = [{"loc": ".".join(str(x) for x in e.get("loc", [])), "msg": str(e.get("msg"))} for e in exc.errors()[:8]]
            return finish(ToolResult(ok=False, tool=tool_name, status="invalid", error_code="E4102",
                                     message="工具参数不符合 schema", data={"errors": errs}))

        # ---- 2. 策略鉴权（角色 × 工具；默认拒绝）----
        allowed = policy.decide(actor.role, spec.permission, resource="tool")
        if not allowed:
            self._deny_side_effects(actor, tool_name, f"role {actor.role} lacks {spec.permission}", args_hash)
            return finish(ToolResult(ok=False, tool=tool_name, status="denied", error_code="E4103",
                                     message=f"角色 {actor.role} 无权限调用工具 {tool_name}（需要 {spec.permission}）",
                                     policy_decision=f"deny:missing_permission:{spec.permission}"))

        # ---- 3. 限流 ----
        limit, window_s = config.tool_rate_limit()
        ok_rl, retry_after = self.limiter.allow(f"{actor.tenant_id}:{actor.user_id}:{tool_name}", limit, window_s)
        if not ok_rl:
            return finish(ToolResult(ok=False, tool=tool_name, status="rate_limited", error_code="E4104",
                                     message="工具调用过于频繁，请稍后重试", retry_after_s=round(retry_after, 2)))

        # ---- 4. 幂等检查 ----
        idem_key: str | None = None
        endpoint = f"tool:{tool_name}"
        if spec.uses_idempotency:
            idem_key = idempotency_key or f"{actor.run_id or 'nohrun'}:{tool_name}"
            try:
                row = db.get_idempotency(self.db_path, actor.tenant_id, endpoint, idem_key)
            except Exception:  # pragma: no cover - 幂等存储不可用 → 按降级策略继续
                row = None
            if row is not None:
                if row["request_hash"] != args_hash:
                    return finish(ToolResult(ok=False, tool=tool_name, status="error", error_code="E4107",
                                             message="相同幂等键对应的工具参数不一致（拒绝重放脏结果）"))
                import json as _json

                cached = _json.loads(row["response_json"])
                return finish(ToolResult(ok=True, tool=tool_name, status="replay", data=cached, idempotent_replay=True))

        # ---- 5. 执行（带超时）----
        fc = faults.controller()
        slow_ms = fc.consume_value("tool_slow_ms")
        timeout_ms = min(spec.timeout_ms, config.agent_tool_timeout_ms()) if spec.timeout_ms > 5000 else spec.timeout_ms
        status, error_code, message, data = "ok", None, None, {}

        def _invoke() -> dict[str, Any]:
            # 故障注入的延迟算在「执行超时预算」之内，用于验证超时降级 E4105
            if slow_ms:
                time.sleep(slow_ms / 1000.0)
            return spec.handler(ctx, params)

        try:
            future = _EXECUTOR.submit(_invoke)
            data = future.result(timeout=max(0.05, timeout_ms / 1000.0))
        except FutureTimeoutError:
            future.cancel()
            status, error_code, message, data = "timeout", "E4105", f"工具 {tool_name} 执行超时（>{timeout_ms}ms）", {}
        except tools.ToolBusinessError as exc:
            status, error_code, message, data = "error", exc.code, exc.message, {"details": _redact(exc.details)}
        except tools.ToolDenied as exc:
            self._deny_side_effects(actor, tool_name, f"object_denied:{exc.reason}", args_hash)
            return finish(ToolResult(ok=False, tool=tool_name, status="denied", error_code="E4103",
                                     message=exc.message, policy_decision=f"deny:{exc.reason}"))
        except Exception:  # noqa: BLE001
            logger.exception("tool handler crashed tool=%s run=%s", tool_name, actor.run_id)
            status, error_code, message, data = "error", "E4106", "工具执行失败（内部错误已记录，不对外暴露细节）", {}

        # ---- 6. 结果校验 + 脱敏 ----
        if status == "ok":
            if spec.output_model is not None:
                try:
                    spec.output_model.model_validate(data)
                except ValidationError:
                    logger.exception("tool output schema invalid tool=%s", tool_name)
                    status, error_code, message, data = "error", "E4106", "工具输出不符合 schema（已阻断）", {}
            if status == "ok":
                data = _redact(data)

        # ---- 7. 审计落库（写操作：幂等缓存 + audit_log，审计失败 fail-closed）----
        if status == "ok" and idem_key is not None:
            try:
                db.save_idempotency(
                    self.db_path, tenant_id=actor.tenant_id, endpoint=endpoint, key=idem_key,
                    request_hash=args_hash, status_code=200, response=data,
                )
            except Exception:  # pragma: no cover
                logger.warning("idempotency save degraded tool=%s", tool_name)
        if status == "ok" and not spec.read_only:
            try:
                self._audit_write(actor, tool_name, args_hash, data)
            except Exception:  # noqa: BLE001
                status, error_code, message = "error", "E4001", "审计链不可写，写操作已拒绝（fail-closed）"

        # ---- 8. 返回 ----
        return finish(ToolResult(
            ok=(status == "ok"), tool=tool_name, status=status, error_code=error_code,
            message=message, data=data if status in ("ok", "replay") else ({"details": data.get("details", {})} if isinstance(data, dict) else {}),
        ))


__all__ = ["Actor", "SlidingWindowLimiter", "ToolGateway", "ToolResult"]