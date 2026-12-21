#!/usr/bin/env python3
"""P1-5 多 worker 状态外置验收脚本（双 worker 实跑）。

验证两个核心断言：
A. **Redis 共享限流**：两个独立进程（模拟 2 个 worker）通过同一 Redis 使用 `build_limiter()`，
   对同一 key（limit=2/60s）合计只放行 2 次；Redis 后端为 `redis`（不是降级内存）。
B. **PostgreSQL 共享检查点 + 双 worker 崩溃续跑（AC-02 F21 复跑）**：
   - 以 `uvicorn --workers 2` 启动（`VALUATION_DB_URL=PG`、`VALUATION_CHECKPOINT_BACKEND=postgres`）；
   - 注入 `agent_crash_step:3`：请求在 worker 内 `os._exit` → 主进程自动拉起新 worker；
   - 去掉故障后以双 worker 重启，调用 `POST /api/v1/agent/runs/{run_id}/resume` → 断点续跑成功、
     评估值等于黄金用例 G01（1093.672188）、评估记录仅 1 条、审计链完整。

用法：
    VALUATION_TEST_PG_DSN=postgresql:///valuation_test python scripts/verify_multiworker.py
可选环境变量：`VALUATION_TEST_REDIS_URL`（缺省用 fakeredis.TcpFakeServer 临时起一个 Redis 兼容服务）。
退出码：0 通过；1 失败。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
CASE = GOLDEN["cases"][0]
INPUT = dict(CASE["input"])
EXPECTED_EVAL = str(CASE["expected"]["eval_value"])
ANALYST = {"Authorization": "Bearer dev-analyst-token"}
REVIEWER = {"Authorization": "Bearer dev-reviewer-token"}


def _drop_schema(dsn: str) -> None:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")


class Server:
    def __init__(self, *, port: int, workers: int, dsn: str, redis_url: str, faults: str, log: Path) -> None:
        self.port = port
        self.workers = workers
        self.dsn = dsn
        self.redis_url = redis_url
        self.faults = faults
        self.log = log
        self.proc: subprocess.Popen | None = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update({
            "VALUATION_ENV": "dev",
            "VALUATION_DB_URL": self.dsn,
            "VALUATION_CHECKPOINT_BACKEND": "postgres",
            "VALUATION_CHECKPOINT_DSN": self.dsn,
            "VALUATION_REDIS_URL": self.redis_url,
            "VALUATION_TOOL_RATE_LIMIT": "2/60",
            "VALUATION_FAULTS": self.faults,
            "PYTHONPATH": str(ROOT / "services" / "api") + os.pathsep + env.get("PYTHONPATH", ""),
        })
        if not self.faults:
            env.pop("VALUATION_FAULTS", None)
        return env

    def __enter__(self) -> "Server":
        self._fh = open(self.log, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--workers", str(self.workers), "--log-level", "warning"],
            cwd=str(ROOT), env=self._env(), stdout=self._fh, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.time() + 40
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"uvicorn 启动失败（exit={self.proc.returncode}），日志：{self.log}")
            try:
                if httpx.get(self.base + "/healthz", timeout=1.0).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)
        raise RuntimeError(f"uvicorn 启动超时，日志：{self.log}")

    def __exit__(self, *exc: object) -> None:
        try:
            if self.proc is not None and self.proc.poll() is None:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.time() + 15
                while self.proc.poll() is None and time.time() < deadline:
                    time.sleep(0.1)
                if self.proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        finally:
            try:
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass


def _start_redis() -> tuple[str, object | None, threading.Thread | None]:
    url_env = os.environ.get("VALUATION_TEST_REDIS_URL", "").strip()
    if url_env:
        return url_env, None, None
    from fakeredis import TcpFakeServer

    srv = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return f"redis://127.0.0.1:{port}/0", srv, th


def check_redis_limiter(redis_url: str) -> dict:
    """两个独立进程共享同一 Redis 限流窗口：合计仅放行 2 次。"""
    child = (
        "import json;from app import limiter;"
        "lim=limiter.build_limiter();"
        "res=[lim.allow('t_demo:u_analyst:history_query',2,60)[0] for _ in range(3)];"
        "print(json.dumps({'backend':lim.backend,'results':res}))"
    )
    env = dict(os.environ)
    env["VALUATION_REDIS_URL"] = redis_url
    env["PYTHONPATH"] = str(ROOT / "services" / "api") + os.pathsep + env.get("PYTHONPATH", "")
    outs = []
    for _ in range(2):
        raw = subprocess.check_output([sys.executable, "-c", child], cwd=str(ROOT), env=env, text=True).strip()
        outs.append(json.loads(raw.splitlines()[-1]))
    allowed = sum(1 for o in outs for ok in o["results"] if ok)
    assert all(o["backend"] == "redis" for o in outs), f"限流未使用 Redis 后端：{outs}"
    assert allowed == 2, f"双进程合计应仅放行 2 次，实际 {allowed}：{outs}"
    return {"allowed_total": allowed, "processes": outs}


def check_two_worker_crash_resume(dsn: str, redis_url: str, port: int, log: Path) -> dict:
    # ---- 阶段 1：双 worker + agent_crash_step:3 → worker 被硬杀 ----
    crashed = False
    with Server(port=port, workers=2, dsn=dsn, redis_url=redis_url, faults="agent_crash_step:3", log=log) as srv:
        try:
            with httpx.Client(base_url=srv.base, timeout=20) as c:
                c.post("/api/v1/agent/runs", json={"input": INPUT}, headers=ANALYST)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, httpx.ReadTimeout):
            crashed = True
        assert crashed, "双 worker 下请求未按预期被硬杀中断"
        # 主进程应自动拉起新 worker
        deadline = time.time() + 25
        healthy = False
        while time.time() < deadline:
            try:
                if httpx.get(srv.base + "/healthz", timeout=1.0).status_code == 200:
                    healthy = True
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
        assert healthy, "worker 崩溃后主进程未恢复健康"

    # ---- 阶段 2：双 worker 无故障重启 → DB 断点续跑 ----
    with Server(port=port, workers=2, dsn=dsn, redis_url=redis_url, faults="", log=log) as srv:
        with httpx.Client(base_url=srv.base, timeout=60) as c:
            listed = c.get("/api/v1/agent/runs?limit=10", headers=ANALYST).json()
            running = [x for x in listed["items"] if x["status"] == "running"]
            assert len(running) == 1, f"应存在 1 条 running 运行待恢复，实际：{listed}"
            run_id = running[0]["id"]
            resumed = c.post(f"/api/v1/agent/runs/{run_id}/resume", json={}, headers=ANALYST)
            assert resumed.status_code == 200, resumed.text
            body = resumed.json()
            assert body["status"] == "succeeded", body
            assert str(body["eval_value"]) == EXPECTED_EVAL, body
            assert body["report_id"], body
            total = c.get("/api/v1/evaluations", headers=ANALYST).json()["total"]
            assert total == 1, f"续跑后评估记录应仅 1 条，实际 {total}"
            audit = c.get("/api/v1/audit-logs", headers=REVIEWER).json()
            assert audit["chain"]["valid"] is True
            return {"crashed": True, "resumed": True, "eval_value": str(body["eval_value"]),
                    "evaluations": total, "workers": 2}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg-dsn", default=os.environ.get("VALUATION_TEST_PG_DSN", "").strip())
    ap.add_argument("--port", type=int, default=18799)
    args = ap.parse_args()
    if not args.pg_dsn:
        print("ERROR: 需要 --pg-dsn 或 VALUATION_TEST_PG_DSN（PostgreSQL DSN）", file=sys.stderr)
        return 2
    redis_url, srv, _th = _start_redis()
    log = Path(tempfile.gettempdir()) / "verify_multiworker_uvicorn.log"
    try:
        lim = check_redis_limiter(redis_url)
        _drop_schema(args.pg_dsn)
        crash = check_two_worker_crash_resume(args.pg_dsn, redis_url, args.port, log)
        result = {"ok": True, "redis_limiter": lim, "two_worker_crash_resume": crash}
        out = ROOT / "var" / "multiworker_result.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        if log.exists():
            print("--- uvicorn log tail ---", file=sys.stderr)
            print("\n".join(log.read_text(encoding="utf-8", errors="ignore").splitlines()[-25:]), file=sys.stderr)
        return 1
    finally:
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    raise SystemExit(main())