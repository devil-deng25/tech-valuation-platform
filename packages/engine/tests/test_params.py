"""参数仓库单元测试：精确月份、格式归一、缺失报错。"""
from __future__ import annotations

from decimal import Decimal

import pytest
from valuation_engine import DataUnavailableError, get_default_store
from valuation_engine.params import ParamStore


def test_default_store_coverage():
    store = get_default_store()
    assert store.data_version == "params-2026.07.2"
    assert store.available_range("price_index") == ("2014-01", "2026-07")
    assert store.available_range("lpr_5y") == ("2014-01", "2026-07")
    assert store.available_range("nuclear") == ("2014-01", "2026-06")
    assert store.get_exact("price_index", "2026-07") == Decimal("100.5")
    assert store.get_exact("price_index", "2026.07") == Decimal("100.5")  # 兼容点号格式


def test_nuclear_returns_decimal_fields():
    store = get_default_store()
    v = store.get_exact("nuclear", "2024-05")
    assert set(v.keys()) == {"convert", "license", "equity"}
    assert all(isinstance(x, Decimal) for x in v.values())


def test_missing_month_raises_e2003():
    store = get_default_store()
    with pytest.raises(DataUnavailableError) as ei:
        store.get_exact("price_index", "2026-12")
    assert ei.value.code == "E2003"


def test_store_missing_file_raises_e2001(tmp_path):
    from valuation_engine.errors import EngineError

    with pytest.raises(EngineError) as ei:
        ParamStore(tmp_path / "nope.json")
    assert ei.value.code == "E2001"
