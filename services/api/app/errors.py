"""服务层异常：用于把「依赖不可用」翻译成显式降级响应，而不是 500。

设计原则（对应 AC-02 降级契约）：
- 依赖故障一律 5xx 且带稳定错误码 + Retry-After，绝不泄漏堆栈/内部路径；
- 写操作遵循 fail-closed：审计或存储不可写时，宁可拒绝，也不产生「有业务数据但无审计」的记录；
- 幂等存储不可用时允许业务继续，但必须显式降级标记（X-Idempotency-Degraded）。
"""
from __future__ import annotations


class ServiceUnavailable(Exception):
    """依赖不可用（数据库/审计/幂等存储）。默认 503 + Retry-After。"""

    code = "E3001"
    status_code = 503
    retry_after = "1"

    def __init__(self, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class DbUnavailable(ServiceUnavailable):
    code = "E3001"


class AuditUnavailable(ServiceUnavailable):
    code = "E4001"

    def __init__(self, message: str = "审计不可写，已拒绝本次写操作（fail-closed）", *, details: dict | None = None) -> None:
        super().__init__(message, details=details)


class IdempotencyUnavailable(ServiceUnavailable):
    code = "E4002"

    def __init__(self, message: str = "幂等存储不可用，本次请求按降级策略继续（不做幂等回放）", *, details: dict | None = None) -> None:
        super().__init__(message, details=details)


class CalcTimeout(ServiceUnavailable):
    """计算超出预算：返回 504，并要求调用方重试或缩小输入范围。"""

    code = "E3002"
    status_code = 504
    retry_after = "1"
