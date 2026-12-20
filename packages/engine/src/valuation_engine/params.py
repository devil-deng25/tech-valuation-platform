"""参数仓库：加载数据清洗流水线产出的 clean 参数集，提供精确月份查询。

设计原则：
- 只做「精确月份」查询；缺失即抛 E2003，过期由调用方决定是否允许 stale（并留痕）。
- 不联网、不猜值、不静默回退。
"""
from __future__ import annotations

import json
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Optional

from .errors import DataUnavailableError, EngineError
from .months import normalize_month

KNOWN_DATASETS = ("price_index", "lpr_5y", "nuclear")
NUCLEAR_FIELDS = ("convert", "license", "equity")


def default_params_path() -> Path:
    import os

    env = os.environ.get("VALUATION_PARAMS_PATH")
    if env:
        return Path(env).expanduser().resolve()
    # packages/engine/src/valuation_engine/params.py -> repo root
    root = Path(__file__).resolve().parents[4]
    return root / "data" / "clean" / "params_clean.json"


class ParamStore:
    def __init__(self, path: Optional[str | Path] = None):
        self.path = Path(path).expanduser().resolve() if path else default_params_path()
        if not self.path.exists():
            raise EngineError(
                "E2001",
                f"参数数据文件不存在：{self.path}。请先运行 scripts/run_dq_pipeline.py 生成 clean 参数集。",
            )
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.data_version: str = payload.get("data_version") or "unknown"
        self.meta: dict = payload.get("meta", {})
        raw_params: dict = payload.get("params", {})
        self._series: dict[str, dict] = {}
        for ds in KNOWN_DATASETS:
            series = raw_params.get(ds) or {}
            self._series[ds] = self._normalize_series(ds, series)

    @staticmethod
    def _normalize_series(dataset: str, series: dict) -> dict:
        out: dict[str, object] = {}
        for k, v in series.items():
            month = normalize_month(str(k))
            if dataset == "nuclear":
                if not isinstance(v, dict) or any(f not in v for f in NUCLEAR_FIELDS):
                    raise EngineError("E2001", f"nuclear 参数 {month} 缺少字段 {NUCLEAR_FIELDS}")
                out[month] = {f: Decimal(str(v[f])) for f in NUCLEAR_FIELDS}
            else:
                out[month] = Decimal(str(v))
        return out

    def available_range(self, dataset: str) -> tuple[str, str]:
        series = self._series.get(dataset)
        if not series:
            raise DataUnavailableError(f"参数集 {dataset} 为空", code="E2003", field=dataset)
        keys = sorted(series)
        return keys[0], keys[-1]

    def has_month(self, dataset: str, month: str) -> bool:
        return normalize_month(month) in self._series.get(dataset, {})

    def get_exact(self, dataset: str, month: str):
        month = normalize_month(month)
        val = self._series.get(dataset, {}).get(month)
        if val is None:
            earliest, latest = self.available_range(dataset)
            raise DataUnavailableError(
                f"参数 {dataset} 缺失月份 {month}（可用范围 {earliest} ~ {latest}）",
                code="E2003",
                field=dataset,
                details={"dataset": dataset, "month": month, "available": [earliest, latest]},
            )
        return val


@lru_cache(maxsize=8)
def _cached_store(path_str: str) -> ParamStore:
    return ParamStore(path_str)


def get_default_store(path: Optional[str | Path] = None) -> ParamStore:
    p = Path(path).expanduser().resolve() if path else default_params_path()
    return _cached_store(str(p))