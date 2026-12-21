"""最小 RBAC + 工具/接口鉴权（角色 × 接口/对象归属 × 租户隔离）。

- Token → Principal 映射：生产环境必须通过 VALUATION_TOKENS 注入；开发/测试内置演示 Token。
- 越权统一 403；跨租户统一 404（不暴露资源是否存在）；所有拒绝写审计链。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import alerts, policy
from .db import append_audit

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    user_id: str
    role: str
    tenant_id: str
    display_name: str = ""


ROLE_PERMISSIONS: dict[str, set[str]] = {role: policy.role_permissions(role) for role in policy.ROLES}


DEFAULT_TOKENS: dict[str, dict[str, str]] = {
    "dev-analyst-token": {"user_id": "u_analyst", "role": "analyst", "tenant_id": "t_demo", "display_name": "评估员甲"},
    "dev-analyst2-token": {"user_id": "u_analyst2", "role": "analyst", "tenant_id": "t_demo", "display_name": "评估员乙"},
    "dev-reviewer-token": {"user_id": "u_reviewer", "role": "reviewer", "tenant_id": "t_demo", "display_name": "复核人"},
    "dev-admin-token": {"user_id": "u_admin", "role": "admin", "tenant_id": "t_demo", "display_name": "管理员"},
    "dev-admin2-token": {"user_id": "u_admin2", "role": "admin", "tenant_id": "t_demo", "display_name": "管理员（第二复核人）"},
    "dev-viewer-token": {"user_id": "u_viewer", "role": "viewer", "tenant_id": "t_demo", "display_name": "只读用户"},
    "dev-approver-token": {"user_id": "u_approver", "role": "approver", "tenant_id": "t_demo", "display_name": "批准人"},
    "dev-auditor-token": {"user_id": "u_auditor", "role": "auditor", "tenant_id": "t_demo", "display_name": "审计员"},
    "dev-other-tenant-token": {"user_id": "u_other", "role": "analyst", "tenant_id": "t_other", "display_name": "他租户评估员"},
}


def load_tokens(env: str | None = None) -> dict[str, Principal]:
    env = env or os.environ.get("VALUATION_ENV", "dev").strip().lower()
    raw = os.environ.get("VALUATION_TOKENS")
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"VALUATION_TOKENS 不是合法 JSON：{exc.msg}") from exc
        if not isinstance(data, dict) or not data:
            raise RuntimeError("VALUATION_TOKENS 必须是非空 JSON 对象：{\"token\": {\"user_id\": ..., \"tenant_id\": ..., \"role\": ...}}")
        try:
            return {tok: Principal(**v) for tok, v in data.items()}
        except TypeError as exc:
            raise RuntimeError(
                "VALUATION_TOKENS 条目字段不合法：每个令牌必须包含 user_id / role / tenant_id（可选 display_name），"
                f"实际解析失败：{exc}"
            ) from exc
    if env == "prod":
        raise RuntimeError("生产环境必须通过环境变量 VALUATION_TOKENS 配置访问令牌，禁止使用内置演示 Token")
    return {tok: Principal(**v) for tok, v in DEFAULT_TOKENS.items()}


def has_permission(principal: Principal, perm: str) -> bool:
    """角色级权限判断（来自声明式策略矩阵的 allow 规则，默认拒绝）。

    对象归属 / 状态维度的细粒度决策由 policy.decide(..., ownership=..., status=...) 完成。
    """
    return perm in policy.role_permissions(principal.role)


async def get_principal(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> Principal:
    if cred is None or cred.scheme.lower() != "bearer" or not cred.credentials:
        raise HTTPException(status_code=401, detail="缺少 Bearer Token", headers={"WWW-Authenticate": "Bearer"})
    principal = request.app.state.tokens.get(cred.credentials)
    if principal is None:
        raise HTTPException(status_code=401, detail="无效的访问令牌", headers={"WWW-Authenticate": "Bearer"})
    return principal


def record_denial(request: Request, principal: Principal, *, action: str, resource_type: str, resource_id: str | None, reason: str, extra: dict | None = None) -> None:
    """记录越权/拒绝访问审计（失败不阻断主流程）。"""
    detail = {"reason": reason}
    if extra:
        detail.update(extra)
    rid = getattr(request.state, "request_id", None)
    try:
        append_audit(
            request.app.state.db_path,
            request_id=rid,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome="denied",
            detail=detail,
        )
    except Exception:  # pragma: no cover - 审计写入失败不应改变拒绝结果
        pass
    # 越权/拒绝访问同时触发安全告警（落库 + 结构化日志 + 可选 Webhook）
    try:
        alerts.emit_alert(
            request.app.state.db_path,
            alert_type="AUTHZ_DENIED",
            severity="medium",
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role,
            request_id=rid,
            resource_type=resource_type,
            resource_id=resource_id,
            detail={"action": action, **detail},
        )
    except Exception:  # pragma: no cover
        pass


def require_permission(perm: str, action: str):
    """FastAPI 依赖工厂：要求当前主体具备 perm，否则 403 并写拒绝审计。"""

    async def dependency(request: Request, principal: Principal = Depends(get_principal)) -> Principal:
        if not has_permission(principal, perm):
            record_denial(
                request, principal, action=action, resource_type="endpoint",
                resource_id=request.url.path, reason="missing_permission", extra={"required_permission": perm},
            )
            raise HTTPException(status_code=403, detail=f"角色 {principal.role} 无权限执行 {action}（需要权限 {perm}）")
        return principal

    return dependency