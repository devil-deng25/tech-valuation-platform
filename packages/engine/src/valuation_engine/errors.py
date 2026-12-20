"""引擎错误类型（带错误码，API 层直接映射为结构化错误响应）。"""
from __future__ import annotations


class EngineError(Exception):
    """所有业务可预期错误的基类。"""

    def __init__(self, code: str, message: str, field: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.details = details or {}

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "field": self.field,
            "details": self.details,
        }


class InputValidationError(EngineError):
    """输入不合法（E1001 必填缺失 / E1002 校验不通过）。"""

    def __init__(self, message: str, field: str | None = None, code: str = "E1002", details: dict | None = None):
        super().__init__(code, message, field, details)


class DataUnavailableError(EngineError):
    """参数数据问题：E2002 数据过期 / E2003 数据缺失。"""

    def __init__(self, message: str, field: str | None = None, code: str = "E2003", details: dict | None = None):
        super().__init__(code, message, field, details)