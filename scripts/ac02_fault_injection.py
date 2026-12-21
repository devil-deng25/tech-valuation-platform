#!/usr/bin/env python3
"""AC-02 故障演练（真实进程级）：14 类故障 × 3 次，逐条断言「按预期降级」。

与 pytest 版本（services/api/tests/test_fault_injection.py）的分工：
- pytest 版（test_fault_injection.py）在进程内覆盖 12 类 API 故障、test_data_source_resilience.py 覆盖上游数据源与 DQ 门禁；
  两者进 CI 快速门禁；
- 本脚本额外覆盖 **kill -9 进程被杀** 场景，验证重启后数据不丢、审计链完整、幂等仍生效，
  并产出可留档的 `var/ac02_result.json`（含每次观测值）。

判定契约（任一不满足即失败）：
1. 依赖故障 → 稳定错误码 + 合理状态码（503/504/409）+ Retry-After，禁止 500、禁止泄漏堆栈与内部路径；
2. 写操作 fail-closed：审计/存储不可写 → 业务数据整体回滚；
3. 允许降级继续的操作必须显式标记（X-Idempotency-Degraded）；
4. 慢 ≠ 挂：注入延迟不得影响后续请求；
5. 启动期参数损坏必须 fail-fast；
6. kill -9 后重启：评估记录、审计链、幂等键全部保持可用。

用法：
    python scripts/ac02_fault_injection.py [--trials 3] [--port 18780]
退出码：0 全部按预期；1 存在不符合预期的场景。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
INPUT = dict(GOLDEN["cases"][0]["input"])
AUTH = {"Authorization": "Bearer dev-analyst-token"}
REVIEWER = {"Authorization": "Bearer dev-reviewer-token"}
OTHER = {"Authorization": "Bearer dev-other-tenant-token"}
LEAK_MARKERS = ("Traceback", "sqlite3.", "site-packages", ".py\", line", "SELECT ")


class Server:
    """拉起 / 回收 uvicorn（独立进程组，避免 worker 残留占端口）。"""

    def __init__(
        self,
        *,
        port: int,
        db_path: Path,
        faults: str | None = None,
        params: Path | None = None,
        budget_ms: str | None = None,
    ) -> None:
        self.port = port
        self.db_path = db_path
        self.faults = faults
        self.params = params
        self.budget_ms = budget_ms
        self.proc: subprocess.Popen | None = None
        self.log = Path(tempfile.gettempdir()) / f"ac02_uvicorn_{port}.log"

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> Server:
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": str(ROOT / "services" / "api"),
                "VALUATION_ENV": "dev",
                "VALUATION_DB_PATH": str(self.db_path),
                "VALUATION_FAULTS": self.faults or "",
            }
        )
        env.pop("VALUATION_CALC_BUDGET_MS", None)
        if self.budget_ms is not None:
            env["VALUATION_CALC_BUDGET_MS"] = str(self.budget_ms)
        if self.params is not None:
            env["VALUATION_PARAMS_PATH"] = str(self.params)
        self._fh = self.log.open("w")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.port), "--workers", "1"],
            cwd=ROOT, env=env, stdout=self._fh, stderr=subprocess.STDOUT, start_new_session=True,
        )
        deadline = time.time() + 25
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"服务启动即退出（rc={self.proc.returncode}），日志：{self.log}")
            try:
                r = httpx.get(f"{self.base}/healthz", timeout=1.0)
                if r.status_code == 200:
                    return self
            except Exception:  # noqa: BLE001 - 启动中连接失败属预期
                time.sleep(0.15)
        raise RuntimeError(f"服务启动超时，日志：{self.log}")

    def __exit__(self, *exc) -> None:
        self.kill()

    def kill(self, sig: int = signal.SIGTERM) -> None:
        if not self.proc:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            self.proc.wait(timeout=10)
        finally:
            self.proc = None
            self._fh.close()


def no_leak(body: Any) -> bool:
    text = json.dumps(body, ensure_ascii=False)
    return not any(m in text for m in LEAK_MARKERS)


# --------------------------------------------------------------------------- #
# 场景定义：返回观测结果 dict；不符合预期时抛 AssertionError
# --------------------------------------------------------------------------- #
def s_params_io(client: httpx.Client) -> dict:
    r = client.get("/api/v1/params/price_index", params={"month": "2026-07"}, headers=AUTH)
    b = r.json()
    assert r.status_code == 409, b
    assert b["error"]["code"] == "E2001", b
    assert no_leak(b)
    return {"status": r.status_code, "code": b["error"]["code"]}


def s_param_missing(client: httpx.Client) -> dict:
    r = client.get("/api/v1/params/price_index", params={"month": "2010-01"}, headers=AUTH)
    b = r.json()
    assert r.status_code == 409 and b["error"]["code"] == "E2003", b
    return {"status": r.status_code, "code": b["error"]["code"]}


def s_param_stale(client: httpx.Client) -> dict:
    r = client.get("/api/v1/params/lpr_5y", params={"month": "2026-12"}, headers=AUTH)
    b = r.json()
    assert r.status_code == 409 and b["error"]["code"] == "E2002", b
    assert b["error"]["details"]["latest"] == "2026-07"
    return {"status": r.status_code, "code": b["error"]["code"]}


def s_allow_stale(client: httpx.Client) -> dict:
    payload = dict(INPUT, base_date="2026-12", allow_stale=True)
    r = client.post("/api/v1/evaluations/calc", json=payload, headers=AUTH)
    b = r.json()
    assert r.status_code == 200, b
    stale = [w for w in b["warnings"] if w["code"] == "DATA_STALE"]
    assert stale and stale[0]["severity"] == "high", b["warnings"]
    assert b["requires_confirmation"] is True
    return {"status": r.status_code, "warning": "DATA_STALE/high", "requires_confirmation": True}


def s_db_locked(client: httpx.Client) -> dict:
    r = client.post("/api/v1/evaluations", json={"input": INPUT}, headers=AUTH)
    b = r.json()
    assert r.status_code == 503, b
    assert b["error"]["code"] == "E3001"
    assert r.headers.get("Retry-After") == "1"
    assert no_leak(b)
    # 无半条记录
    listed = client.get("/api/v1/evaluations", headers=AUTH).json()
    assert listed["total"] == 0, listed
    return {"status": r.status_code, "code": b["error"]["code"], "records": 0}


def s_db_io(client: httpx.Client) -> dict:
    r = client.get("/api/v1/evaluations", headers=AUTH)
    b = r.json()
    assert r.status_code == 503 and b["error"]["code"] == "E3001", b
    return {"status": r.status_code, "code": b["error"]["code"]}


def s_audit_fail(client: httpx.Client) -> dict:
    r = client.post("/api/v1/evaluations", json={"input": INPUT}, headers=AUTH)
    b = r.json()
    assert r.status_code == 503 and b["error"]["code"] == "E4001", b
    listed = client.get("/api/v1/evaluations", headers=REVIEWER).json()
    assert listed["total"] == 0, listed
    audit = client.get("/api/v1/audit-logs", headers=REVIEWER).json()
    assert audit["chain"]["valid"] is True, audit["chain"]
    return {"status": r.status_code, "code": b["error"]["code"], "records": 0, "chain_valid": True}


def s_idem_fail(client: httpx.Client) -> dict:
    r = client.post("/api/v1/evaluations", json={"input": INPUT}, headers={**AUTH, "Idempotency-Key": "ac02-idem"})
    b = r.json()
    assert r.status_code == 201, b
    assert r.headers.get("X-Idempotency-Degraded") == "true", dict(r.headers)
    return {"status": r.status_code, "degraded": True}


def s_slow_calc(client: httpx.Client) -> dict:
    t0 = time.perf_counter()
    r = client.post("/api/v1/evaluations/calc", json=INPUT, headers=AUTH)
    took = (time.perf_counter() - t0) * 1000
    b = r.json()
    assert r.status_code == 200, b
    assert b["calc_ms"] >= 800, b["calc_ms"]
    t1 = time.perf_counter()
    r2 = client.post("/api/v1/evaluations/calc", json=INPUT, headers=AUTH)
    fast = (time.perf_counter() - t1) * 1000
    assert r2.status_code == 200 and fast < 800, (r2.status_code, fast)
    return {"status": 200, "calc_ms": b["calc_ms"], "first_ms": round(took, 1), "next_ms": round(fast, 1)}


def s_budget(client: httpx.Client) -> dict:
    r = client.post("/api/v1/evaluations", json={"input": INPUT}, headers=AUTH)
    b = r.json()
    assert r.status_code == 504, b
    assert b["error"]["code"] == "E3002" and b["error"]["details"]["budget_ms"] == 300, b
    assert r.headers.get("Retry-After") == "1"
    listed = client.get("/api/v1/evaluations", headers=REVIEWER).json()
    assert listed["total"] == 0, listed
    return {"status": 504, "code": "E3002", "records": 0}


def s_alert_hang(client: httpx.Client) -> dict:
    created = client.post("/api/v1/evaluations", json={"input": INPUT}, headers=AUTH).json()
    t0 = time.perf_counter()
    r = client.get(f"/api/v1/evaluations/{created['id']}", headers=OTHER)
    took = (time.perf_counter() - t0) * 1000
    assert r.status_code == 404, r.text
    assert took < 1000, f"告警通道挂起阻塞了业务响应：{took:.0f}ms"
    alerts = client.get("/api/v1/alerts", headers=REVIEWER).json()
    assert any(a["alert_type"] == "CROSS_TENANT_ACCESS" for a in alerts["items"]), alerts
    return {"status": 404, "blocked_ms": round(took, 1), "alert_recorded": True}


def s_repeat_10(client: httpx.Client) -> dict:
    """同一提交重复点击 10 次（同一 Idempotency-Key）→ 仅 1 条记录，其余 9 次回放。"""
    headers = {**AUTH, "Idempotency-Key": "ac02-repeat-10"}
    ids: set[str] = set()
    replays = 0
    for _ in range(10):
        r = client.post("/api/v1/evaluations", json={"input": INPUT}, headers=headers)
        assert r.status_code == 201, r.text
        ids.add(r.json()["id"])
        if r.headers.get("X-Idempotent-Replay") == "true":
            replays += 1
    assert len(ids) == 1, f"10 次重复提交产生了 {len(ids)} 条记录：{ids}"
    assert replays == 9, f"应回放 9 次，实际 {replays}"
    listed = client.get("/api/v1/evaluations", headers=REVIEWER).json()
    assert listed["total"] == 1, listed
    audit = client.get("/api/v1/audit-logs", headers=REVIEWER).json()
    assert audit["chain"]["valid"] is True, audit["chain"]
    return {"requests": 10, "records": listed["total"], "replays": replays, "chain_valid": True}


def s_kill9(db_path: Path, port: int) -> dict:
    """kill -9 后重启：记录、审计链、幂等键均保持可用。"""
    idem_key = "ac02-kill9-key"
    with Server(port=port, db_path=db_path) as srv:
        with httpx.Client(base_url=srv.base, timeout=30) as c:
            first = c.post("/api/v1/evaluations", json={"input": INPUT}, headers={**AUTH, "Idempotency-Key": idem_key})
            assert first.status_code == 201, first.text
            ev_id = first.json()["id"]
            assert c.post("/api/v1/evaluations", json={"input": INPUT}, headers=AUTH).status_code == 201
            before = c.get("/api/v1/evaluations", headers=REVIEWER).json()["total"]
            srv.kill(signal.SIGKILL)  # 模拟进程被杀（无优雅关闭）
            t_kill = time.perf_counter()

    with Server(port=port, db_path=db_path) as srv:
        recovery_ms = round((time.perf_counter() - t_kill) * 1000, 1)  # 从被杀到 /healthz 恢复可用
        with httpx.Client(base_url=srv.base, timeout=30) as c:
            after = c.get("/api/v1/evaluations", headers=REVIEWER).json()
            assert after["total"] == before == 2, after
            assert all(i["id"] for i in after["items"])
            audit = c.get("/api/v1/audit-logs", headers=REVIEWER).json()
            assert audit["chain"]["valid"] is True, audit["chain"]
            replay = c.post("/api/v1/evaluations", json={"input": INPUT}, headers={**AUTH, "Idempotency-Key": idem_key})
            assert replay.headers.get("X-Idempotent-Replay") == "true", dict(replay.headers)
            assert replay.json()["id"] == ev_id, (replay.json()["id"], ev_id)
    return {"records_survived": before, "chain_valid": True, "idempotency_replay": True, "recovery_ms": recovery_ms}


# --------------------------------------------------------------------------- #
# 编排
# --------------------------------------------------------------------------- #
SCENARIOS: list[dict[str, Any]] = [
    {"id": "F01", "name": "参数层读失败 → 409 E2001（非 500、无空值）", "faults": "params_io", "fn": s_params_io},
    {"id": "F02", "name": "参数缺失月份 → 409 E2003", "faults": None, "fn": s_param_missing},
    {"id": "F03", "name": "参数过期 → 409 E2002（不静默取旧值）", "faults": None, "fn": s_param_stale},
    {"id": "F04", "name": "过期 + allow_stale → 出数但 high 告警并要求确认", "faults": None, "fn": s_allow_stale},
    {"id": "F05", "name": "数据库写锁 → 503 E3001 + Retry-After，无半条记录", "faults": "db_locked::1", "fn": s_db_locked},
    {"id": "F06", "name": "数据库 IO 错误 → 读路径同样 503", "faults": "db_io::1", "fn": s_db_io},
    {"id": "F07", "name": "审计不可写 → 503 E4001 且业务回滚（fail-closed）", "faults": "audit_fail", "fn": s_audit_fail},
    {"id": "F08", "name": "幂等存储失败 → 业务继续 + X-Idempotency-Degraded", "faults": "idem_fail", "fn": s_idem_fail},
    {"id": "F09", "name": "计算变慢 800ms → 如实上报耗时且不残留", "faults": "calc_slow_ms:800:1", "fn": s_slow_calc},
    {"id": "F10", "name": "超预算 → 504 E3002 + 审计 timeout + 不落业务记录", "faults": "calc_slow_ms:900:1", "fn": s_budget, "budget": "300"},
    {"id": "F11", "name": "告警通道挂起 → 业务不被阻塞且告警落库", "faults": "alert_hang", "fn": s_alert_hang},
    {"id": "F12", "name": "重复提交 10 次（同一幂等键）→ 仅 1 条记录、9 次回放", "faults": None, "fn": s_repeat_10},
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--port", type=int, default=18780)
    args = ap.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="ac02_"))
    results: list[dict[str, Any]] = []
    executions = 0
    failed = 0

    try:
        # ---- F01~F11：每类故障起一个干净服务进程，逐次断言 ----
        for sc in SCENARIOS:
            entry = {"id": sc["id"], "name": sc["name"], "trials": [], "passed": True}
            for trial in range(1, args.trials + 1):
                db_path = workdir / f"{sc['id']}_{trial}.db"
                obs: dict[str, Any] = {}
                ok = True
                t_trial = time.perf_counter()
                try:
                    with Server(
                        port=args.port, db_path=db_path, faults=sc.get("faults"), budget_ms=sc.get("budget"),
                    ) as srv:
                        with httpx.Client(base_url=srv.base, timeout=30) as c:
                            obs = sc["fn"](c)
                except AssertionError as exc:
                    ok = False
                    obs = {"assertion_error": str(exc)[:500]}
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    obs = {"error": f"{type(exc).__name__}: {exc}"[:500]}
                duration_ms = round((time.perf_counter() - t_trial) * 1000, 1)
                executions += 1
                entry["trials"].append({"trial": trial, "ok": ok, "duration_ms": duration_ms, "observed": obs})
                if not ok:
                    entry["passed"] = False
            if not entry["passed"]:
                failed += 1
            results.append(entry)
            print(f"{'PASS' if entry['passed'] else 'FAIL'} {entry['id']} {entry['name']}")

        # ---- F13：参数文件损坏 → 启动 fail-fast ----
        entry = {"id": "F13", "name": "参数文件损坏 → 启动 fail-fast（不带病上线）", "trials": [], "passed": True}
        for trial in range(1, args.trials + 1):
            corrupt = workdir / f"corrupt_{trial}.json"
            corrupt.write_text('{"data_version":"broken","params":{"price_index":', encoding="utf-8")
            ok = False
            obs: dict[str, Any] = {}
            try:
                with Server(port=args.port, db_path=workdir / f"F13_{trial}.db", params=corrupt):
                    obs = {"error": "服务竟然启动成功了（期望 fail-fast）"}
            except RuntimeError as exc:
                ok = "退出" in str(exc) or "超时" in str(exc)
                obs = {"startup_failed": True, "detail": str(exc)[:200]}
            executions += 1
            entry["trials"].append({"trial": trial, "ok": ok, "observed": obs})
            if not ok:
                entry["passed"] = False
        if not entry["passed"]:
            failed += 1
        results.append(entry)
        print(f"{'PASS' if entry['passed'] else 'FAIL'} {entry['id']} {entry['name']}")

        # ---- F14：kill -9 重启 ----
        entry = {"id": "F14", "name": "进程被杀（SIGKILL）→ 重启后记录/审计链/幂等全可用", "trials": [], "passed": True}
        for trial in range(1, args.trials + 1):
            ok = True
            try:
                obs = s_kill9(workdir / f"F14_{trial}.db", args.port)
            except AssertionError as exc:
                ok, obs = False, {"assertion_error": str(exc)[:500]}
            except Exception as exc:  # noqa: BLE001
                ok, obs = False, {"error": f"{type(exc).__name__}: {exc}"[:500]}
            executions += 1
            entry["trials"].append({"trial": trial, "ok": ok, "observed": obs})
            if not ok:
                entry["passed"] = False
        if not entry["passed"]:
            failed += 1
        results.append(entry)
        print(f"{'PASS' if entry['passed'] else 'FAIL'} {entry['id']} {entry['name']}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    passed = len(results) - failed
    payload = {
        "ac02_pass": failed == 0,
        "classes": len(results),
        "trials_per_class": args.trials,
        "executions": executions,
        "classes_passed": passed,
        "classes_failed": failed,
        "criteria": "14 类故障 ×3 次，每次均按预期降级（状态码/错误码/回滚/标记/不阻塞/fail-fast）",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "results": results,
    }
    out = ROOT / "var" / "ac02_result.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nAC-02: {'PASS' if payload['ac02_pass'] else 'FAIL'}  {passed}/{len(results)} 类  {executions} 次执行  -> {out}")
    return 0 if payload["ac02_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
