"""限流后端（P1-5）：Redis 滑动窗口（多 worker 共享）+ 进程内滑动窗口降级。

- 未配置 `VALUATION_REDIS_URL`：使用进程内 `SlidingWindowLimiter`（单 worker / 本地开发）；
- 配置 `VALUATION_REDIS_URL`：使用 Redis ZSET + Lua 原子滑动窗口（时间取 Redis `TIME`，多 worker 无时钟偏差）；
- Redis 连接失败或运行期抖动：自动降级到进程内限流器（fail-open 限流，不阻断业务），
  每次降级计入 `valuation_rate_limit_degraded_total{reason}` 并输出结构化告警日志；
- `reset()` 供测试/运维清零（Redis 实现会删除本实例创建过的 key）。
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Any

from . import metrics

logger = logging.getLogger("valuation.limiter")

# KEYS[1]=限流 key；ARGV[1]=窗口毫秒；ARGV[2]=上限；ARGV[3]=唯一成员；ARGV[4]=当前毫秒时间戳
# 返回 {allowed(1/0), retry_after_ms}
_LUA_SLIDING_WINDOW = """
local key = KEYS[1]
local window_ms = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local member = ARGV[3]
local now_ms = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, 0, now_ms - window_ms)
local count = redis.call('ZCARD', key)
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local retry_ms = window_ms
  if oldest[2] then
    retry_ms = window_ms - (now_ms - tonumber(oldest[2]))
  end
  if retry_ms < 0 then retry_ms = 0 end
  return {0, retry_ms}
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return {1, 0}
"""


class SlidingWindowLimiter:
    """进程内滑动窗口限流器（租户×用户×工具 维度）。"""

    backend = "memory"

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_s: float) -> tuple[bool, float]:
        now = time.monotonic()
        with self._lock:
            dq = self._hits[key]
            while dq and now - dq[0] > window_s:
                dq.popleft()
            if len(dq) >= limit:
                return False, max(0.0, window_s - (now - dq[0]))
            dq.append(now)
            return True, 0.0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class RedisSlidingWindowLimiter:
    """Redis 共享滑动窗口限流器；异常时降级到进程内限流器。"""

    backend = "redis"

    def __init__(self, client: Any, *, prefix: str = "valuation:rl:", fallback: SlidingWindowLimiter | None = None) -> None:
        self._client = client
        self._prefix = prefix
        self._fallback = fallback or SlidingWindowLimiter()
        self._lock = threading.Lock()
        self._keys: set[str] = set()
        self._last_warn = 0.0
        self.degraded_count = 0

    def allow(self, key: str, limit: int, window_s: float) -> tuple[bool, float]:
        rkey = f"{self._prefix}{key}"
        try:
            now_ms = int(time.time() * 1000)
            raw = self._client.eval(
                _LUA_SLIDING_WINDOW, 1, rkey, int(max(1.0, window_s) * 1000), int(limit), uuid.uuid4().hex, now_ms
            )
            allowed = bool(int(raw[0]))
            retry_ms = float(raw[1]) if len(raw) > 1 else 0.0
            with self._lock:
                self._keys.add(rkey)
            return allowed, max(0.0, retry_ms) / 1000.0
        except Exception as exc:  # noqa: BLE001 - 限流依赖故障 → 降级，不阻断业务
            self.degraded_count += 1
            metrics.inc_rate_limit_degraded("redis_error")
            now = time.monotonic()
            if now - self._last_warn > 10.0:
                self._last_warn = now
                logger.warning("RATE_LIMIT_DEGRADED reason=redis_error err=%s action=fallback_memory", type(exc).__name__)
            return self._fallback.allow(key, limit, window_s)

    def reset(self) -> None:
        with self._lock:
            keys = list(self._keys)
            self._keys.clear()
        for k in keys:
            try:
                self._client.delete(k)
            except Exception:  # pragma: no cover
                pass
        self._fallback.reset()


def build_limiter(redis_url: str | None = None, client: Any | None = None) -> Any:
    """按环境变量 `VALUATION_REDIS_URL` 构建限流器；不可用时自动降级为进程内实现。"""
    if client is not None:
        return RedisSlidingWindowLimiter(client)
    url = (redis_url if redis_url is not None else os.environ.get("VALUATION_REDIS_URL", "")).strip()
    if not url:
        return SlidingWindowLimiter()
    try:
        import redis  # type: ignore

        c = redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5, decode_responses=True)
        c.ping()
        return RedisSlidingWindowLimiter(c)
    except Exception as exc:  # noqa: BLE001
        metrics.inc_rate_limit_degraded("connect_failed")
        logger.warning("RATE_LIMIT_DEGRADED reason=connect_failed err=%s action=fallback_memory", type(exc).__name__)
        return SlidingWindowLimiter()


__all__ = ["SlidingWindowLimiter", "RedisSlidingWindowLimiter", "build_limiter"]