"""服务配置（环境变量优先，默认值面向本地开发/CI）。"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def app_env() -> str:
    return os.environ.get("VALUATION_ENV", "dev").strip().lower() or "dev"


def db_path() -> Path:
    return Path(os.environ.get("VALUATION_DB_PATH", str(REPO_ROOT / "var" / "valuation.db"))).expanduser()


def clean_dir() -> Path:
    return Path(os.environ.get("VALUATION_CLEAN_DIR", str(REPO_ROOT / "data" / "clean"))).expanduser()


def params_path() -> Path | None:
    env = os.environ.get("VALUATION_PARAMS_PATH")
    return Path(env).expanduser() if env else None