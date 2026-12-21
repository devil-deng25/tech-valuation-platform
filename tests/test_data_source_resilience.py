"""AC-02 数据源韧性（规划清单 #1/#2/#3）：上游超时、5xx/429、缺月/schema 破坏。

每类故障重复 3 次（TRIALS），断言「按预期降级」：
- 超时 / 连接错误 / 5xx → 指数退避 + 抖动重试，最多 3 次尝试；
- 429 → 遵守 Retry-After（不超过 MAX_DELAY_S），再重试；
- 其它 4xx → 不重试（重试无意义）；
- 重试耗尽 → FetchError → 主流程降级：**沿用既有快照、不覆盖**，产出标记 data_source_degraded；
- 上游返回空数据 / 缺月 / 5Y 字段缺失 / 数值越界 → SnapshotRejected，绝不覆盖既有快照；
- DQ：缺月 / 非数值 → high 问题；`--strict` 下拒绝发布（不覆盖 params_clean.json）+ 退出码 1。
"""
from __future__ import annotations

import email.message
import importlib.util
import io
import json
import sys
import urllib.error
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TRIALS = (1, 2, 3)


def _load(name: str, file: Path):
    spec = importlib.util.spec_from_file_location(name, str(file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


refresh = _load("refresh_lpr_under_test", ROOT / "scripts" / "refresh_lpr.py")
dq = _load("dq_pipeline_under_test_ac02", ROOT / "scripts" / "run_dq_pipeline.py")

OK_DOC = {"result": {"pages": 1, "data": [{"TRADE_DATE": "2026-11-20", "LPR1Y": 3.0, "LPR5Y": 3.5}]}}


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code: int, headers: dict | None = None) -> urllib.error.HTTPError:
    h = email.message.Message()
    for k, v in (headers or {}).items():
        h[k] = v
    return urllib.error.HTTPError("https://example.invalid", code, "err", h, io.BytesIO(b""))


class _Flaky:
    """按脚本依次抛出异常，抛完后返回成功响应。"""

    def __init__(self, errors: list[BaseException]):
        self.errors = list(errors)
        self.calls = 0

    def __call__(self, req, timeout=20.0):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return _Resp(OK_DOC)


# --------------------------------------------------------------------------- #
# 数据源 #1：超时 → 退避 + 抖动重试，第 3 次成功
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_timeout_retries_with_backoff_and_jitter(trial):
    opener = _Flaky([TimeoutError("read timed out"), TimeoutError("read timed out")])
    sleeps: list[float] = []
    doc = refresh.fetch_json(
        "https://example.invalid/1", opener=opener, sleep=sleeps.append, rng=lambda: 0.0,
    )
    assert doc == OK_DOC
    assert opener.calls == 3
    assert sleeps == [0.25, 0.5]  # base 0.5 * 2^(n-1) * 0.5（rng=0 时取下界）
    # 抖动：rng 取最大时回到 1.0 倍
    sleeps2: list[float] = []
    opener2 = _Flaky([TimeoutError("x")])
    refresh.fetch_json("https://example.invalid/1", opener=opener2, sleep=sleeps2.append, rng=lambda: 1.0)
    assert sleeps2 == [0.5]


# --------------------------------------------------------------------------- #
# 数据源 #2a：5xx → 重试后仍失败 → FetchError（由上层降级）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_5xx_exhausts_three_attempts_then_raises(trial):
    opener = _Flaky([_http_error(502), _http_error(503), _http_error(500)])
    sleeps: list[float] = []
    with pytest.raises(refresh.FetchError) as exc:
        refresh.fetch_json("https://example.invalid/1", opener=opener, sleep=sleeps.append, rng=lambda: 0.5)
    assert exc.value.attempts == 3
    assert opener.calls == 3
    assert len(sleeps) == 2  # 最后一次失败后不再 sleep


# --------------------------------------------------------------------------- #
# 数据源 #2b：429 → 遵守 Retry-After；其它 4xx 不重试
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_429_honours_retry_after(trial):
    opener = _Flaky([_http_error(429, {"Retry-After": "2"})])
    sleeps: list[float] = []
    doc = refresh.fetch_json("https://example.invalid/1", opener=opener, sleep=sleeps.append, rng=lambda: 0.0)
    assert doc == OK_DOC
    assert sleeps == [2.0] and opener.calls == 2


@pytest.mark.parametrize("trial", TRIALS)
def test_other_4xx_is_not_retried(trial):
    opener = _Flaky([_http_error(404)])
    sleeps: list[float] = []
    with pytest.raises(refresh.FetchError) as exc:
        refresh.fetch_json("https://example.invalid/1", opener=opener, sleep=sleeps.append)
    assert exc.value.attempts == 1
    assert sleeps == [] and opener.calls == 1


# --------------------------------------------------------------------------- #
# 数据源 #3：返回非 JSON / 空数据 / 缺月 / 字段缺失 → 拒绝覆盖快照
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", TRIALS)
def test_non_json_body_is_treated_as_transient(trial):
    class _Garbled:
        calls = 0

        def __call__(self, req, timeout=20.0):
            self.calls += 1
            if self.calls < 3:
                r = _Resp({})
                r._b = b"<html>502 Bad Gateway</html>"
                return r
            return _Resp(OK_DOC)

    opener = _Garbled()
    doc = refresh.fetch_json("https://example.invalid/1", opener=opener, sleep=lambda _: None)
    assert doc == OK_DOC and opener.calls == 3


def _good_snapshot() -> dict:
    months = [f"2024-{m:02d}" for m in range(1, 13)]
    return {"series": {m: {"lpr_5y": "0.035"} for m in months}}


@pytest.mark.parametrize("trial", TRIALS)
def test_snapshot_validation_rejects_broken_upstream(trial):
    good = _good_snapshot()
    refresh.validate_snapshot(good, min_months=10)  # 正常基线不抛

    empty = {"series": {}}
    with pytest.raises(refresh.SnapshotRejected):
        refresh.validate_snapshot(empty, min_months=10)

    gap = {"series": {k: v for k, v in good["series"].items() if k != "2024-02"}}
    with pytest.raises(refresh.SnapshotRejected, match="缺月"):
        refresh.validate_snapshot(gap, min_months=10)

    no_field = {"series": {k: dict(v) for k, v in good["series"].items()}}
    del no_field["series"]["2024-03"]["lpr_5y"]
    with pytest.raises(refresh.SnapshotRejected, match="lpr_5y"):
        refresh.validate_snapshot(no_field, min_months=10)

    out_of_range = {"series": {k: dict(v) for k, v in good["series"].items()}}
    out_of_range["series"]["2024-06"]["lpr_5y"] = "0.35"
    with pytest.raises(refresh.SnapshotRejected, match="合理区间"):
        refresh.validate_snapshot(out_of_range, min_months=10)


def test_build_snapshot_skips_pre_reform_rows_and_keeps_lpr_5y():
    """回归：东财返回改革前按日旧 LPR（仅 1Y、5Y 为空）时，2019-08 必须取 08-20 改革首日报价。

    旧实现按月直接覆盖：同月更早的行（LPR5Y=None）会盖掉 08-20 的 5Y 报价，
    导致 validate_snapshot 永远以「2019-08 缺少 lpr_5y」拒收 → 每次 --fetch 都降级。
    """
    rows = [
        {"TRADE_DATE": "2019-09-20 00:00:00", "LPR1Y": 4.20, "LPR5Y": 4.85},
        {"TRADE_DATE": "2019-08-20 00:00:00", "LPR1Y": 4.25, "LPR5Y": 4.85},
        {"TRADE_DATE": "2019-08-16 00:00:00", "LPR1Y": 4.31, "LPR5Y": None},
        {"TRADE_DATE": "2019-08-01 00:00:00", "LPR1Y": 4.31, "LPR5Y": None},
    ]
    snap = refresh.build_snapshot(rows)
    assert snap["series"]["2019-08"] == {"trade_date": "2019-08-20", "lpr_5y": "0.0485", "lpr_1y": "0.0425"}
    assert snap["series"]["2019-09"]["lpr_5y"] == "0.0485"
    refresh.validate_snapshot(snap, min_months=2)  # 不再因 2019-08 缺 5Y 被拒
    # 改革前旧 LPR 行全部被剔除：若只剩 2019-08-16 之类无 5Y 的行，校验仍应拒收
    pre_only = refresh.build_snapshot(rows[2:])
    assert pre_only["series"] == {}


def test_build_snapshot_prefers_row_with_lpr_5y_on_duplicate_month():
    rows = [
        {"TRADE_DATE": "2026-12-21 00:00:00", "LPR1Y": 3.0, "LPR5Y": None},
        {"TRADE_DATE": "2026-12-20 00:00:00", "LPR1Y": 3.0, "LPR5Y": 3.5},
    ]
    snap = refresh.build_snapshot(rows)
    assert snap["series"]["2026-12"]["lpr_5y"] == "0.035"


@pytest.mark.parametrize("trial", TRIALS)
def test_fetch_failure_degrades_to_existing_snapshot_without_overwrite(tmp_path, monkeypatch, trial):
    """端到端：--fetch 抓取失败 → 返回 0、快照字节不变、产出标记降级、写事件日志。"""
    snap = tmp_path / "eastmoney_lpr_snapshot.json"
    snap.write_text(json.dumps({"series": {"2024-01": {"lpr_5y": "0.042"}}}, ensure_ascii=False), encoding="utf-8")
    before = snap.read_bytes()
    base = tmp_path / "legacy.json"
    legacy = json.loads((ROOT / "data" / "raw" / "legacy_params_v1.7.json").read_text(encoding="utf-8"))
    base.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "params_out.json"

    def _boom(*a, **k):
        raise refresh.FetchError("重试 3 次仍失败：TimeoutError", attempts=3)

    monkeypatch.setattr(refresh, "fetch_lpr_pages", _boom)
    monkeypatch.setattr(sys, "argv", ["refresh_lpr.py", "--fetch", "--base", str(base), "--snapshot", str(snap), "--out", str(out)])
    rc = refresh.main()

    assert rc == 0, "上游失败但本地有快照时应降级继续，而非崩溃"
    assert snap.read_bytes() == before, "既有快照不允许被残缺数据覆盖"
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["source"]["data_source_degraded"] is True
    assert "重试 3 次仍失败" in (doc["source"]["data_source_degraded_reason"] or "")
    events = (tmp_path / "data_source_events.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(events) == 1 and json.loads(events[0])["event"] == "DEGRADED_TO_EXISTING_SNAPSHOT"


# --------------------------------------------------------------------------- #
# 数据源 #3（DQ 门禁）：上游缺月 / 非数值 → high 问题 → --strict 拒绝发布
# --------------------------------------------------------------------------- #
def _tampered_raw(tmp_path: Path, mutate) -> Path:
    raw = json.loads((ROOT / "data" / "raw" / "params_v1.8.json").read_text(encoding="utf-8"))
    mutate(raw["params"])
    p = tmp_path / "tampered.json"
    p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.mark.parametrize("trial", TRIALS)
def test_dq_strict_blocks_publish_on_missing_month(tmp_path, monkeypatch, trial):
    def _drop(month: str):
        def _m(params):
            params["price_index"].pop(month.replace("-", "."), None)
        return _m

    raw = _tampered_raw(tmp_path, _drop("2023-06"))
    out_dir = tmp_path / "clean"
    out_dir.mkdir()
    prev_clean = out_dir / "params_clean.json"
    prev_clean.write_text('{"data_version":"params-2026.07.2","sentinel":true}', encoding="utf-8")

    monkeypatch.setattr(sys, "argv", ["run_dq_pipeline.py", "--raw", str(raw), "--out-dir", str(out_dir), "--strict"])
    rc = dq.main()

    assert rc == 1, "--strict 下存在未豁免 high 级问题必须返回非零"
    assert prev_clean.read_text(encoding="utf-8") == '{"data_version":"params-2026.07.2","sentinel":true}', "被拦截时不得覆盖生效参数"
    issues = json.loads((out_dir / "dq_issues.json").read_text(encoding="utf-8"))
    assert issues["summary"]["publish_blocked"] is True
    hits = [i for i in issues["issues"] if i["rule_id"] == "DQ-001" and i["month"] == "2023-06"]
    assert hits and hits[0]["severity"] == "high" and not hits[0]["waived"]


@pytest.mark.parametrize("trial", TRIALS)
def test_dq_strict_blocks_publish_on_non_numeric(tmp_path, monkeypatch, trial):
    raw = _tampered_raw(tmp_path, lambda p: p["lpr_5y"].__setitem__("2022.03", "N/A"))
    out_dir = tmp_path / "clean"
    out_dir.mkdir()
    prev_clean = out_dir / "params_clean.json"
    prev_clean.write_text("ORIGINAL", encoding="utf-8")

    monkeypatch.setattr(sys, "argv", ["run_dq_pipeline.py", "--raw", str(raw), "--out-dir", str(out_dir), "--strict"])
    rc = dq.main()

    assert rc == 1
    assert prev_clean.read_text(encoding="utf-8") == "ORIGINAL"
    issues = json.loads((out_dir / "dq_issues.json").read_text(encoding="utf-8"))
    hits = [i for i in issues["issues"] if i["rule_id"] == "DQ-006" and i["month"] == "2022-03"]
    assert hits and hits[0]["severity"] == "high"


def test_clean_params_still_valid_after_gate_logic():
    """门禁改动不影响正常路径：仓库内 clean 参数可被引擎读取且质量 passed。"""
    doc = json.loads((ROOT / "data" / "clean" / "params_clean.json").read_text(encoding="utf-8"))
    assert doc["quality"]["status"] == "passed"
    assert doc["quality"]["unwaived_issues"] == 0
    issues = json.loads((ROOT / "data" / "clean" / "dq_issues.json").read_text(encoding="utf-8"))
    assert issues["summary"]["publish_blocked"] is False
    # 阈值对象仍是 Decimal
    assert all(isinstance(Decimal(v), Decimal) for v in doc["thresholds"].values())