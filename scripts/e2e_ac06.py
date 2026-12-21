#!/usr/bin/env python3
"""AC-06 端到端演练：真实 uvicorn 子进程 + 真实浏览器（Playwright Chromium）走「纯表单 + 报告渲染」路径。

验收口径（规划文档 §11.2.4 AC-06）：用户从打开页面、提交表单到拿到可下载报告草稿的端到端耗时 < 60s；
本仓库首期「纯表单 + 报告渲染」路径以 **P95 ≤ 10s** 为内控目标（文档抽取列为可选适配器，不计入本路径）。

每轮断言：
- 状态徽标 `succeeded`，评估值与黄金 G01 一致（1093.672188 万元）；
- 报告下载链接可见，且带分析员令牌下载返回 200 + `X-Report-Sha256`（64 位 hex）+ HTML 正文；
- 步骤表 ≥ 6 行（含 planner 与 6 个工具步骤）、测算步骤表非空、阶段耗时分解非空、无 High 发现。

另做一次 UI 阻断路径检查：把基准日改为 2026-12（旧指数）→ 徽标 `blocked`、阻断提示可见、下载链接隐藏、
发现表出现 `RF-L1-010-STALE`。

用法：
    python scripts/e2e_ac06.py [--trials 20] [--port 18790] [--out var/ac06_result.json]
退出码：0 全部通过；1 任一断言失败或超阈值。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
EXPECTED_EVAL = str(GOLDEN["cases"][0]["expected"]["eval_value"])
TOKEN = "dev-analyst-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
AC06_LIMIT_MS = 60_000
FORM_TARGET_MS = 10_000


class Server:
    def __init__(self, *, port: int, workdir: Path) -> None:
        self.port = port
        self.workdir = workdir
        self.proc: subprocess.Popen | None = None
        self.log = workdir / "uvicorn.log"
        self._fh = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "Server":
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": os.pathsep.join([str(ROOT / "services" / "api"), str(ROOT / "packages" / "engine" / "src")]),
                "VALUATION_ENV": "dev",
                "VALUATION_DB_PATH": str(self.workdir / "ac06.db"),
                "VALUATION_REPORTS_DIR": str(self.workdir / "reports"),
                "VALUATION_OBJECT_STORE_DIR": str(self.workdir / "objects"),
                "VALUATION_FAULTS": "",
                # E2E 连续 20+ 次提交会超过默认 120 次/60s 的工具限流配额，演练场景放宽（限流本身由 M1 单测覆盖）
                "VALUATION_TOOL_RATE_LIMIT": "2000/60",
            }
        )
        env.pop("VALUATION_CALC_BUDGET_MS", None)
        self._fh = self.log.open("w")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.port), "--workers", "1"],
            cwd=ROOT, env=env, stdout=self._fh, stderr=subprocess.STDOUT, start_new_session=True,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"服务启动即退出（rc={self.proc.returncode}），日志：{self.log}")
            try:
                if httpx.get(f"{self.base}/healthz", timeout=1.0).status_code == 200:
                    return self
            except Exception:  # noqa: BLE001 - 启动中连接失败属预期
                time.sleep(0.15)
        raise RuntimeError(f"服务启动超时，日志：{self.log}")

    def __exit__(self, *exc: Any) -> None:
        if not self.proc:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            self.proc.wait(timeout=10)
        finally:
            if self._fh:
                self._fh.close()
            self.proc = None


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = max(0, math.ceil(p * len(s)) - 1)
    return round(s[idx], 1)


def run_trial(page, base: str) -> dict[str, Any]:
    page.goto(f"{base}/ui/", wait_until="domcontentloaded")
    page.fill('[data-testid="token-input"]', TOKEN)
    page.evaluate("() => { delete document.body.dataset.done; window.__ac06_done_ts = undefined; }")
    t0 = time.perf_counter()
    page.click('[data-testid="submit-btn"]')
    page.wait_for_function("() => document.body.dataset.done === '1'", timeout=AC06_LIMIT_MS)
    wall_ms = round((time.perf_counter() - t0) * 1000, 1)
    ui_ms = page.evaluate("() => window.__ac06_done_ts - window.__ac06_click_ts")
    badge = page.inner_text('[data-testid="status-badge"]').strip()
    eval_value = page.inner_text('[data-testid="eval-value"]').strip()
    run_id = page.inner_text('[data-testid="run-id"]').strip()
    server_latency = page.inner_text('[data-testid="latency"]').strip()
    phase_ms = page.inner_text('[data-testid="phase-ms"]').strip()
    steps_rows = page.locator('[data-testid="steps-table"] tbody tr').count()
    calc_rows = page.locator('[data-testid="calc-steps"] tbody tr').count()
    high_rows = page.locator('[data-testid="findings-table"] tbody tr td.sev-high').count()
    link = page.locator('[data-testid="report-link"]')
    assert link.is_visible(), "报告下载链接不可见"
    href = link.get_attribute("href") or ""
    assert href.startswith("/api/v1/reports/"), f"非预期报告链接：{href}"

    # 报告可下载：200 + sha256 头 + HTML 正文含关键内容
    resp = page.request.get(base + href, headers=AUTH)
    assert resp.status == 200, f"报告下载失败：{resp.status} {resp.text()[:200]}"
    sha = resp.headers.get("x-report-sha256", "")
    body = resp.text()
    assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha.lower()), f"X-Report-Sha256 异常：{sha}"
    assert "<html" in body.lower() and "评估" in body, "报告正文异常"
    report_bytes = len(body.encode("utf-8"))

    checks = {
        "succeeded": badge == "succeeded",
        "eval_value_match": eval_value == EXPECTED_EVAL,
        "report_link": True,
        "report_download": True,
        "steps_table": steps_rows >= 6,
        "calc_steps": calc_rows > 0,
        "phase_ms": bool(phase_ms) and phase_ms != "—",
        "no_high_findings": high_rows == 0,
    }
    return {
        "run_id": run_id,
        "e2e_ms": wall_ms,
        "ui_ms": round(float(ui_ms), 1),
        "status": badge,
        "eval_value": eval_value,
        "server_latency": server_latency,
        "phase_ms_text": phase_ms,
        "steps_rows": steps_rows,
        "calc_rows": calc_rows,
        "report_bytes": report_bytes,
        "report_sha256": sha,
        "report_url": href,
        "checks": checks,
        "passed": all(checks.values()),
    }


def run_blocked_scenario(page, base: str) -> dict[str, Any]:
    page.goto(f"{base}/ui/", wait_until="domcontentloaded")
    page.fill('[data-testid="token-input"]', TOKEN)
    page.fill('[data-testid="base_date"]', "2026-12")
    page.click('[data-testid="submit-btn"]')
    page.wait_for_function(
        "() => document.querySelector('[data-testid=\"status-badge\"]').textContent.trim() === 'blocked'",
        timeout=30_000,
    )
    blocked_text = page.inner_text('[data-testid="blocked-box"]').strip()
    link_hidden = not page.locator('[data-testid="report-link"]').is_visible()
    findings_text = page.inner_text('[data-testid="findings-table"] tbody')
    checks = {
        "status_blocked": True,
        "blocked_box_visible": bool(blocked_text),
        "report_link_hidden": link_hidden,
        "rule_RF-L1-010-STALE": "RF-L1-010-STALE" in findings_text,
    }
    return {"checks": checks, "blocked_text": blocked_text[:120], "passed": all(checks.values())}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=20)
    ap.add_argument("--port", type=int, default=18790)
    ap.add_argument("--out", default=str(ROOT / "var" / "ac06_result.json"))
    ap.add_argument("--headed", action="store_true", help="调试用：显示浏览器窗口")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="ac06_") as td:
        workdir = Path(td)
        with Server(port=args.port, workdir=workdir) as srv:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=not args.headed)
                context = browser.new_context(viewport={"width": 1440, "height": 960})
                page = context.new_page()
                console_errors: list[str] = []
                page.on("pageerror", lambda e: console_errors.append(str(e)))
                trials = [run_trial(page, srv.base) for _ in range(args.trials)]
                blocked = run_blocked_scenario(page, srv.base)
                browser.close()

    e2e = [t["e2e_ms"] for t in trials]
    ui = [t["ui_ms"] for t in trials]
    passed = sum(1 for t in trials if t["passed"])
    p95 = _pct(e2e, 0.95)
    p50 = _pct(e2e, 0.50)
    payload = {
        "ac06_pass": passed == len(trials) and blocked["passed"] and not console_errors and p95 < AC06_LIMIT_MS,
        "trials": len(trials),
        "trials_passed": passed,
        "ac06_limit_ms": AC06_LIMIT_MS,
        "form_target_ms": FORM_TARGET_MS,
        "e2e_ms": {"p50": p50, "p95": p95, "max": round(max(e2e), 1), "min": round(min(e2e), 1), "samples": e2e},
        "browser_ui_ms": {"p50": _pct(ui, 0.5), "p95": _pct(ui, 0.95)},
        "form_path_target_10s_pass": p95 <= FORM_TARGET_MS,
        "blocked_scenario": blocked,
        "console_errors": console_errors,
        "criteria": "真实浏览器走纯表单+报告渲染：20 次提交全部 succeeded、评估值=黄金值、报告可下载且带 sha256；E2E P95 < 60s（内控目标 ≤10s）",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "results": trials,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"AC-06 E2E：{passed}/{len(trials)} 通过；端到端 P50={p50} ms  P95={p95} ms  max={payload['e2e_ms']['max']} ms（AC-06 上限 {AC06_LIMIT_MS} ms，纯表单内控 {FORM_TARGET_MS} ms）")
    print(f"阻断路径 UI 检查：{'通过' if blocked['passed'] else '失败'} {blocked['checks']}")
    if console_errors:
        print(f"页面 JS 错误：{console_errors[:3]}")
    if passed != len(trials):
        bad = [t for t in trials if not t["passed"]]
        print("未通过样例：", [(t["run_id"], t["checks"]) for t in bad[:3]])
    print(f"结果已写入 {out}")
    print("AC-06 PASS" if payload["ac06_pass"] else "AC-06 FAIL")
    return 0 if payload["ac06_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())