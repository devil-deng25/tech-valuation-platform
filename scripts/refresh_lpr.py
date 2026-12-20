#!/usr/bin/env python3
"""校验并修正旧版内置 LPR 序列（数据治理修复脚本）。

背景：数据质检（DQ-002）发现旧版 v1.7 内置 lpr_5y 存在 3 个月与公开 LPR 报价不一致：
- 2024-01：0.035 → 应为 0.042（5Y LPR 4.20%）
- 2024-02：0.035 → 应为 0.0395（5Y LPR 3.95%）
- 2024-09：0.035 → 应为 0.0385（5Y LPR 3.85%）
本脚本从东方财富数据中心公开报表 RPTA_WEB_RATE 抓取 LPR 历史（1Y/5Y），
生成可审计的原始快照（data/raw/eastmoney_lpr_snapshot.json），
并把 2019-08（LPR 改革）之后、落在旧版覆盖范围内的月份替换为公开报价；
2019-08 之前保留旧版贷款基准利率口径（DQ-003 标注）。覆盖范围保持不变。

用法：
    python scripts/refresh_lpr.py --fetch            # 联网抓取并生成快照 + 修正后的 raw
    python scripts/refresh_lpr.py                    # 仅使用已落盘快照（离线可复现）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

API_BASE = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?reportName=RPTA_WEB_RATE&columns=ALL&sortColumns=TRADE_DATE&sortTypes=-1"
    "&token=894050c76af8597a853f5b408b759f5d&pageSize=500&pageNumber="
)
SOURCE_NAME = "东方财富数据中心 RPTA_WEB_RATE（LPR 1Y/5Y 报价）"
LPR_START_MONTH = "2019-08"


def fetch_lpr_pages() -> tuple[list[dict], int]:
    rows: list[dict] = []
    page = 1
    pages = 1
    while page <= pages:
        req = urllib.request.Request(API_BASE + str(page), headers={"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            doc = json.load(resp)
        result = doc.get("result") or {}
        if page == 1:
            pages = int(result.get("pages") or 1)
        rows.extend(result.get("data") or [])
        page += 1
    return rows, pages


def build_snapshot(rows: list[dict]) -> dict:
    series: dict[str, dict] = {}
    for r in rows:
        if r.get("LPR5Y") is None and r.get("LPR1Y") is None:
            continue
        trade_date = str(r.get("TRADE_DATE", ""))[:10]
        if len(trade_date) < 7:
            continue
        month = trade_date[:7]
        if month < LPR_START_MONTH:
            continue
        item: dict = {"trade_date": trade_date}
        if r.get("LPR5Y") is not None:
            item["lpr_5y"] = str(Decimal(str(r["LPR5Y"])) / Decimal(100))
        if r.get("LPR1Y") is not None:
            item["lpr_1y"] = str(Decimal(str(r["LPR1Y"])) / Decimal(100))
        series[month] = item
    return {
        "source": {
            "name": SOURCE_NAME,
            "url": API_BASE,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "row_count": len(rows),
            "months": len(series),
            "range": [min(series), max(series)] if series else [],
        },
        "series": dict(sorted(series.items())),
    }


def norm(k: str) -> str:
    return k.replace(".", "-")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="data/raw/legacy_params_v1.7.json")
    ap.add_argument("--snapshot", default="data/raw/eastmoney_lpr_snapshot.json")
    ap.add_argument("--out", default="data/raw/params_v1.8.json")
    ap.add_argument("--fetch", action="store_true", help="联网抓取最新 LPR 并覆盖快照（默认使用已有快照离线复现）")
    args = ap.parse_args()

    snap_path = Path(args.snapshot)
    if args.fetch or not snap_path.exists():
        rows, pages = fetch_lpr_pages()
        snap = build_snapshot(rows)
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        snap_path.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"fetched {len(rows)} rows / {pages} pages -> snapshot {snap_path}")
    else:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))

    official: dict[str, Decimal] = {}
    for month, item in snap.get("series", {}).items():
        if "lpr_5y" in item:
            official[month] = Decimal(str(item["lpr_5y"]))

    base_path = Path(args.base)
    base_doc = json.loads(base_path.read_text(encoding="utf-8"))
    params = base_doc["params"]
    lpr_raw: dict = params["lpr_5y"]

    corrections: list[dict] = []
    replaced = 0
    for k in list(lpr_raw.keys()):
        month = norm(k)
        if month not in official or month < LPR_START_MONTH:
            continue
        old = Decimal(str(lpr_raw[k]))
        new = official[month]
        if old != new:
            corrections.append({"month": month, "old": str(old), "new": str(new), "source": "eastmoney_lpr"})
            lpr_raw[k] = float(new)
        replaced += 1

    out_doc = {
        "source": {
            "schema": "legacy-params-v1.1",
            "original_file": base_path.name,
            "original_sha256": base_doc.get("source", {}).get("sha256"),
            "lpr_snapshot": snap_path.name,
            "lpr_snapshot_sha256": hashlib.sha256(snap_path.read_bytes()).hexdigest(),
            "lpr_source": snap.get("source", {}),
            "lpr_rule": "2019-08 起替换为公开 5Y LPR 报价；2019-08 前保留旧版贷款基准利率口径",
            "corrections": corrections,
            "replaced_months": replaced,
            "prepared_at": datetime.now(timezone.utc).isoformat(),
        },
        "params": params,
    }
    out = Path(args.out)
    out.write_text(json.dumps(out_doc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"replaced {replaced} months (>= {LPR_START_MONTH}), corrections={len(corrections)}")
    for c in corrections:
        print(f"  {c['month']}: {c['old']} -> {c['new']}")
    print(f"written -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())