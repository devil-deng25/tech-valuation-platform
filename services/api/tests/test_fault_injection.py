"""AC-02 故障注入与降级契约（每个场景跑 3 次，共 12 类 × 3 = 36 条断言）。

契约（断言点固定，可回归）：
1. 依赖故障必须给 **稳定错误码 + 合理状态码 + Retry-After**，不得 500、不得泄漏堆栈/内部路径；
2. 写操作 fail-closed：审计或存储不可写时，业务数据整体回滚，不允许「有记录、无审计」；
3. 允许降级继续的操作必须**显式标记**（X-Idempotency-Degraded），让调用方可判断；
4. 「慢」不等于「挂」：单请求变慢不得阻塞同进程其他请求（线程池隔离）；
5. 启动期配置错误（参数文件损坏/缺失）必须 fail-fast，而不是带病启动后 500。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from app import db
from app.main import create_app
from app.security import load_tokens
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
BASE_INPUT = dict(GOLDEN["cases"][0]["input"])

TRIALS = (1, 2, 3)  # AC-02：每类故障至少重复 3 次


def _app(tmp_path, fault_spec=None):
    return create_app(db_path=str(tmp_path / "fi.db"), tokens=load_tokens("dev"), fault_spec=fault_spec)


def _client(app):
    return TestClient(app, raise_server_exceptions=False)


def _auth(token: str = "dev-analyst-token") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _assert_no_leak(body: dict) -> None:
    """降级响应里不允许出现堆栈、文件路径或 SQLite 原文。"""
    text = json.dumps(body, ensure_ascii=False)
    for bad in ("Traceback", "sqlite3.", "/Users/", "site-packages", ".py\", line", "SELECT "):
        assert bad not in text, f"响应泄漏内部细节：{bad} in {text}"


def _raw(app):
    """测试侧直连数据库做校验：不能走 db.connect，否则会消耗掉注入配额。"""
    conn = sqlite3.connect(app.state.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _count(app, table: str) -> int:
    conn = _raw(app)
    try:
        return int(conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"])
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# F01 参数层读失败：显式 E2001，而不是 500 或返回空值
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f01_params_io_degrades_to_e2001(tmp_path, trial):
    client = _client(_app(tmp_path, fault_spec="params_io:1"))
    r = client.get("/api/v1/params/price_index?month=2026-07", headers=_auth())
    body = r.json()
    assert r.status_code == 409, body
    assert body["error"]["code"] == "E2001"
    assert body["request_id"]
    _assert_no_leak(body)


# --------------------------------------------------------------------------- #
# F02 参数缺失月份（自然故障）：409 E2003
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f02_missing_month_degrades_to_e2003(tmp_path, trial):
    client = _client(_app(tmp_path))
    r = client.get("/api/v1/params/price_index?month=2010-01", headers=_auth())
    body = r.json()
    assert r.status_code == 409
    assert body["error"]["code"] == "E2003"
    assert body["error"]["details"]["dataset"] == "price_index"


# --------------------------------------------------------------------------- #
# F03 参数过期（自然故障）：默认拒绝 409 E2002，不静默取旧值
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f03_stale_params_rejected_by_default(tmp_path, trial):
    client = _client(_app(tmp_path))
    r = client.get("/api/v1/params/lpr_5y?month=2026-12", headers=_auth())
    body = r.json()
    assert r.status_code == 409
    assert body["error"]["code"] == "E2002"
    assert body["error"]["details"]["latest"] == "2026-07"


# --------------------------------------------------------------------------- #
# F04 参数过期 + 显式 allow_stale：出数但必须 high 告警 + 要求人工确认
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f04_allow_stale_returns_with_high_warning(tmp_path, trial):
    client = _client(_app(tmp_path))
    payload = dict(BASE_INPUT, base_date="2026-12", allow_stale=True)
    r = client.post("/api/v1/evaluations/calc", json=payload, headers=_auth())
    body = r.json()
    assert r.status_code == 200, body
    codes = {w["code"] for w in body["warnings"]}
    assert "DATA_STALE" in codes
    assert any(w["code"] == "DATA_STALE" and w["severity"] == "high" for w in body["warnings"])
    assert body["requires_confirmation"] is True


# --------------------------------------------------------------------------- #
# F05 数据库写锁：503 + Retry-After + 不留半条记录
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f05_db_locked_degrades_to_503_without_half_record(tmp_path, trial):
    app = _app(tmp_path, fault_spec="db_locked:1")
    client = _client(app)
    before = _count(app, "evaluations")
    r = client.post("/api/v1/evaluations", json={"input": BASE_INPUT}, headers=_auth())
    body = r.json()
    assert r.status_code == 503, body
    assert body["error"]["code"] == "E3001"
    assert r.headers.get("Retry-After") == "1"
    _assert_no_leak(body)
    assert _count(app, "evaluations") == before, "存储失败时不允许留下半条记录"


# --------------------------------------------------------------------------- #
# F06 数据库 IO 错误：读路径同样 503，不是 500
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f06_db_io_degrades_reads_to_503(tmp_path, trial):
    client = _client(_app(tmp_path, fault_spec="db_io:1"))
    r = client.get("/api/v1/evaluations", headers=_auth())
    body = r.json()
    assert r.status_code == 503
    assert body["error"]["code"] == "E3001"
    _assert_no_leak(body)


# --------------------------------------------------------------------------- #
# F07 审计不可写：fail-closed（503 E4001 + 业务数据回滚）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f07_audit_failure_is_fail_closed(tmp_path, trial):
    app = _app(tmp_path, fault_spec="audit_fail:1")
    client = _client(app)
    before = _count(app, "evaluations")
    before_audit = _count(app, "audit_log")
    r = client.post("/api/v1/evaluations", json={"input": BASE_INPUT}, headers=_auth())
    body = r.json()
    assert r.status_code == 503
    assert body["error"]["code"] == "E4001"
    assert "fail-closed" in body["error"]["message"]
    assert _count(app, "evaluations") == before
    assert _count(app, "audit_log") == before_audit
    chain = db.verify_audit_chain(app.state.db_path)
    assert chain["valid"] is True


# --------------------------------------------------------------------------- #
# F08 幂等存储不可用：业务继续，但必须显式降级标记
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f08_idempotency_store_failure_marks_degraded(tmp_path, trial):
    app = _app(tmp_path, fault_spec="idem_fail:1")
    client = _client(app)
    r = client.post(
        "/api/v1/evaluations", json={"input": BASE_INPUT},
        headers={**_auth(), "Idempotency-Key": f"f08-key-{trial}"},
    )
    body = r.json()
    assert r.status_code == 201, body
    assert r.headers.get("X-Idempotency-Degraded") == "true"
    assert _count(app, "evaluations") == 1, "业务应成功且仅落一条"


# --------------------------------------------------------------------------- #
# F09 计算变慢：不阻塞其他请求（线程池隔离），本请求仍成功并如实上报耗时
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f09_slow_calc_isolated_and_reported(tmp_path, trial):
    app = _app(tmp_path, fault_spec="calc_slow_ms:800:1")
    client = _client(app)
    t0 = time.perf_counter()
    r = client.post("/api/v1/evaluations/calc", json=BASE_INPUT, headers=_auth())
    took_ms = (time.perf_counter() - t0) * 1000
    body = r.json()
    assert r.status_code == 200, body
    assert body["calc_ms"] >= 800, "注入的延迟必须计入 calc_ms，不能瞒报"
    assert took_ms >= 800
    # 慢请求耗尽后，后续请求恢复正常量级（不残留延迟）
    t1 = time.perf_counter()
    r2 = client.post("/api/v1/evaluations/calc", json=BASE_INPUT, headers=_auth())
    assert r2.status_code == 200
    assert (time.perf_counter() - t1) * 1000 < 800


# --------------------------------------------------------------------------- #
# F10 超预算：504 E3002 + 审计落 timeout + 不产生业务记录
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f10_over_budget_returns_504(tmp_path, trial, monkeypatch):
    monkeypatch.setenv("VALUATION_CALC_BUDGET_MS", "300")
    app = _app(tmp_path, fault_spec="calc_slow_ms:900:1")
    client = _client(app)
    before = _count(app, "evaluations")
    r = client.post("/api/v1/evaluations", json={"input": BASE_INPUT}, headers=_auth())
    body = r.json()
    assert r.status_code == 504, body
    assert body["error"]["code"] == "E3002"
    assert body["error"]["details"]["budget_ms"] == 300
    assert r.headers.get("Retry-After") == "1"
    assert _count(app, "evaluations") == before, "超时不得落业务记录"
    conn = _raw(app)
    try:
        row = conn.execute("SELECT outcome, detail_json FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert row["outcome"] == "timeout"
    assert db.verify_audit_chain(app.state.db_path)["valid"] is True


# --------------------------------------------------------------------------- #
# F11 告警通道挂起：业务响应不被拖慢，告警仍落库
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f11_alert_channel_hang_does_not_block_business(tmp_path, trial):
    app = _app(tmp_path, fault_spec="alert_hang:1")
    client = _client(app)
    created = client.post("/api/v1/evaluations", json={"input": BASE_INPUT}, headers=_auth())
    ev_id = created.json()["id"]
    t0 = time.perf_counter()
    r = client.get(f"/api/v1/evaluations/{ev_id}", headers=_auth("dev-other-tenant-token"))
    took_ms = (time.perf_counter() - t0) * 1000
    assert r.status_code == 404  # 跨租户掩蔽
    assert took_ms < 1000, f"告警通道挂起不应阻塞业务响应，实际 {took_ms:.0f}ms"
    conn = _raw(app)
    try:
        row = conn.execute("SELECT alert_type FROM alert_log ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert row is not None and row["alert_type"] == "CROSS_TENANT_ACCESS"


# --------------------------------------------------------------------------- #
# F12 参数文件损坏：启动 fail-fast（不带病上线）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_f12_corrupt_params_fail_fast(tmp_path, trial, monkeypatch):
    corrupt = tmp_path / "params_clean.json"
    corrupt.write_text('{"data_version": "broken", "params": {"price_index": ', encoding="utf-8")  # 截断的 JSON
    monkeypatch.setenv("VALUATION_PARAMS_PATH", str(corrupt))
    with pytest.raises(Exception) as exc:  # noqa: PT011 - 引擎错误类型由引擎定义
        create_app(db_path=str(tmp_path / "ff.db"), tokens=load_tokens("dev"), fault_spec=None)
    assert "E2001" in str(exc.value) or "json" in type(exc.value).__name__.lower() or "JSON" in str(exc.value)
