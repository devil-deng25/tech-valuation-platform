#!/usr/bin/env python3
"""从旧版单文件 HTML（v1.7）中抽取内嵌的 DATA 参数表，作为数据清洗流水线的 ODS 原始层输入。

用法:
    python scripts/extract_legacy_data.py --html /path/to/keji_pinggu_v1.7.html \
        --out data/raw/legacy_params_v1.7.json

说明: 只抽取数据、不改动原文件；原 HTML 属于历史资产，保留作对照。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path


def extract_data(html_text: str) -> dict:
    m = re.search(r"const\s+DATA\s*=\s*(\{.*?\});\s*\n", html_text, flags=re.S)
    if not m:
        raise SystemExit("未找到内嵌 DATA 常量，请确认 HTML 版本")
    return json.loads(m.group(1))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", required=True, help="旧版 v1.7 HTML 文件路径")
    ap.add_argument("--out", default="data/raw/legacy_params_v1.7.json")
    args = ap.parse_args()

    html_path = Path(args.html)
    raw_bytes = html_path.read_bytes()
    data = extract_data(raw_bytes.decode("utf-8"))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": {
            "file": html_path.name,
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "extracted_at": datetime.now(timezone.utc).isoformat(),
            "schema": "legacy-params-v1",
        },
        "params": data,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    for name, series in data.items():
        keys = sorted(series)
        print(f"{name}: {len(keys)} 期  {keys[0]} -> {keys[-1]}")
    print(f"written -> {out}")


if __name__ == "__main__":
    main()