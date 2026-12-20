"""数据清洗流水线测试：旧版 LPR 异常检出、修正版验证、豁免机制与数据血缘。"""
from __future__ import annotations

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, file: Path):
    spec = importlib.util.spec_from_file_location(name, str(file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


dq = _load("dq_pipeline_under_test", ROOT / "scripts" / "run_dq_pipeline.py")


def _run(raw_rel: str):
    payload = json.loads((ROOT / raw_rel).read_text(encoding="utf-8"))
    thresholds = {k: Decimal(v) for k, v in dq.DEFAULTS.items()}
    clean, issues, notes = dq.run_dq(payload["params"], thresholds)
    return payload, clean, issues, notes


def test_legacy_raw_detects_lpr_anomaly_and_nuclear_volatility():
    _, _, issues, _ = _run("data/raw/legacy_params_v1.7.json")
    high = [i for i in issues if i["severity"] == "high"]
    assert len(high) == 1
    assert high[0]["rule_id"] == "DQ-002" and high[0]["dataset"] == "lpr_5y" and high[0]["month"] == "2024-01"
    medium = [i for i in issues if i["severity"] == "medium"]
    assert len(medium) == 9
    assert all(i["rule_id"] == "DQ-005" and i["dataset"] == "nuclear" for i in medium)


def test_corrected_params_v18_eliminates_high_issue():
    _, clean, issues, _ = _run("data/raw/params_v1.8.json")
    assert [i for i in issues if i["severity"] == "high"] == []
    assert len(issues) == 9
    assert all(i["rule_id"] == "DQ-005" and i["dataset"] == "nuclear" for i in issues)
    # 修正后的 3 个月份
    assert clean["lpr_5y"]["2024-01"] == "0.042"
    assert clean["lpr_5y"]["2024-02"] == "0.0395"
    assert clean["lpr_5y"]["2024-09"] == "0.0385"
    # 2019-08 之前保留贷款基准利率口径
    assert clean["lpr_5y"]["2014-01"] == "0.0485"


def test_waivers_mark_matching_issues_only():
    _, _, issues, _ = _run("data/raw/params_v1.8.json")
    waivers = dq.load_waivers(ROOT / "data" / "quality" / "dq_waivers.json")
    assert len(waivers) == 9
    dq.apply_waivers(issues, waivers)
    assert all(i["waived"] is True for i in issues)
    assert all(i["waiver"]["approved_by"] == "data-review" for i in issues)

    # 不匹配的规则不应被豁免
    fake = [{"rule_id": "DQ-002", "severity": "high", "dataset": "lpr_5y", "month": "2024-01"}]
    dq.apply_waivers(fake, waivers)
    assert fake[0]["waived"] is False


def test_clean_quality_passed_and_lineage():
    clean_doc = json.loads((ROOT / "data" / "clean" / "params_clean.json").read_text(encoding="utf-8"))
    assert clean_doc["data_version"] == "params-2026.07.2"
    q = clean_doc["quality"]
    assert q["status"] == "passed"
    assert q["unwaived_issues"] == 0 and q["waived_issues"] == 9
    assert clean_doc["source"]["lpr_rule"].startswith("2019-08 起替换")
    assert len(clean_doc["source"]["corrections"]) == 3


def test_lpr_snapshot_provenance():
    snap = json.loads((ROOT / "data" / "raw" / "eastmoney_lpr_snapshot.json").read_text(encoding="utf-8"))
    assert snap["source"]["months"] >= 88
    assert snap["series"]["2024-01"]["lpr_5y"] == "0.042"
    assert snap["series"]["2024-02"]["lpr_5y"] == "0.0395"
    assert snap["series"]["2024-09"]["lpr_5y"] == "0.0385"
    raw18 = json.loads((ROOT / "data" / "raw" / "params_v1.8.json").read_text(encoding="utf-8"))
    corrections = raw18["source"]["corrections"]
    assert {c["month"] for c in corrections} == {"2024-01", "2024-02", "2024-09"}