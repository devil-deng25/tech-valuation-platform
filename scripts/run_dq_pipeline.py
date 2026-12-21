#!/usr/bin/env python3
"""数据清洗流水线（ODS → DQ → DWD/Clean 参数层）。

输入 : data/raw/params_v1.8.json（legacy v1.7 经 refresh_lpr.py 修正 LPR 后的版本）
输出 : data/clean/params_clean.json  （引擎唯一消费的参数文件，带 data_version / 血缘 / 质量摘要）
       data/clean/dq_issues.json     （全部质量问题明细，供人工复核 / 告警）

规则（阈值按实际历史数据校准，历史数据全部为「告警不阻断」，仅质量状态标记为 review_required）：
- DQ-001 月份格式合法且连续                   high
- DQ-002 LPR ∈ [2%, 6%]；单月绝对变动 > 50bp   high
- DQ-003 2019-08 之前 LPR 标注为贷款基准利率口径（元信息，不记为问题）
- DQ-004 价格指数 ∈ (80, 150]，单月相对波动 > 15%  high
- DQ-005 技术系数三字段齐全、>0；单月相对波动 > 50%（阈值可调，历史波动天然较大） medium
- DQ-006 数据行中存在非数值 / 缺失月份           high

豁免  : data/quality/dq_waivers.json 中登记的已知可接受问题标记为 waived，不计入未豁免告警。
退出码: 默认 0；--strict 且存在未豁免的 high 级问题时退出 1（用于发布门禁）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

MONTH_RE = re.compile(r"^(\d{4})[-.](\d{1,2})$")
KNOWN_DATASETS = ("price_index", "lpr_5y", "nuclear")
NUCLEAR_FIELDS = ("convert", "license", "equity")

DEFAULTS = {
    "lpr_min": "0.02",
    "lpr_max": "0.06",
    "lpr_jump_bp": "50",
    "price_min": "80",
    "price_max": "150",
    "price_jump_pct": "15",
    "nuclear_max": "50",
    "nuclear_jump_pct": "50",
}


def norm_month(k: str) -> str:
    m = MONTH_RE.match(str(k).strip())
    if not m:
        raise ValueError(f"非法月份键: {k!r}")
    y, mo = int(m.group(1)), int(m.group(2))
    if not (1 <= mo <= 12):
        raise ValueError(f"非法月份: {k!r}")
    return f"{y:04d}-{mo:02d}"


def m_to_int(month: str) -> int:
    y, m = month.split("-")
    return int(y) * 12 + int(m) - 1


def int_to_m(n: int) -> str:
    return f"{n // 12:04d}-{n % 12 + 1:02d}"


def to_decimal(v) -> Decimal | None:
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None


def add_issue(issues: list, rule_id: str, severity: str, dataset: str, month: str | None, message: str, **extra) -> None:
    issues.append(
        {
            "rule_id": rule_id,
            "severity": severity,
            "dataset": dataset,
            "month": month,
            "message": message,
            **extra,
        }
    )


def run_dq(raw_params: dict, thresholds: dict[str, Decimal]) -> tuple[dict, list[dict], dict]:
    clean: dict[str, dict] = {}
    issues: list[dict] = []
    notes: dict[str, dict] = {}

    for ds in KNOWN_DATASETS:
        raw_series = raw_params.get(ds)
        if not isinstance(raw_series, dict) or not raw_series:
            add_issue(issues, "DQ-006", "high", ds, None, f"数据集 {ds} 缺失或为空")
            clean[ds] = {}
            continue

        # ---- DQ-001 月份格式 / 连续性 ----
        int_months: list[int] = []
        by_month: dict[str, object] = {}
        for k, v in raw_series.items():
            try:
                mk = norm_month(k)
            except ValueError as exc:
                add_issue(issues, "DQ-001", "high", ds, str(k), str(exc))
                continue
            if mk in by_month:
                add_issue(issues, "DQ-001", "high", ds, mk, "月份键重复")
                continue
            by_month[mk] = v
            int_months.append(m_to_int(mk))

        int_months = sorted(set(int_months))
        if int_months:
            expected = set(range(int_months[0], int_months[-1] + 1))
            missing = sorted(expected - set(int_months))
            for mi in missing:
                add_issue(issues, "DQ-001", "high", ds, int_to_m(mi), "月份不连续：缺失该月")

        series: dict[str, object] = {}
        prev_month: str | None = None
        prev_val = None

        for month in sorted(by_month):
            v = by_month[month]
            if ds == "nuclear":
                if not isinstance(v, dict):
                    add_issue(issues, "DQ-006", "high", ds, month, "技术系数行不是对象")
                    continue
                dec = {f: to_decimal(v.get(f)) for f in NUCLEAR_FIELDS}
                for f, d in dec.items():
                    if d is None or d <= 0 or d > thresholds["nuclear_max"]:
                        add_issue(
                            issues, "DQ-005", "high", ds, month,
                            f"字段 {f} 取值非法或越界（0, {thresholds['nuclear_max']}]", field=f, value=str(v.get(f)),
                        )
                # DQ-005 环比波动
                if prev_val is not None:
                    for f in NUCLEAR_FIELDS:
                        cur_d, prev_d = dec.get(f), prev_val.get(f)
                        if cur_d is None or prev_d is None or prev_d == 0:
                            continue
                        chg = abs(cur_d - prev_d) / prev_d * 100
                        if chg > thresholds["nuclear_jump_pct"]:
                            add_issue(
                                issues, "DQ-005", "medium", ds, month,
                                f"字段 {f} 环比波动 {chg:.2f}% 超过阈值 {thresholds['nuclear_jump_pct']}%（{prev_month} → {month}），需复核",
                                field=f, prev=str(prev_d), cur=str(cur_d), change_pct=round(float(chg), 2),
                            )
                series[month] = {f: (str(d) if d is not None else None) for f, d in dec.items()}
                prev_val = dec
            else:
                d = to_decimal(v)
                if d is None:
                    add_issue(issues, "DQ-006", "high", ds, month, f"非数值: {v!r}")
                    continue
                if ds == "price_index":
                    if d <= thresholds["price_min"] or d > thresholds["price_max"]:
                        add_issue(
                            issues, "DQ-004", "high", ds, month,
                            f"价格指数 {d} 超出合理区间 ({thresholds['price_min']}, {thresholds['price_max']}]", value=str(d),
                        )
                    if prev_val is not None and prev_val != 0:
                        chg = abs(d - prev_val) / prev_val * 100
                        if chg > thresholds["price_jump_pct"]:
                            add_issue(
                                issues, "DQ-004", "high", ds, month,
                                f"价格指数单月波动 {chg:.2f}% 超过 {thresholds['price_jump_pct']}%（{prev_month} → {month}）",
                                prev=str(prev_val), cur=str(d), change_pct=round(float(chg), 2),
                            )
                elif ds == "lpr_5y":
                    if d < thresholds["lpr_min"] or d > thresholds["lpr_max"]:
                        add_issue(
                            issues, "DQ-002", "high", ds, month,
                            f"LPR {d} 超出合理区间 [{thresholds['lpr_min']}, {thresholds['lpr_max']}]", value=str(d),
                        )
                    if prev_val is not None:
                        bp = abs(d - prev_val) * 10000
                        if bp > thresholds["lpr_jump_bp"]:
                            add_issue(
                                issues, "DQ-002", "high", ds, month,
                                f"LPR 单月变动 {bp:.0f}bp 超过阈值 {thresholds['lpr_jump_bp']}bp（{prev_month}: {prev_val} → {month}: {d}），疑似录入/口径异常，需业务复核",
                                prev=str(prev_val), cur=str(d), change_bp=round(float(bp), 1),
                            )
                series[month] = str(d)
                prev_val = d
            prev_month = month

        clean[ds] = series
        months = sorted(series)
        notes[ds] = {
            "earliest": months[0] if months else None,
            "latest": months[-1] if months else None,
            "count": len(months),
            "missing_months": [int_to_m(i) for i in missing] if int_months else [],
        }
        if ds == "lpr_5y" and months:
            notes[ds]["benchmark_note"] = "2019-08 之前为贷款基准利率（loan_rate）口径，之后为 LPR 报价利率口径"
            notes[ds]["benchmark_type_before_2019_08"] = "loan_rate"

    return clean, issues, notes


def load_waivers(path: Path) -> list[dict]:
    if not path.exists():
        return []
    doc = json.loads(path.read_text(encoding="utf-8"))
    return doc.get("waivers", [])


def apply_waivers(issues: list[dict], waivers: list[dict]) -> None:
    """把与豁免清单匹配的问题标记为 waived（保留明细，不计入未豁免统计）。"""
    for issue in issues:
        issue["waived"] = False
        for w in waivers:
            if w.get("rule_id") != issue.get("rule_id") or w.get("dataset") != issue.get("dataset"):
                continue
            if w.get("month") not in (None, "*") and w.get("month") != issue.get("month"):
                continue
            if w.get("field") not in (None, "*") and w.get("field") != issue.get("field"):
                continue
            issue["waived"] = True
            issue["waiver"] = {k: w.get(k) for k in ("reason", "approved_by", "approved_at", "expires") if w.get(k) is not None}
            break


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default="data/raw/params_v1.8.json")
    ap.add_argument("--out-dir", default="data/clean")
    ap.add_argument("--data-version", default="params-2026.07.2")
    ap.add_argument("--waivers", default="data/quality/dq_waivers.json")
    ap.add_argument("--strict", action="store_true", help="存在未豁免的 high 级问题时退出码 1")
    for k, v in DEFAULTS.items():
        ap.add_argument(f"--{k.replace('_', '-')}", default=v)
    args = ap.parse_args()

    thresholds = {k: Decimal(v) for k, v in DEFAULTS.items()}
    thresholds.update(
        {
            "lpr_min": Decimal(args.lpr_min),
            "lpr_max": Decimal(args.lpr_max),
            "lpr_jump_bp": Decimal(args.lpr_jump_bp),
            "price_min": Decimal(args.price_min),
            "price_max": Decimal(args.price_max),
            "price_jump_pct": Decimal(args.price_jump_pct),
            "nuclear_max": Decimal(args.nuclear_max),
            "nuclear_jump_pct": Decimal(args.nuclear_jump_pct),
        }
    )

    raw_path = Path(args.raw)
    payload = json.loads(raw_path.read_text(encoding="utf-8"))
    raw_params = payload.get("params", {})

    clean, issues, notes = run_dq(raw_params, thresholds)
    waiver_path = Path(args.waivers)
    apply_waivers(issues, load_waivers(waiver_path))

    unwaived = [i for i in issues if not i.get("waived")]
    by_sev = Counter(i["severity"] for i in unwaived)
    by_sev_all = Counter(i["severity"] for i in issues)
    by_rule = Counter(i["rule_id"] for i in unwaived)
    by_rule_all = Counter(i["rule_id"] for i in issues)
    waived_n = len(issues) - len(unwaived)

    generated_at = datetime.now(timezone.utc).isoformat()
    status = "review_required" if by_sev.get("high", 0) > 0 else ("review_medium" if by_sev.get("medium", 0) > 0 else "passed")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_doc = {
        "data_version": args.data_version,
        "generated_at": generated_at,
        "source": payload.get("source", {}),
        "raw_file": str(raw_path),
        "raw_sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest(),
        "thresholds": {k: str(v) for k, v in thresholds.items()},
        "quality": {
            "status": status,
            "total_issues": len(issues),
            "unwaived_issues": len(unwaived),
            "waived_issues": waived_n,
            "by_severity": dict(by_sev),
            "by_severity_all": dict(by_sev_all),
            "by_rule": dict(by_rule),
            "by_rule_all": dict(by_rule_all),
            "waivers_file": str(waiver_path),
            "issues_file": str(out_dir / "dq_issues.json"),
        },
        "meta": notes,
        "params": clean,
    }

    # 发布门禁（AC-02 数据源场景）：--strict 且存在未豁免 high 级问题时，
    # 只落问题清单用于排查，**不覆盖**生效参数 params_clean.json（沿用旧版本）。
    blocked = args.strict and by_sev.get("high", 0) > 0
    issues_doc = {
        "generated_at": generated_at,
        "data_version": args.data_version,
        "summary": {
            "total": len(issues),
            "unwaived": len(unwaived),
            "waived": waived_n,
            "by_severity": dict(by_sev),
            "by_severity_all": dict(by_sev_all),
            "by_rule": dict(by_rule),
            "by_rule_all": dict(by_rule_all),
            "status": status,
            "publish_blocked": blocked,
        },
        "issues": issues,
    }
    (out_dir / "dq_issues.json").write_text(json.dumps(issues_doc, ensure_ascii=False, indent=1), encoding="utf-8")

    if blocked:
        print(
            f"PUBLISH_BLOCKED: 存在 {by_sev['high']} 条未豁免 high 级问题，--strict 下拒绝发布，"
            f"生效参数保持不变（{out_dir / 'params_clean.json'} 未覆盖）"
        )
    else:
        (out_dir / "params_clean.json").write_text(json.dumps(clean_doc, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"data_version={args.data_version}  status={status}")
    for ds in KNOWN_DATASETS:
        n = notes.get(ds, {})
        print(f"  {ds}: {n.get('count')} 期  {n.get('earliest')} -> {n.get('latest')}  missing={len(n.get('missing_months', []))}")
    print(f"issues total={len(issues)}  unwaived={len(unwaived)}  waived={waived_n}  by_severity(unwaived)={dict(by_sev)}  by_rule(unwaived)={dict(by_rule)}")
    for i in unwaived:
        if i["severity"] in ("high", "medium"):
            print(f"  [{i['severity'].upper()}] {i['rule_id']} {i['dataset']} {i['month']}: {i['message']}")
    if not blocked:
        print(f"written -> {out_dir / 'params_clean.json'}")
    print(f"written -> {out_dir / 'dq_issues.json'}")

    if blocked:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
