#!/usr/bin/env python3
"""校验数据层可复现：离线重放 refresh_lpr + DQ 后，产出内容必须与仓库内文件语义一致。

为什么不是简单的 `git diff --exit-code`：
流水线会写入 `prepared_at` / `generated_at` 等时间戳（以及由此派生的 raw 文件 sha256），
这些字段每次运行都会变，但**不应算作数据漂移**。本脚本在比较前递归剔除这些易变字段，
只比较真正决定计算结果的内容。

用法：
    python scripts/check_data_reproducible.py
退出码：0 表示可复现；1 表示语义漂移（会打印具体路径）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VOLATILE_KEYS = {
    "generated_at",
    "prepared_at",
    "fetched_at",
    "raw_sha256",  # 由 raw 文件内容派生，而 raw 内含 prepared_at
    "raw_file",  # 临时目录路径
    "waivers_file",
    "issues_file",
}
TARGETS = ("params_clean.json", "dq_issues.json")


def normalize(node):
    if isinstance(node, dict):
        return {k: normalize(v) for k, v in node.items() if k not in VOLATILE_KEYS}
    if isinstance(node, list):
        return [normalize(v) for v in node]
    return node


def diff_paths(a, b, prefix="") -> list[str]:
    out: list[str] = []
    if type(a) is not type(b):
        return [f"{prefix or '<root>'}: 类型不同 {type(a).__name__} != {type(b).__name__}"]
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append(f"{prefix}.{k}: 键仅单侧存在")
            else:
                out.extend(diff_paths(a[k], b[k], f"{prefix}.{k}"))
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{prefix}: 长度 {len(a)} != {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            out.extend(diff_paths(x, y, f"{prefix}[{i}]"))
    elif a != b:
        out.append(f"{prefix or '<root>'}: {a!r} != {b!r}")
    return out[:20]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "data"
        shutil.copytree(ROOT / "data", tmp)
        env_cmds = [
            [sys.executable, str(ROOT / "scripts" / "refresh_lpr.py"), "--out", str(tmp / "raw" / "params_v1.8.json")],
            [sys.executable, str(ROOT / "scripts" / "run_dq_pipeline.py"), "--out-dir", str(tmp / "clean")],
        ]
        for cmd in env_cmds:
            proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            if proc.returncode != 0:
                print(proc.stdout, proc.stderr, file=sys.stderr)
                print(f"FAIL: 重放失败 -> {' '.join(cmd)}", file=sys.stderr)
                return 1

        ok = True
        for name in TARGETS:
            committed = normalize(json.loads((ROOT / "data" / "clean" / name).read_text(encoding="utf-8")))
            replayed = normalize(json.loads((tmp / "clean" / name).read_text(encoding="utf-8")))
            diffs = diff_paths(committed, replayed)
            if diffs:
                ok = False
                print(f"FAIL: {name} 语义漂移：")
                for d in diffs:
                    print(f"  - {d}")
            else:
                print(f"ok: {name}")

        # 勘误后的 raw 层：只比较 params 与 corrections（时间戳/快照 sha 已剔除在 normalize 之外）
        committed_raw = json.loads((ROOT / "data" / "raw" / "params_v1.8.json").read_text(encoding="utf-8"))
        replayed_raw = json.loads((tmp / "raw" / "params_v1.8.json").read_text(encoding="utf-8"))
        for key in ("params",):
            diffs = diff_paths(committed_raw.get(key), replayed_raw.get(key), key)
            if diffs:
                ok = False
                print("FAIL: params_v1.8.json 语义漂移：")
                for d in diffs:
                    print(f"  - {d}")
            else:
                print(f"ok: params_v1.8.json.{key}")
        c_corr = sorted((committed_raw.get("source") or {}).get("corrections") or [], key=lambda x: x.get("month", ""))
        r_corr = sorted((replayed_raw.get("source") or {}).get("corrections") or [], key=lambda x: x.get("month", ""))
        if c_corr != r_corr:
            ok = False
            print("FAIL: corrections 不一致")
        else:
            print(f"ok: params_v1.8.json.corrections ({len(c_corr)} 条)")

        print("RESULT:", "reproducible" if ok else "drifted")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
