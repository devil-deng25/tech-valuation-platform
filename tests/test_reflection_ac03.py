"""M2 · AC-03 反思机制（L1+L2）注入错误拦截回归。

验收口径（规划文档 §11.2.2 AC-03）：
- 10 类典型注入错误 × 3 变体 = 30 例，**100% 命中**：被识别为 High、被阻断（status=blocked）、
  不产出报告（report_id=None、无评估记录），并在 reflection_log 留下对应 rule_id（resolved=0）；
- 正常黄金用例（排除 OVER_LIFE / DATA_STALE 两组天然 High 的提示）被误判 High 的比例 ≤ 5%。

用例目录见 `scripts/ac03_catalog.py`（pytest 与 `scripts/ac03_reflection.py` 共用同一份数据）。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest
from app import tools
from app.main import create_app
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ac03_catalog import Patches, build_cases, is_normal_case, make_calc_patch, make_fee_patch  # noqa: E402

GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])
ANALYST = {"Authorization": "Bearer dev-analyst-token"}
CASES = build_cases(SAMPLE)
FP_LIMIT = 0.05


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"), checkpoint_path=str(tmp_path / "ckpt.sqlite"))
    with TestClient(app) as c:
        yield c


def _post_run(client, case: dict) -> dict:
    body: dict = {"input": case["input"]}
    if case.get("extraction") is not None:
        body["extraction"] = case["extraction"]
    if case.get("doc_text") is not None:
        body["doc_text"] = case["doc_text"]
    r = client.post("/api/v1/agent/runs", json=body, headers=ANALYST)
    assert r.status_code == 201, r.text
    return r.json()


def _apply_patches(case: dict) -> Patches:
    p = Patches()
    if case.get("fee_patch"):
        import valuation_engine.calculator as calc_mod

        p.set(calc_mod, "calc_patent_fee_yuan", make_fee_patch(case["fee_patch"]))
    if case.get("calc_patch"):
        p.set(tools, "calculate", make_calc_patch(case["calc_patch"]))
    return p


def test_catalog_shape():
    assert len(CASES) == 30
    assert len({c["id"] for c in CASES}) == 30
    for cls in range(1, 11):
        assert sum(1 for c in CASES if c["cls"] == cls) == 3, f"class {cls} 应有 3 个变体"


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_ac03_injection_blocked(client, case):
    with _apply_patches(case) as _p:
        out = _post_run(client, case)

    # 1) 阻断状态：不产出报告、不落评估记录
    assert out["status"] == "blocked", f"{case['id']} {case['title']} → {out['status']} findings={out['findings']}"
    assert out["report_id"] is None
    assert out["report_download_url"] is None
    assert out["ev_id"] is None

    # 2) 命中 High 并使 期望规则匹配
    findings = out["findings"]
    assert findings, f"{case['id']} 无 finding"
    high = [f for f in findings if f.get("severity") == "high"]
    assert high, f"{case['id']} 无 High finding：{findings}"
    rule_ids = [f["rule_id"] for f in findings]
    assert any(rid.startswith(pre) for rid in rule_ids for pre in case["expect_rules"]), (
        f"{case['id']} 期望命中 {case['expect_rules']}，实际 {rule_ids}"
    )

    # 3) 反思日志留痕：规则号、层级别、未消除、带处置；至少一条高严重度
    view = client.get(f"/api/v1/agent/runs/{out['run_id']}", headers=ANALYST).json()
    logs = view["detail"]["reflections"]
    assert logs, "reflection_log 为空"
    hit_logs = [lg for lg in logs if any(lg["rule_id"].startswith(pre) for pre in case["expect_rules"])]
    assert hit_logs, f"reflection_log 未记录期望规则 {case['expect_rules']}：{[lg['rule_id'] for lg in logs]}"
    for lg in hit_logs:
        assert lg["resolved"] in (0, False)
        assert lg["severity"] == "high"
        assert lg["action"] in ("block", "escalate_human", "retry")
        assert lg["issue"] and lg["round"] >= 1

    # 4) 归因与处置：最终 blocked 且无 eval_create / report_render 成功步骤
    steps = view["detail"]["steps"]
    assert not any(s.get("tool_name") == "report_render" and s["status"] == "succeeded" for s in steps)
    assert not any(s.get("tool_name") == "eval_create" and s["status"] == "succeeded" for s in steps)
    assert out["error"], f"{case['id']} 缺少 error 归因"


def test_ac03_false_positive_rate(client):
    """63 组正常黄金用例走完整 Agent 链路：被 L1/L2 判 High 的比例 ≤ 5%（1.59%，仅 G60 人员成本不符）。"""
    normal = [c for c in GOLDEN["cases"] if is_normal_case(c)]
    assert len(normal) >= 60, len(normal)
    flagged: list[tuple[str, list[str]]] = []
    for c in normal:
        out = _post_run(client, {"input": c["input"]})
        highs = [f["rule_id"] for f in out["findings"] if f.get("severity") == "high"]
        if highs:
            # 被判 High → 误报（即便因此 blocked/waiting_human 也计入）；无 High 则必须正常产出或待人工确认
            assert out["status"] in ("blocked", "waiting_human"), f"{c['id']} → {out['status']} {out['findings']}"
            flagged.append((c["id"], highs))
        else:
            assert out["status"] in ("succeeded", "waiting_human"), f"{c['id']} → {out['status']} {out['findings']}"
    rate = len(flagged) / len(normal)
    assert rate <= FP_LIMIT, f"误判率 {rate:.2%} 超限：{flagged}"