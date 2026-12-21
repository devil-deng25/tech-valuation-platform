#!/usr/bin/env python3
"""ETL 语义变更判定：区分「真正的数据变化」与「仅时间戳/派生哈希变化」。

为什么需要：
    `make etl`（`refresh_lpr.py --fetch` → `run_dq_pipeline.py`）每次运行都会写入
    `fetched_at / prepared_at / generated_at`，并由此改变 `raw_sha256`、
    `lpr_snapshot_sha256`。如果直接用 `git diff --quiet data/` 判定，定时任务每个月都会
    开一个只改时间戳的空 PR。

判定规则：
    - 对 `data/` 下每个变更的 JSON 文件，递归剔除 VOLATILE_KEYS 后与 HEAD 比较；
    - 新增文件 / 非 JSON 文件 / 任一语义字段不同 → 视为有实质变化；
    - 仅易变字段不同或完全没有变化 → 无实质变化。

用法：
    python scripts/etl_semantic_diff.py          # 在仓库根目录执行
退出码：
    0  有实质变化（应开 PR）
    1  无实质变化（仅时间戳或零改动）
    2  执行错误
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = "data"

# 与 scripts/check_data_reproducible.py 的语义一致：这些字段每次运行必变，但不影响测算口径。
VOLATILE_KEYS = {
    "generated_at",
    "prepared_at",
    "fetched_at",
    "raw_sha256",  # 由含 prepared_at 的 raw 文件派生
    "lpr_snapshot_sha256",  # 由含 fetched_at 的快照文件派生
    "raw_file",
    "waivers_file",
    "issues_file",
}


def normalize(node):
    if isinstance(node, dict):
        return {k: normalize(v) for k, v in node.items() if k not in VOLATILE_KEYS}
    if isinstance(node, list):
        return [normalize(v) for v in node]
    return node


def _changed_paths() -> list[str]:
    """返回 `data/` 下相对 HEAD 有改动（含未跟踪）的文件路径。"""
    out: set[str] = set()
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--", DATA_DIR],
        cwd=ROOT, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git status 失败")
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:  # 重命名：两端都算变更
            out.update(p.strip() for p in path.split(" -> "))
        else:
            out.add(path)
    return sorted(out)


def _head_content(path: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", f"HEAD:{path}"],
        cwd=ROOT, capture_output=True, text=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def main() -> int:
    try:
        changed = _changed_paths()
    except Exception as exc:  # pragma: no cover - 环境错误
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if not changed:
        print("ETL 语义判定：data/ 无改动")
        return 1

    semantic: list[str] = []
    volatile_only: list[str] = []
    for rel in changed:
        work = ROOT / rel
        if not work.exists():
            semantic.append(f"{rel}（删除）")
            continue
        if not rel.endswith(".json"):
            semantic.append(f"{rel}（非 JSON）")
            continue
        old_text = _head_content(rel)
        if old_text is None:
            semantic.append(f"{rel}（新增）")
            continue
        try:
            old = normalize(json.loads(old_text))
            new = normalize(json.loads(work.read_text(encoding="utf-8")))
        except Exception as exc:
            print(f"ERROR: {rel} 解析失败: {exc}", file=sys.stderr)
            return 2
        if old != new:
            semantic.append(f"{rel}（语义字段变化）")
        else:
            volatile_only.append(rel)

    if volatile_only:
        print("仅易变字段（时间戳/派生哈希）变化，不算数据漂移：")
        for rel in volatile_only:
            print(f"  - {rel}")
    if semantic:
        print("检测到实质数据变化：")
        for rel in semantic:
            print(f"  - {rel}")
        return 0
    print("ETL 语义判定：无实质变化（不需要开 PR）")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())