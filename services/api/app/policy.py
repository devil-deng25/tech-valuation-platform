"""声明式权限策略矩阵（角色 × 权限/工具 × 资源 × 对象归属 × 状态）。

AC-04 要求权限矩阵 ≥ 30 条且覆盖「角色 / 工具 / 对象归属 / 状态」四个维度：
- 6 个角色（analyst / reviewer / approver / admin / viewer / auditor，见规划文档 6.2）
- × N 项权限/工具（Phase 3 新增 Agent 编排与工具网关权限）逐条给出 allow / deny；
- 另加「已确认（confirmed）记录不可再次复核」的状态维度显式拒绝规则 2 条；
- 默认拒绝（default-deny）。

安全模块的 ROLE_PERMISSIONS 与 has_permission 均由本矩阵派生，避免两处口径漂移。
"""
from __future__ import annotations

from dataclasses import dataclass

ROLES: tuple[str, ...] = ("analyst", "reviewer", "approver", "admin", "viewer", "auditor")

# (permission, resource, ownership)
PERMISSION_SPECS: list[tuple[str, str, str]] = [
    # ---- Phase 1 基础权限（保持原口径）----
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
    # ---- Phase 3：Agent 编排与工具网关 ----
    ("agent:run", "agent_run", "own"),
    ("agent:read:own", "agent_run", "own"),
    ("agent:read:tenant", "agent_run", "tenant"),
    ("tool:input_validate", "tool", "any"),
    ("tool:param_query", "tool", "any"),
    ("tool:valuation_calc", "tool", "any"),
    ("tool:compliance_check", "tool", "any"),
    ("tool:reflect_check", "tool", "any"),
    ("tool:history_query", "tool", "any"),
    ("tool:report_render", "tool", "tenant"),
    ("tool:doc_extract", "tool", "own"),
    ("tool:param_publish", "tool", "tenant"),
    ("report:read:own", "report", "own"),
    ("report:read", "report", "tenant"),
    ("eval:approve", "evaluation", "tenant"),
    ("param:approve", "param", "tenant"),
    ("tool_call:read", "tool_call_log", "tenant"),
    # ---- P1-8：死信重放（高权限运维动作，仅 admin） ----
    ("dead_letter:replay", "dead_letter", "tenant"),
]

_READ_TOOLS = {
    "tool:input_validate",
    "tool:param_query",
    "tool:compliance_check",
    "tool:reflect_check",
    "tool:history_query",
}

_ROLE_ALLOW: dict[str, set[str]] = {
    "analyst": {
        "calc:run", "eval:create", "eval:read:own", "param:query",
        "agent:run", "agent:read:own", "report:read:own",
        "tool:valuation_calc", "tool:report_render", "tool:doc_extract",
        *_READ_TOOLS,
    },
    "reviewer": {
        "calc:run", "eval:read:tenant", "eval:review", "audit:read", "dq:read", "param:query", "alert:read",
        "agent:read:tenant", "report:read", "tool_call:read",
        "tool:valuation_calc", "tool:report_render",
        *_READ_TOOLS,
    },
    "approver": {
        "calc:run", "eval:read:tenant", "eval:approve", "audit:read", "dq:read", "param:query", "alert:read",
        "agent:read:tenant", "report:read", "tool_call:read",
        "tool:report_render", *_READ_TOOLS,
    },
    "admin": {p for p, _, _ in PERMISSION_SPECS},
    "viewer": {"eval:read:own", "report:read:own", "agent:read:own"},
    "auditor": {
        "audit:read", "tool_call:read", "eval:read:tenant", "report:read",
        "dq:read", "alert:read", "agent:read:tenant",
    },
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