"""最小 RBAC + 工具/接口鉴权（角色 × 接口/对象归属 × 租户隔离）。

- Token → Principal 映射：生产环境必须通过 VALUATION_TOKENS 注入；开发/测试内置演示 Token。
- 越权统一 403；跨租户统一 404（不暴露资源是否存在）；所有拒绝写审计链。
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import alerts, metrics, policy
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


# --------------------------------------------------------------------------- #
# P1-10：OIDC / JWT 单点登录（可开关：token | oidc | hybrid）
# --------------------------------------------------------------------------- #
class OIDCError(Exception):
    """OIDC / JWT 校验失败（统一映射为 401，不暴露内部细节）。"""


_AUTH_MODES = ("token", "oidc", "hybrid")
_jwks_clients: dict[str, Any] = {}
_jwks_lock = threading.Lock()


@dataclass(frozen=True)
class OIDCConfig:
    mode: str = "token"
    issuer: str = ""
    audience: str = ""
    jwks_url: str = ""
    jwks_file: str = ""
    algorithms: tuple[str, ...] = ("RS256",)
    hs_secret: str = ""
    role_claim: str = "role"
    tenant_claim: str = "tenant_id"
    name_claim: str = "name"
    leeway_s: int = 30

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "OIDCConfig":
        src = env if env is not None else os.environ
        mode = (src.get("VALUATION_AUTH_MODE") or "token").strip().lower()
        if mode not in _AUTH_MODES:
            raise RuntimeError(f"VALUATION_AUTH_MODE 必须是 {_AUTH_MODES} 之一，当前：{mode!r}")
        algorithms = tuple(
            a.strip() for a in (src.get("VALUATION_OIDC_ALGORITHMS") or "RS256").split(",") if a.strip()
        )
        if not algorithms:
            algorithms = ("RS256",)
        if any(a.lower() == "none" for a in algorithms):
            raise RuntimeError("VALUATION_OIDC_ALGORITHMS 禁止使用 none 算法")
        cfg = cls(
            mode=mode,
            issuer=(src.get("VALUATION_OIDC_ISSUER") or "").strip(),
            audience=(src.get("VALUATION_OIDC_AUDIENCE") or "").strip(),
            jwks_url=(src.get("VALUATION_OIDC_JWKS_URL") or "").strip(),
            jwks_file=(src.get("VALUATION_OIDC_JWKS_FILE") or "").strip(),
            algorithms=algorithms,
            hs_secret=(src.get("VALUATION_OIDC_HS_SECRET") or "").strip(),
            role_claim=(src.get("VALUATION_OIDC_ROLE_CLAIM") or "role").strip(),
            tenant_claim=(src.get("VALUATION_OIDC_TENANT_CLAIM") or "tenant_id").strip(),
            name_claim=(src.get("VALUATION_OIDC_NAME_CLAIM") or "name").strip(),
            leeway_s=int(src.get("VALUATION_OIDC_LEEWAY_S") or "30"),
        )
        if cfg.mode in ("oidc", "hybrid"):
            if not cfg.issuer or not cfg.audience:
                raise RuntimeError("启用 OIDC 时必须配置 VALUATION_OIDC_ISSUER 与 VALUATION_OIDC_AUDIENCE")
            has_key = bool(cfg.jwks_url or cfg.jwks_file or (cfg.hs_secret and "HS256" in cfg.algorithms))
            if not has_key:
                raise RuntimeError("启用 OIDC 时必须配置 VALUATION_OIDC_JWKS_URL / VALUATION_OIDC_JWKS_FILE（或显式 HS256 测试密钥）")
            if "HS256" in cfg.algorithms and not cfg.hs_secret:
                raise RuntimeError("算法包含 HS256 时必须配置 VALUATION_OIDC_HS_SECRET")
        return cfg


def _jwks_file_keys(path: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise OIDCError(f"读取 JWKS 文件失败：{type(exc).__name__}") from exc
    keys = data.get("keys") if isinstance(data, dict) else data
    if not isinstance(keys, list) or not keys:
        raise OIDCError("JWKS 文件缺少 keys")
    return keys


def _resolve_oidc_key(token: str, header: dict[str, Any], cfg: OIDCConfig) -> Any:
    import jwt

    alg = str(header.get("alg") or "")
    if alg not in cfg.algorithms:
        raise OIDCError(f"签名算法 {alg or 'unknown'} 不被允许")
    if alg.lower().startswith("hs"):
        if not cfg.hs_secret:
            raise OIDCError("未配置 HS256 密钥")
        return cfg.hs_secret
    if cfg.jwks_file:
        keys = _jwks_file_keys(cfg.jwks_file)
        kid = header.get("kid")
        chosen = None
        if kid:
            chosen = next((k for k in keys if isinstance(k, dict) and k.get("kid") == kid), None)
        if chosen is None and len(keys) == 1 and not kid:
            chosen = keys[0]
        if chosen is None:
            raise OIDCError("JWKS 中未找到匹配的签名密钥")
        try:
            return jwt.PyJWK(chosen).key
        except Exception as exc:  # noqa: BLE001
            raise OIDCError(f"JWKS 公钥解析失败：{type(exc).__name__}") from exc
    if cfg.jwks_url:
        with _jwks_lock:
            client = _jwks_clients.get(cfg.jwks_url)
            if client is None:
                client = jwt.PyJWKClient(cfg.jwks_url, cache_keys=True, lifespan=300, timeout=5)
                _jwks_clients[cfg.jwks_url] = client
        try:
            return client.get_signing_key_from_jwt(token).key
        except Exception as exc:  # noqa: BLE001
            raise OIDCError(f"从 JWKS 获取签名密钥失败：{type(exc).__name__}") from exc
    raise OIDCError("未配置 OIDC 公钥来源")


def verify_oidc_token(token: str, cfg: OIDCConfig) -> Principal:
    """校验 OIDC/JWT 并映射为 Principal（sub→user_id、role/tenant_id/name 声明可配置）。"""
    try:
        import jwt
        from jwt import exceptions as jwt_exc
    except Exception as exc:  # noqa: BLE001
        raise OIDCError("OIDC 依赖 PyJWT 未安装（请安装 services/api[auth]）") from exc
    try:
        header = jwt.get_unverified_header(token)
    except Exception as exc:  # noqa: BLE001
        raise OIDCError("令牌格式非法") from exc
    if not isinstance(header, dict):
        raise OIDCError("令牌头非法")
    key = _resolve_oidc_key(token, header, cfg)
    try:
        claims = jwt.decode(
            token, key, algorithms=list(cfg.algorithms), audience=cfg.audience, issuer=cfg.issuer,
            options={"require": ["exp", "sub", "aud", "iss"], "verify_signature": True,
                     "verify_exp": True, "verify_aud": True, "verify_iss": True},
            leeway=cfg.leeway_s,
        )
    except jwt_exc.ExpiredSignatureError as exc:
        raise OIDCError("令牌已过期") from exc
    except jwt_exc.InvalidAudienceError as exc:
        raise OIDCError("令牌 audience 不匹配") from exc
    except jwt_exc.InvalidIssuerError as exc:
        raise OIDCError("令牌 issuer 不匹配") from exc
    except jwt_exc.InvalidSignatureError as exc:
        raise OIDCError("令牌签名无效") from exc
    except jwt_exc.PyJWTError as exc:
        raise OIDCError(f"令牌校验失败：{type(exc).__name__}") from exc

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise OIDCError("令牌缺少 sub")
    role_raw = claims.get(cfg.role_claim)
    if role_raw is None:
        role_raw = claims.get("role")
    if isinstance(role_raw, (list, tuple)):
        role_raw = next((r for r in role_raw if isinstance(r, str)), None)
    role = str(role_raw).strip() if isinstance(role_raw, str) else ""
    if role not in policy.ROLES:
        raise OIDCError("令牌角色不在允许范围")
    tenant_raw = claims.get(cfg.tenant_claim)
    if tenant_raw is None:
        tenant_raw = claims.get("org_id")
    tenant = str(tenant_raw).strip() if isinstance(tenant_raw, str) else ""
    if not tenant:
        raise OIDCError("令牌缺少租户声明")
    display_raw = claims.get(cfg.name_claim)
    if display_raw is None:
        display_raw = claims.get("preferred_username")
    display = str(display_raw).strip() if isinstance(display_raw, str) and display_raw.strip() else sub
    return Principal(user_id=sub.strip(), role=role, tenant_id=tenant, display_name=display)


async def get_principal(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> Principal:
    if cred is None or cred.scheme.lower() != "bearer" or not cred.credentials:
        raise HTTPException(status_code=401, detail="缺少 Bearer Token", headers={"WWW-Authenticate": "Bearer"})
    token = cred.credentials
    cfg: OIDCConfig = getattr(request.app.state, "auth_config", None) or OIDCConfig.from_env()
    if cfg.mode != "oidc":
        principal = request.app.state.tokens.get(token)
        if principal is not None:
            return principal
        if cfg.mode == "token":
            raise HTTPException(status_code=401, detail="无效的访问令牌", headers={"WWW-Authenticate": "Bearer"})
    try:
        return verify_oidc_token(token, cfg)
    except OIDCError as exc:
        detail = "无效的访问令牌" if cfg.mode == "hybrid" else f"无效的访问令牌：{exc}"
        raise HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"}) from None


def record_denial(request: Request, principal: Principal, *, action: str, resource_type: str, resource_id: str | None, reason: str, extra: dict | None = None) -> None:
    """记录越权/拒绝访问审计（失败不阻断主流程）。"""
    metrics.inc_authz_denied(action)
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