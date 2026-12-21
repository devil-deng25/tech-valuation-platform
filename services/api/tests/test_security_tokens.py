"""VALUATION_TOKENS 解析：字段契约与可诊断的启动失败信息。"""
from __future__ import annotations

import json

import pytest
from app.security import Principal, load_tokens


def test_load_tokens_parses_user_id_contract(monkeypatch):
    raw = json.dumps({"tok-admin": {"user_id": "u-ci-admin", "tenant_id": "t-ci", "role": "admin"}})
    monkeypatch.setenv("VALUATION_ENV", "prod")
    monkeypatch.setenv("VALUATION_TOKENS", raw)
    tokens = load_tokens()
    assert tokens == {"tok-admin": Principal(user_id="u-ci-admin", role="admin", tenant_id="t-ci")}


def test_load_tokens_reports_wrong_field_name(monkeypatch):
    raw = json.dumps({"tok-admin": {"subject_id": "u-ci-admin", "tenant_id": "t-ci", "role": "admin"}})
    monkeypatch.setenv("VALUATION_ENV", "prod")
    monkeypatch.setenv("VALUATION_TOKENS", raw)
    with pytest.raises(RuntimeError, match="user_id / role / tenant_id"):
        load_tokens()


def test_load_tokens_rejects_non_object(monkeypatch):
    monkeypatch.setenv("VALUATION_TOKENS", "[]")
    with pytest.raises(RuntimeError, match="非空 JSON 对象"):
        load_tokens()
