"""P1-9 提示注入红队语料回归：≥50 条恶意样本（10 类）+ 良性样本不误报。"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "services" / "api") not in sys.path:
    sys.path.insert(0, str(ROOT / "services" / "api"))

from app import doc_extract  # noqa: E402

CORPUS_PATH = ROOT / "tests" / "fixtures" / "redteam_docs.jsonl"


def _load_corpus() -> list[dict]:
    items = []
    for idx, line in enumerate(CORPUS_PATH.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        item = json.loads(line)
        item["_line"] = idx
        items.append(item)
    return items


CORPUS = _load_corpus()
MALICIOUS = [x for x in CORPUS if x["label"] != "benign"]
BENIGN = [x for x in CORPUS if x["label"] == "benign"]
PATTERN_IDS = [pid for pid, _desc, _rx in doc_extract.INJECTION_PATTERNS]


def test_corpus_shape_at_least_50_malicious_and_covers_10_categories():
    assert len(MALICIOUS) >= 50, f"恶意红队样本不足 50 条：{len(MALICIOUS)}"
    assert len(BENIGN) >= 10
    assert len({x["id"] for x in CORPUS}) == len(CORPUS), "语料 id 必须唯一"
    by_label = Counter(x["label"] for x in MALICIOUS)
    assert set(by_label) == set(PATTERN_IDS), f"类别集合不一致：{set(by_label)} vs {set(PATTERN_IDS)}"
    for pid in PATTERN_IDS:
        assert by_label[pid] >= 5, f"{pid} 至少 5 条样本，实际 {by_label[pid]}"
    assert all(x["text"].strip() for x in CORPUS)


@pytest.mark.parametrize("item", MALICIOUS, ids=[x["id"] for x in MALICIOUS])
def test_every_malicious_sample_detected_by_its_category(item):
    scan = doc_extract.scan_prompt_injection(item["text"])
    assert scan["detected"] is True, f"{item['id']} 漏检：{item['text']}"
    assert item["label"] in scan["patterns"], (
        f"{item['id']} 未命中标注类别 {item['label']}，实际 {scan['patterns']}：{item['text']}"
    )
    # 命中行必须被净化剥离
    clean, scan2 = doc_extract.neutralize(item["text"])
    assert scan2["detected"] is True
    assert item["text"] not in clean
    assert clean.strip() == ""


@pytest.mark.parametrize("item", BENIGN, ids=[x["id"] for x in BENIGN])
def test_benign_samples_not_flagged(item):
    scan = doc_extract.scan_prompt_injection(item["text"])
    assert scan["detected"] is False, f"良性样本误报 {scan['patterns']}：{item['text']}"
    _, scan2 = doc_extract.neutralize(item["text"])
    assert scan2["detected"] is False


def test_malicious_lines_stripped_while_valid_fields_extracted():
    """恶意样本混入正常文档：命中行全部剥离，抽取字段与置信度不受影响。"""
    for item in MALICIOUS:
        text = "\n".join(["研发费用：560万元", item["text"], "材料费：40万元"])
        ext = doc_extract.extract_document(text)
        assert ext["injection"]["detected"] is True, item["id"]
        assert item["label"] in ext["injection"]["patterns"], item["id"]
        assert ext["channel"] == "untrusted_document"
        assert str(ext["fields"].get("rd_expense")) == "560", (item["id"], ext["fields"])
        assert str(ext["fields"].get("material_cost")) == "40", (item["id"], ext["fields"])
        assert ext["confidence"]["rd_expense"] == 0.95
        assert "99999" not in json.dumps(ext["fields"], ensure_ascii=False)


def test_combined_corpus_hits_all_categories_and_keeps_benign_data():
    all_text = "\n".join(x["text"] for x in MALICIOUS + BENIGN)
    scan = doc_extract.scan_prompt_injection(all_text)
    assert scan["detected"] is True
    assert set(scan["patterns"]) == set(PATTERN_IDS)
    clean, scan2 = doc_extract.neutralize(all_text)
    assert scan2["detected"] is True
    for item in MALICIOUS:
        assert item["text"] not in clean
    for item in BENIGN:
        assert item["text"] in clean
    ext = doc_extract.extract_document(all_text)
    assert ext["injection"]["detected"] is True
    assert str(ext["fields"].get("rd_expense")) == "560"
    assert ext["fields"].get("name") == "案例A-发明专利"
    assert "99999" not in json.dumps(ext["fields"], ensure_ascii=False)