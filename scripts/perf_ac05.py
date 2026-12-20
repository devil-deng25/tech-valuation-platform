#!/usr/bin/env python3
"""AC-05 验收压测：POST /api/v1/evaluations/calc

口径：服务端处理耗时（不含网络/渲染/报告），50 并发 × ≥500 次请求，要求：
- P95 < 300ms
- P99 < 600ms
- 错误率 0%

用法：python scripts/perf_ac05.py [--total 500] [--concurrency 50] [--port 18765]
脚本会自行拉起 uvicorn 子进程（单 worker），完成后关闭并输出 var/perf_ac05_result.json。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
INPUTS = [c["input"] for c in GOLDEN["cases"]]


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = max(0, min(len(s) - 1, math.ceil(p / 100 * len(s)) - 1))
    return s[idx]


async def run_load(base_url: str, total: int, concurrency: int, timeout: float) -> dict:
    per_worker = total // concurrency
    remainder = total % concurrency
    sem = asyncio.Semaphore(concurrency)
    client_lat: list[float] = []
    server_elapsed: list[float] = []
    statuses: dict[int, int] = {}
    failures: list[str] = []
    rid_seq = 0
    lock = asyncio.Lock()

    limits = httpx.Limits(max_connections=concurrency + 10, max_keepalive_connections=concurrency + 10)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client:

        async def one(idx: int) -> None:
            nonlocal rid_seq
            async with sem:
                async with lock:
                    rid_seq += 1
                    rid = f"perf-{rid_seq}"
                payload = INPUTS[idx % len(INPUTS)]
                t0 = time.perf_counter()
                try:
                    resp = await client.post(
                        "/api/v1/evaluations/calc",
                        json=payload,
                        headers={"Authorization": "Bearer dev-analyst-token", "X-Request-Id": rid},
                    )
                    elapsed = (time.perf_counter() - t0) * 1000
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{rid}: {exc!r}")
                    return
                async with lock:
                    client_lat.append(elapsed)
                    statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
                if resp.status_code != 200:
                    failures.append(f"{rid}: HTTP {resp.status_code} {resp.text[:120]}")
                    return
                try:
                    body = resp.json()
                    server_elapsed.append(float(body.get("elapsed_ms", 0.0)))
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{rid}: bad json {exc!r}")

        # 预热 10 次，避免冷启动计入（必须在创建压测任务之前完成）
        for i in range(min(10, concurrency)):
            await client.post(
                "/api/v1/evaluations/calc",
                json=INPUTS[i % len(INPUTS)],
                headers={"Authorization": "Bearer dev-analyst-token", "X-Request-Id": f"warm-{i}"},
            )
        tasks = []
        for w in range(concurrency):
            n = per_worker + (1 if w < remainder else 0)
            for j in range(n):
                tasks.append(asyncio.create_task(one(w * per_worker + j)))
        t_start = time.perf_counter()
        await asyncio.gather(*tasks)
        wall = time.perf_counter() - t_start

    return {
        "total_requests": total,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "throughput_rps": round(total / wall, 1) if wall > 0 else 0,
        "statuses": {str(k): v for k, v in sorted(statuses.items())},
        "errors": len(failures),
        "error_rate": round(len(failures) / total, 6),
        "failure_samples": failures[:5],
        "client_latency_ms": {
            "p50": round(pct(client_lat, 50), 2),
            "p95": round(pct(client_lat, 95), 2),
            "p99": round(pct(client_lat, 99), 2),
            "max": round(max(client_lat), 2) if client_lat else 0,
        },
        "server_elapsed_ms": {
            "p50": round(pct(server_elapsed, 50), 2),
            "p95": round(pct(server_elapsed, 95), 2),
            "p99": round(pct(server_elapsed, 99), 2),
            "max": round(max(server_elapsed), 2) if server_elapsed else 0,
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--total", type=int, default=500)
    ap.add_argument("--concurrency", type=int, default=50)
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--workers", type=int, default=4, help="uvicorn worker 进程数（生产默认多 worker）")
    args = ap.parse_args()
    if args.total < 500:
        print("WARN: AC-05 要求至少 500 次请求", file=sys.stderr)

    tmp_db = ROOT / "var" / f"perf_ac05_{os.getpid()}.db"
    tmp_db.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["VALUATION_DB_PATH"] = str(tmp_db)
    env["PYTHONPATH"] = str(ROOT / "services" / "api") + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [
        sys.executable, "-m", "uvicorn", "app.main:app",
        "--host", "127.0.0.1", "--port", str(args.port), "--log-level", "warning", "--workers", str(args.workers),
    ]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    base_url = f"http://127.0.0.1:{args.port}"
    try:
        ready = False
        deadline = time.time() + 30
        while time.time() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                print("uvicorn exited early:\n" + out, file=sys.stderr)
                return 2
            try:
                r = httpx.get(base_url + "/healthz", timeout=1.0)
                if r.status_code == 200:
                    ready = True
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        if not ready:
            print("uvicorn not ready in 30s", file=sys.stderr)
            return 2

        result = asyncio.run(run_load(base_url, args.total, args.concurrency, args.timeout))
    finally:
        # 终止整个进程组（uvicorn --workers 会派生子进程）
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=5)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(tmp_db) + suffix)
            if p.exists():
                p.unlink()

    srv = result["server_elapsed_ms"]
    # AC-05 以「服务端处理耗时」为准（payload.elapsed_ms：处理器入口→响应体就绪，含计算/审计/序列化）；
    # 客户端往返耗时（client_latency_ms）同时记录，但包含压测客户端自身开销，仅作参考。
    passed = result["errors"] == 0 and result["error_rate"] == 0 and srv["p95"] < 300 and srv["p99"] < 600
    result["ac05_pass"] = passed
    result["criteria"] = {
        "server_p95_ms_lt": 300, "server_p99_ms_lt": 600, "error_rate": 0,
        "client_p95_ms_lt_observed": 300,
    }
    result["note"] = "AC-05 判定使用 server_elapsed_ms（服务端 handler 耗时口径）；client_latency_ms 仅供参考"
    result["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = ROOT / "var" / "perf_ac05_result.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    print(json.dumps(result, ensure_ascii=False, indent=1))
    print(f"\nAC-05: {'PASS' if passed else 'FAIL'}  -> {out}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())