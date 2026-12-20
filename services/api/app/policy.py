"""声明式权限策略矩阵（角色 × 权限/工具 × 资源 × 对象归属 × 状态）。

AC-04 要求权限矩阵 ≥ 30 条且覆盖「角色 / 工具 / 对象归属 / 状态」四个维度：
- 4 个角色 × 10 项权限 = 40 条基础规则；
- 另加「已确认（confirmed）记录不可再次复核」的状态维度显式拒绝规则 2 条；
- 共 42 条规则，默认拒绝（default-deny）。

安全模块的 ROLE_PERMISSIONS 与 has_permission 均由本矩阵派生，避免两处口径漂移。
"""
from __future__ import annotations

from dataclasses import dataclass

ROLES: tuple[str, ...] = ("analyst", "reviewer", "admin", "viewer")

# (permission, resource, ownership)
PERMISSION_SPECS: list[tuple[str, str, str]] = [
    ("calc:run", "calculation", "any"),
    ("eval:create", "evaluation", "own"),
    ("eval:read:own", "evaluation", "own"),
    ("eval:read:tenant", "evaluation", "tenant"),
    ("eval:review", "evaluation", "tenant"),
    ("audit:read", "audit_log", "tenant"),
    ("dq:read", "dq_issue", "any"),
    ("param:query", "param", "any"),
    ("param:publish", "param", "tenant"),
    ("alert:read", "alert", "tenant"),
]

_ROLE_ALLOW: dict[str, set[str]] = {
    "analyst": {"calc:run", "eval:create", "eval:read:own", "param:query"},
    "reviewer": {"calc:run", "eval:read:tenant", "eval:review", "audit:read", "dq:read", "param:query", "alert:read"},
    "admin": {p for p, _, _ in PERMISSION_SPECS},
    "viewer": {"eval:read:own"},
}


@dataclass(frozen=True)
class PolicyRule:
    role: str
    permission: str
    resource: str
    ownership: str  # any | own | tenant
    status: str  # any | draft | confirmed
    effect: str  # allow | deny


def _build_matrix() -> tuple[PolicyRule, ...]:
    rules: list[PolicyRule] = []
    for role in ROLES:
        for perm, resource, ownership in PERMISSION_SPECS:
            rules.append(
                PolicyRule(
                    role=role,
                    permission=perm,
                    resource=resource,
                    ownership=ownership,
                    status="draft" if perm == "eval:review" else "any",
                    effect="allow" if perm in _ROLE_ALLOW[role] else "deny",
                )
            )
    # 状态维度补充：reviewer/admin 对已确认记录显式拒绝复核（与草稿态允许规则形成状态区分）
    for role in ("reviewer", "admin"):
        rules.append(
            PolicyRule(role=role, permission="eval:review", resource="evaluation", ownership="tenant", status="confirmed", effect="deny")
        )
    return tuple(rules)


POLICY_MATRIX: tuple[PolicyRule, ...] = _build_matrix()


def role_permissions(role: str) -> set[str]:
    """返回角色被授予的权限集合（存在至少一条 allow 规则即视为授予）。"""
    return {r.permission for r in POLICY_MATRIX if r.role == role and r.effect == "allow"}


def decide(role: str, permission: str, *, resource: str | None = None, ownership: str | None = None, status: str | None = None) -> bool:
    """策略决策：默认拒绝；若匹配到显式 deny 规则即拒绝；否则需存在匹配的 allow 规则。"""
    candidates = [
        r for r in POLICY_MATRIX
        if r.role == role
        and r.permission == permission
        and (resource is None or r.resource == resource)
        and (ownership is None or r.ownership in ("any", ownership))
        and (status is None or r.status == "any" or r.status == status)
    ]
    if not candidates:
        return False
    if any(r.effect == "deny" for r in candidates):
        return False
    return any(r.effect == "allow" for r in candidates)