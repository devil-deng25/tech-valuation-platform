#!/usr/bin/env python3
"""参数发布候选门禁 CLI（P1-6）：DQ 严格门禁 + 黄金用例重生成 + 引擎对齐 + 差异报告。

用途：
- ETL 月度刷新 PR 创建前的自动门禁（见 .github/workflows/etl.yml 步骤 5b）；
- 本地复核：`python scripts/param_release_check.py --params data/clean/params_clean.json --out var/etl_param_release_report.json`。

退出码：0 门禁通过（DQ 无未豁免 high 且 67/67 黄金用例引擎对齐）；1 门禁不通过；2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "api"))

from app import param_pipeline  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--params", default=str(ROOT / "data" / "clean" / "params_clean.json"))
    ap.add_argument("--data-version", default=None, help="覆盖候选 data_version（缺省沿用参数文件中的值）")
    ap.add_argument("--golden", default=str(ROOT / "tests" / "golden" / "cases.json"), help="基线黄金用例文件")
    ap.add_argument("--release-id", default="cli")
    ap.add_argument("--out", default=str(ROOT / "var" / "param_release_report.json"))
    args = ap.parse_args()
    params_path = Path(args.params)
    if not params_path.exists():
        print(f"ERROR: 参数文件不存在：{params_path}", file=sys.stderr)
        return 2
    report = param_pipeline.evaluate_params_file(
        params_path, data_version=args.data_version, baseline_golden_path=Path(args.golden), release_id=args.release_id,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    dq = report.get("dq") or {}
    golden = report.get("golden") or {}
    print(
        f"data_version={report.get('data_version')} status={report.get('status')} "
        f"dq_high_unwaived={dq.get('high_unwaived_issues')} golden_aligned={golden.get('aligned')}/{golden.get('total')} "
        f"changed_vs_baseline={golden.get('changed_vs_baseline_count')} report={out}"
    )
    if golden.get("changed_vs_baseline"):
        for row in golden["changed_vs_baseline"][:10]:
            print(f"  DIFF {row['id']}: {row['baseline']} -> {row['candidate']} (delta {row['delta']})")
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
