#!/usr/bin/env python3
"""AC-03 反思机制（L1+L2）演练脚本：产出可留档的 `var/ac03_result.json`。

覆盖两条验收口径（规划文档 §11.2.2）：
1. **拦截率 100%**：10 类典型注入错误 × 3 变体 = 30 例，逐例走完整 Agent 链路
   （POST /api/v1/agent/runs），断言：status=blocked、命中对应 High 规则、reflection_log 留痕（resolved=0）、
   不产出评估记录与报告；
2. **误报率 ≤ 5%**：正常黄金用例（排除 OVER_LIFE / DATA_STALE 两类天然 High 提示）走完整 Agent 链路，
   统计被 L1/L2 判 High 的比例。

用法：
    python scripts/ac03_reflection.py [--out var/ac03_result.json]
退出码：0 全部通过；1 存在未命中用例或误报率超限。
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "services" / "api", ROOT / "packages" / "engine" / "src", ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from ac03_catalog import Patches, build_cases, is_normal_case, make_calc_patch, make_fee_patch  # noqa: E402
from app import tools  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])
AUTH = {"Authorization": "Bearer dev-analyst-token"}
FP_LIMIT = 0.05


def _patches(case: dict) -> Patches:
    p = Patches()
    if case.get("fee_patch"):
        import valuation_engine.calculator as calc_mod

        p.set(calc_mod, "calc_patent_fee_yuan", make_fee_patch(case["fee_patch"]))
    if case.get("calc_patch"):
        p.set(tools, "calculate", make_calc_patch(case["calc_patch"]))
    return p


def _post(client: TestClient, case: dict) -> dict:
    body: dict = {"input": case["input"]}
    if case.get("extraction") is not None:
        body["extraction"] = case["extraction"]
    if case.get("doc_text") is not None:
        body["doc_text"] = case["doc_text"]
    r = client.post("/api/v1/agent/runs", json=body, headers=AUTH)
    return {"http_status": r.status_code, "body": r.json() if r.headers.get("content-type", "").startswith("application/json") else {}}


def run_injection(client: TestClient, case: dict) -> dict:
    t0 = time.perf_counter()
    try:
        with _patches(case) as _p:
            resp = _post(client, case)
    finally:
        pass
    out = resp["body"]
    run_id = out.get("run_id")
    logs: list[dict] = []
    if run_id:
        v = client.get(f"/api/v1/agent/runs/{run_id}", headers=AUTH).json()
        logs = (v.get("detail") or {}).get("reflections") or []
    findings = out.get("findings") or []
    high = [f for f in findings if f.get("severity") == "high"]
    prefixes = case["expect_rules"]
    hit_rule = next((f["rule_id"] for f in high if any(f["rule_id"].startswith(pre) for pre in prefixes)), None)
    log_hits = [lg for lg in logs if any(str(lg.get("rule_id") or "").startswith(pre) for pre in prefixes)]
    checks = {
        "http_201": resp["http_status"] == 201,
        "blocked": out.get("status") == "blocked",
        "no_report": out.get("report_id") is None and out.get("report_download_url") is None,
        "no_eval": out.get("ev_id") is None,
        "rule_hit_high": hit_rule is not None,
        "reflection_logged": bool(log_hits) and all(lg.get("resolved") in (0, False) for lg in log_hits),
    }
    return {
        "id": case["id"],
        "cls": case["cls"],
        "class_title": case["class_title"],
        "title": case["title"],
        "passed": all(checks.values()),
        "checks": checks,
        "status": out.get("status"),
        "expected_rules": prefixes,
        "hit_rule": hit_rule,
        "high_rules": [f["rule_id"] for f in high],
        "reflection_logs": len(logs),
        "error_code": (out.get("error") or {}).get("code") if isinstance(out.get("error"), dict) else None,
        "rounds": out.get("rounds"),
        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def run_false_positive() -> dict:
    """独立 app + 独立库运行（避免 30 例注入演练消耗同一限流窗口 120 次/60s 的配额）。"""
    normal = [c for c in GOLDEN["cases"] if is_normal_case(c)]
    with tempfile.TemporaryDirectory(prefix="ac03_fp_") as td:
        app = create_app(db_path=str(Path(td) / "fp.db"), checkpoint_path=str(Path(td) / "ckpt.sqlite"))
        with TestClient(app) as client:
            return _run_false_positive(client, normal)


def _run_false_positive(client: TestClient, normal: list[dict]) -> dict:
    flagged: list[dict] = []
    bad_status: list[dict] = []
    for c in normal:
        out = _post(client, {"input": c["input"]})["body"]
        highs = [f["rule_id"] for f in (out.get("findings") or []) if f.get("severity") == "high"]
        allowed = ("blocked", "waiting_human") if highs else ("succeeded", "waiting_human")
        if out.get("status") not in allowed:
            bad_status.append({"id": c["id"], "status": out.get("status")})
        if highs:
            flagged.append({"id": c["id"], "high_rules": highs, "status": out.get("status")})
    rate = len(flagged) / max(len(normal), 1)
    return {
        "normal_cases": len(normal),
        "flagged_count": len(flagged),
        "flagged": flagged,
        "bad_status": bad_status,
        "false_positive_rate": round(rate, 4),
        "limit": FP_LIMIT,
        "pass": rate <= FP_LIMIT and not bad_status,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "var" / "ac03_result.json"))
    args = ap.parse_args()

    cases = build_cases(SAMPLE)
    with tempfile.TemporaryDirectory(prefix="ac03_") as td:
        app = create_app(db_path=str(Path(td) / "ac03.db"), checkpoint_path=str(Path(td) / "ckpt.sqlite"))
        with TestClient(app) as client:
            results = [run_injection(client, c) for c in cases]
    fp = run_false_positive()

    passed = sum(1 for r in results if r["passed"])
    by_class: dict[str, dict] = {}
    for r in results:
        k = f"{r['cls']:02d} {r['class_title']}"
        b = by_class.setdefault(k, {"class": r["cls"], "title": r["class_title"], "total": 0, "passed": 0,
                                    "rules": sorted({x["hit_rule"] for x in results if x["cls"] == r["cls"] and x["hit_rule"]})})
        b["total"] += 1
        b["passed"] += 1 if r["passed"] else 0

    payload = {
        "ac03_pass": passed == len(results) and fp["pass"],
        "classes": 10,
        "variants_per_class": 3,
        "cases": len(results),
        "cases_passed": passed,
        "cases_failed": len(results) - passed,
        "hit_rate": round(passed / len(results), 4),
        "false_positive": fp,
        "criteria": "10 类注入错误 ×3 变体 100% 命中（High+blocked+reflection_log 留痕+无报告/评估）；正常黄金用例误判 High ≤ 5%",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "by_class": list(by_class.values()),
        "results": results,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"AC-03 反思拦截：{passed}/{len(results)} 命中（hit_rate={payload['hit_rate']:.2%}）")
    for b in payload["by_class"]:
        print(f"  {b['class']:02d} {b['title']:<16} {b['passed']}/{b['total']}  rules={b['rules']}")
    print(f"误报率：{fp['flagged_count']}/{fp['normal_cases']} = {fp['false_positive_rate']:.2%}（上限 {FP_LIMIT:.0%}）flagged={[f['id'] for f in fp['flagged']]}")
    print(f"结果已写入 {out}")
    print("AC-03 PASS" if payload["ac03_pass"] else "AC-03 FAIL")
    return 0 if payload["ac03_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())