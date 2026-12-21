"""LLM 适配器（可选依赖）：统一超时 / 重试 / 熔断 / 降级。

原则（规划文档 §3.1 / §7.1）：
- **模板优先、LLM 兜底**：未配置 `VALUATION_LLM_URL` 时 `get_client()` 返回 None，所有调用方走确定性模板；
- 超时 2s 连接 / 60s 读取（默认），最多重试 2 次（仅超时 / 5xx / 429）；熔断：1 分钟内 5 次失败 → 打开 2 分钟；
- 失败一律上抛 `LLMUnavailable`，由调用方回退模板计划 / 规则版 Critic，并记录告警。
- 测试可注入任意实现 `complete_json(system, user, timeout_s) -> str` 的客户端（如返回非法 JSON 的假客户端）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Protocol

from . import faults


class LLMUnavailable(Exception):
    """LLM 不可用（未配置 / 超时 / 5xx / 429 / 熔断 / 非法 JSON）。"""

    def __init__(self, message: str, *, reason: str = "unavailable") -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


class LLMClient(Protocol):
    def complete_json(self, system: str, user: str, *, timeout_s: float = 30.0) -> str:  # pragma: no cover - 协议
        ...


class CircuitBreaker:
    """简单熔断器：窗口内失败达到阈值即打开一段时间。"""

    def __init__(self, fail_threshold: int = 5, window_s: float = 60.0, open_s: float = 120.0) -> None:
        self.fail_threshold = fail_threshold
        self.window_s = window_s
        self.open_s = open_s
        self._fails: list[float] = []
        self._open_until = 0.0
        self._lock = threading.Lock()

    def check(self) -> None:
        with self._lock:
            if time.monotonic() < self._open_until:
                raise LLMUnavailable("LLM 熔断中（稍后重试）", reason="circuit_open")

    def record_success(self) -> None:
        with self._lock:
            self._fails.clear()

    def record_failure(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._fails = [t for t in self._fails if now - t <= self.window_s]
            self._fails.append(now)
            if len(self._fails) >= self.fail_threshold:
                self._open_until = now + self.open_s
                self._fails.clear()

    def reset(self) -> None:
        with self._lock:
            self._fails.clear()
            self._open_until = 0.0


_BREAKER = CircuitBreaker()


def breaker() -> CircuitBreaker:
    return _BREAKER


class HttpLLMClient:
    """OpenAI 兼容 Chat Completions 客户端（只用标准库，避免新增重依赖）。"""

    def __init__(self, *, url: str, api_key: str = "", model: str = "deepseek-chat", read_timeout_s: float = 60.0) -> None:
        self.url = url
        self.api_key = api_key
        self.model = model
        self.read_timeout_s = read_timeout_s

    def complete_json(self, system: str, user: str, *, timeout_s: float | None = None) -> str:
        timeout = min(self.read_timeout_s, timeout_s or self.read_timeout_s)
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8"))
        return payload["choices"][0]["message"]["content"]


def get_client() -> LLMClient | None:
    """从环境变量构造 LLM 客户端；未配置返回 None（模板优先）。"""
    url = os.environ.get("VALUATION_LLM_URL", "").strip()
    if not url:
        return None
    return HttpLLMClient(
        url=url,
        api_key=os.environ.get("VALUATION_LLM_API_KEY", "").strip(),
        model=os.environ.get("VALUATION_LLM_MODEL", "deepseek-chat").strip() or "deepseek-chat",
    )


def call_json(client: LLMClient | None, system: str, user: str, *, attempts: int = 3, base_delay_s: float = 0.2) -> str:
    """带超时 / 重试 / 熔断 / 故障注入的 JSON 文本调用；失败抛 LLMUnavailable。

    故障注入（AC-02 #4/#5）：
      llm_timeout   模拟每次调用超时
      llm_5xx       模拟 5xx
      llm_bad_json  模拟返回非法 JSON 文本
    """
    if client is None:
        raise LLMUnavailable("未配置 LLM（VALUATION_LLM_URL 为空）", reason="not_configured")
    fc = faults.controller()
    last_err = "unknown"
    for attempt in range(attempts):
        try:
            _BREAKER.check()
            if fc.hit("llm_timeout"):
                raise TimeoutError("llm timeout (fault-injected)")
            if fc.hit("llm_5xx"):
                raise LLMUnavailable("LLM 5xx (fault-injected)", reason="5xx")
            if fc.hit("llm_bad_json"):
                text = "这不是 JSON {oops"
            else:
                text = client.complete_json(system, user)
            _BREAKER.record_success()
            return text
        except LLMUnavailable as exc:
            last_err = exc.reason
            _BREAKER.record_failure()
            if exc.reason in ("circuit_open", "5xx", "timeout"):
                pass
        except (TimeoutError, urllib.error.URLError, OSError, ValueError, KeyError) as exc:
            last_err = type(exc).__name__
            _BREAKER.record_failure()
        if attempt < attempts - 1:
            time.sleep(base_delay_s * (2**attempt))
    raise LLMUnavailable(f"LLM 调用失败（attempts={attempts}, last={last_err}）", reason=last_err)


def parse_json_object(text: str) -> dict[str, Any]:
    """严格解析 JSON 对象；容忍 ```json 围栏；否则抛 LLMUnavailable(reason=bad_json)。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = s.strip("`")
        if s.lower().startswith("json"):
            s = s[4:]
        s = s.strip()
    try:
        obj = json.loads(s)
    except (ValueError, TypeError) as exc:
        raise LLMUnavailable("LLM 返回的不是合法 JSON", reason="bad_json") from exc
    if not isinstance(obj, dict):
        raise LLMUnavailable("LLM 返回的 JSON 不是对象", reason="bad_json")
    return obj