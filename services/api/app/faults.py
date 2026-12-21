"""故障注入控制器（AC-02）。

目标：让「依赖故障 → 预期降级」可被自动化、可重复、可断言，而不是靠人肉演练。

使用方式：
- 进程启动时读环境变量 `VALUATION_FAULTS`（非空即启用）；
- 测试里通过 `create_app(fault_spec="db_locked:2")` 或 `faults.configure()` 注入；
- **生产（VALUATION_ENV=prod）设置该变量会直接抛错拒绝启动**，避免测试后门被带上线。

语法（分号分隔多条，冒号分隔字段）：
    kind[:value][:count]
- `count` 缺省为 `always`（一直生效）；正整数表示「只生效 N 次」，用于命中计数型断言；
- 目前支持的 kind：
    params_io        参数层读失败 → 引擎 E2001（409）
    db_locked        SQLite 写锁超时 → 503 E3001
    db_io            SQLite IO 错误 → 503 E3001
    audit_fail       审计链写入失败 → 503 E4001（fail-closed）
    idem_fail        幂等键写入失败 → 业务继续 + X-Idempotency-Degraded
    alert_hang       告警 Webhook 挂起（不阻塞业务线程）
    calc_slow_ms     计算前注入延迟（value=毫秒），用于验证超时预算与线程池隔离

示例：
    VALUATION_FAULTS="db_locked:2;calc_slow_ms:800:3"
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field

SUPPORTED_KINDS: frozenset[str] = frozenset(
    {
        "params_io", "db_locked", "db_io", "audit_fail", "idem_fail", "alert_hang", "calc_slow_ms",
        # ---- Phase 3 / M1–M4：Agent 编排与外部依赖 ----
        "tool_slow_ms",     # 任意工具执行前延迟 value 毫秒（用于工具超时 E4105）
        "report_fail",      # 报告渲染失败 → REPORT_FAILED（评估结果不回滚）
        "report_slow_ms",   # 报告渲染延迟 value 毫秒（用于报告渲染超时）
        "ocr_fail",         # 文档抽取（OCR）失败 → 提示人工录入
        "llm_timeout",      # LLM 调用超时 → 模板计划 / 规则版 Critic
        "llm_5xx",          # LLM 返回 5xx → 模板计划
        "llm_bad_json",     # LLM 返回非法 JSON → 修复重试 1 次后回退模板
        "agent_crash_step", # 执行到第 value 步前进程硬退出（SIGKILL 级）→ 重启后断点续跑
        "object_store_fail",# 对象存储上传失败 → outbox 补偿
    }
)
ALWAYS = -1


@dataclass
class Rule:
    kind: str
    value: int | None = None
    remaining: int = ALWAYS  # -1 = always
    fired: int = field(default=0)

    def consume(self) -> bool:
        if self.remaining == 0:
            return False
        self.fired += 1
        if self.remaining > 0:
            self.remaining -= 1
        return True


class FaultController:
    """线程安全的注入控制器；规则命中即「一次性/多次」消耗。"""

    def __init__(self, spec: str | None = None) -> None:
        self._rules: dict[str, Rule] = {}
        self._lock = threading.Lock()
        if spec:
            self._parse(spec)

    # ------------------------------------------------------------------ #
    def _parse(self, spec: str) -> None:
        for chunk in spec.replace(",", ";").split(";"):
            item = chunk.strip()
            if not item:
                continue
            parts = [p.strip() for p in item.split(":")]
            kind = parts[0]
            if kind not in SUPPORTED_KINDS:
                raise ValueError(f"未知故障类型 {kind!r}，支持：{sorted(SUPPORTED_KINDS)}")
            value: int | None = None
            count = ALWAYS
            if len(parts) >= 2 and parts[1] not in ("", "always"):
                try:
                    value = int(parts[1])
                except ValueError as exc:  # pragma: no cover - 配置错误
                    raise ValueError(f"故障 {kind} 的 value 必须是整数：{parts[1]!r}") from exc
            if len(parts) >= 3 and parts[2] not in ("", "always"):
                try:
                    count = int(parts[2])
                except ValueError as exc:  # pragma: no cover
                    raise ValueError(f"故障 {kind} 的 count 必须是整数：{parts[2]!r}") from exc
            self._rules[kind] = Rule(kind=kind, value=value, remaining=count)

    # ------------------------------------------------------------------ #
    def enabled(self) -> bool:
        return bool(self._rules)

    def describe(self) -> str:
        with self._lock:
            items = []
            for r in self._rules.values():
                left = "always" if r.remaining == ALWAYS else r.remaining
                items.append(f"{r.kind}:{r.value if r.value is not None else '-'}:{left}")
            return ";".join(items)

    def active(self, kind: str) -> bool:
        """只看是否配置（不消耗）。"""
        with self._lock:
            rule = self._rules.get(kind)
            return bool(rule and rule.remaining != 0)

    def hit(self, kind: str) -> bool:
        """命中即消耗一次；未配置或已耗尽返回 False。"""
        with self._lock:
            rule = self._rules.get(kind)
            if rule is None:
                return False
            return rule.consume()

    def value(self, kind: str) -> int | None:
        with self._lock:
            rule = self._rules.get(kind)
            return rule.value if rule else None

    def consume_value(self, kind: str) -> int | None:
        """命中则返回 value（并消耗一次），否则 None。用于 calc_slow_ms 这类带参数的故障。"""
        with self._lock:
            rule = self._rules.get(kind)
            if rule is None or rule.remaining == 0:
                return None
            if not rule.consume():
                return None
            return rule.value

    def reset(self) -> None:
        with self._lock:
            self._rules.clear()


# 进程级单例：db/security 等底层模块无需依赖 FastAPI 即可取到注入状态
_CONTROLLER = FaultController()
_LOCK = threading.Lock()


def configure(spec: str | None, *, env: str | None = None) -> FaultController:
    """按环境变量与新规格重建全局控制器（生产环境禁止启用）。"""
    resolved_env = (env if env is not None else os.environ.get("VALUATION_ENV", "dev")).strip().lower() or "dev"
    spec = (spec if spec is not None else os.environ.get("VALUATION_FAULTS")) or ""
    if spec and resolved_env == "prod":
        raise RuntimeError(
            "VALUATION_FAULTS 在 VALUATION_ENV=prod 下被禁止：故障注入仅允许在 dev/staging/CI 使用"
        )
    with _LOCK:
        global _CONTROLLER
        _CONTROLLER = FaultController(spec)
        return _CONTROLLER


def controller() -> FaultController:
    return _CONTROLLER


def reset() -> None:
    _CONTROLLER.reset()
