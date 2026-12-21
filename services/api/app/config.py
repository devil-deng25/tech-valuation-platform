"""服务配置（环境变量优先，默认值面向本地开发/CI）。"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def app_env() -> str:
    return os.environ.get("VALUATION_ENV", "dev").strip().lower() or "dev"


def db_path() -> Path | str:
    """主库位置：优先 `VALUATION_DB_URL`（postgresql://...），否则 `VALUATION_DB_PATH` 指定的 SQLite 文件。"""
    url = os.environ.get("VALUATION_DB_URL", "").strip()
    if url:
        return url
    return Path(os.environ.get("VALUATION_DB_PATH", str(REPO_ROOT / "var" / "valuation.db"))).expanduser()


def clean_dir() -> Path:
    return Path(os.environ.get("VALUATION_CLEAN_DIR", str(REPO_ROOT / "data" / "clean"))).expanduser()


def params_path() -> Path | None:
    env = os.environ.get("VALUATION_PARAMS_PATH")
    return Path(env).expanduser() if env else None


def calc_budget_ms() -> int:
    """单次计算耗时预算（毫秒）；<=0 表示不限制。超预算返回 504 E3002。"""
    raw = os.environ.get("VALUATION_CALC_BUDGET_MS", "0").strip() or "0"
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def reports_dir() -> Path:
    """报告草稿落盘目录（默认 var/reports，可用 VALUATION_REPORTS_DIR 覆盖）。"""
    raw = os.environ.get("VALUATION_REPORTS_DIR", "").strip()
    base = Path(raw).expanduser() if raw else REPO_ROOT / "var" / "reports"
    return base


def static_dir() -> Path:
    """前端静态资源目录（services/api/static）。"""
    return Path(__file__).resolve().parents[1] / "static"


def tool_rate_limit() -> tuple[int, float]:
    """工具网关限流配置：`VALUATION_TOOL_RATE_LIMIT="limit/window_s"`，默认 120 次 / 60 秒（按 租户×用户×工具）。"""
    raw = os.environ.get("VALUATION_TOOL_RATE_LIMIT", "120/60").strip() or "120/60"
    try:
        lim, win = raw.split("/", 1)
        return max(1, int(lim)), max(1.0, float(win))
    except ValueError:
        return 120, 60.0


def agent_max_steps() -> int:
    raw = os.environ.get("VALUATION_AGENT_MAX_STEPS", "12").strip() or "12"
    try:
        return max(3, int(raw))
    except ValueError:
        return 12


def agent_tool_timeout_ms() -> int:
    raw = os.environ.get("VALUATION_TOOL_TIMEOUT_MS", "5000").strip() or "5000"
    try:
        return max(50, int(raw))
    except ValueError:
        return 5000


def agent_retry_limit() -> int:
    """反思自动修复（重查参数/重算）最大次数。"""
    raw = os.environ.get("VALUATION_REFLECT_RETRY_LIMIT", "2").strip() or "2"
    try:
        return max(0, min(5, int(raw)))
    except ValueError:
        return 2


def object_store_dir() -> Path:
    """对象存储适配器目录（本地文件系统实现；可用于 outbox 补偿测试）。"""
    raw = os.environ.get("VALUATION_OBJECT_STORE_DIR", "").strip()
    return Path(raw).expanduser() if raw else REPO_ROOT / "var" / "objects"