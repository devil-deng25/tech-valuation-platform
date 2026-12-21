"""报告渲染服务（AC-06 / AC-02 #9）：Jinja2 HTML 草稿，可下载、可幂等重放。

- 渲染失败：记录 `reports.status = failed`，**不回滚**已入库的评估结果，上抛 `ReportRenderError(E5003)`；
- 超时：`report_slow_ms` 故障注入；失败注入：`report_fail`；
- 产物同时落盘 `var/reports/{id}.html`（目录由 `config.reports_dir()` 控制）；
- 对象存储归档：渲染成功后「上传」到对象存储适配器目录（`config.object_store_dir()`，本地文件系统实现）；
  上传失败（`object_store_fail` 故障注入或 OSError）不阻断出具 → 写 `outbox(task_type=report_upload)`，
  由 `drain_outbox()` 在后续请求/重启时补偿，超过 `OUTBOX_MAX_ATTEMPTS` 次转入 `dead_letter` 表并留痕。
"""
from __future__ import annotations

import hashlib
import time
import uuid
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import config, db, faults

TEMPLATE_VERSION = "report-v1"
OUTBOX_TASK_REPORT_UPLOAD = "report_upload"
OUTBOX_MAX_ATTEMPTS = 3
_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATE_DIR)),
    autoescape=select_autoescape(["html", "xml", "j2"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


class ReportRenderError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def new_report_id() -> str:
    return "rpt_" + uuid.uuid4().hex[:16]


def render_html(
    *,
    report_id: str,
    created_at: str,
    input_data: dict[str, Any],
    result: dict[str, Any],
    reflection: dict[str, Any] | None = None,
    extraction: dict[str, Any] | None = None,
) -> str:
    detail = result.get("detail") or {}
    pricing = result.get("pricing") or {}
    warnings = result.get("warnings") or []
    findings = (reflection or {}).get("findings") or []
    reflect_summary = ""
    if reflection:
        reflect_summary = f"最高级别 {reflection.get('highest', 'none')}，共 {len(findings)} 条发现"
    tpl = _ENV.get_template("report.html.j2")
    return tpl.render(
        report={"id": report_id, "template_version": TEMPLATE_VERSION, "created_at": created_at, "sha256": None},
        input=input_data,
        result=result,
        detail=detail,
        pricing=pricing,
        warnings=warnings,
        findings=findings,
        reflect_summary=reflect_summary,
        extraction=extraction,
    )


def render_report(
    db_path: str | Path,
    *,
    input_data: dict[str, Any],
    result: dict[str, Any],
    reflection: dict[str, Any] | None = None,
    extraction: dict[str, Any] | None = None,
    ev_id: str | None = None,
    run_id: str | None = None,
    tenant_id: str,
    created_by: str,
) -> dict[str, Any]:
    """渲染报告草稿并落库/落盘；失败注入或模板异常 → ReportRenderError(E5003)。"""
    fc = faults.controller()
    try:
        drain_outbox(db_path)
    except Exception:  # noqa: BLE001 - 补偿失败不影响本次出具
        pass
    slow = fc.consume_value("report_slow_ms")
    if slow:
        time.sleep(slow / 1000.0)
    report_id = new_report_id()
    now = db.utc_now()
    fail = fc.hit("report_fail")
    if fail:
        db.insert_report(
            db_path, report_id=report_id, ev_id=ev_id, run_id=run_id, tenant_id=tenant_id,
            created_by=created_by, status="failed", error="REPORT_FAILED", template_version=TEMPLATE_VERSION,
        )
        raise ReportRenderError("E5003", "报告渲染失败（REPORT_FAILED），评估结果不受影响，可重试", {"report_id": report_id})
    try:
        html = render_html(report_id=report_id, created_at=now, input_data=input_data, result=result, reflection=reflection, extraction=extraction)
    except Exception as exc:  # noqa: BLE001
        db.insert_report(
            db_path, report_id=report_id, ev_id=ev_id, run_id=run_id, tenant_id=tenant_id,
            created_by=created_by, status="failed", error=f"REPORT_FAILED:{type(exc).__name__}", template_version=TEMPLATE_VERSION,
        )
        raise ReportRenderError("E5003", "报告渲染失败（REPORT_FAILED），评估结果不受影响，可重试", {"report_id": report_id, "cause": type(exc).__name__}) from exc
    sha = hashlib.sha256(html.encode("utf-8")).hexdigest()
    html = html.replace("报告哈希（SHA-256）：—", f"报告哈希（SHA-256）：{sha}")
    db.insert_report(
        db_path, report_id=report_id, ev_id=ev_id, run_id=run_id, tenant_id=tenant_id,
        created_by=created_by, status="draft_ready", content=html, sha256=sha, template_version=TEMPLATE_VERSION,
    )
    try:
        out_dir = config.reports_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{report_id}.html").write_text(html, encoding="utf-8")
    except OSError:
        pass
    # 对象存储归档：失败不阻断出具，转 outbox 补偿
    object_status = "stored"
    try:
        put_report_object(report_id, sha, html)
    except OSError:
        object_status = "pending_outbox"
        try:
            db.insert_outbox(db_path, OUTBOX_TASK_REPORT_UPLOAD, {"report_id": report_id, "sha256": sha})
        except Exception:  # noqa: BLE001 - outbox 写失败也不能影响已出具的报告草稿
            object_status = "outbox_enqueue_failed"
    return {
        "report_id": report_id,
        "status": "draft_ready",
        "format": "html",
        "template_version": TEMPLATE_VERSION,
        "sha256": sha,
        "download_url": f"/api/v1/reports/{report_id}/download",
        "ev_id": ev_id,
        "bytes": len(html.encode("utf-8")),
        "object_store": object_status,
    }


def read_report_file(report_id: str) -> str | None:
    if not report_id or "/" in report_id or ".." in report_id:
        return None
    p = config.reports_dir() / f"{report_id}.html"
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# 对象存储适配器（本地文件系统实现）与 outbox 补偿
# --------------------------------------------------------------------------- #
def report_object_path(report_id: str) -> Path:
    if not report_id or "/" in report_id or ".." in report_id:
        raise ValueError("invalid report_id")
    return config.object_store_dir() / "reports" / f"{report_id}.html"


def put_report_object(report_id: str, sha256: str, html: str) -> Path:
    """上传报告对象；`object_store_fail` 故障注入或 IO 失败抛 OSError。"""
    if faults.controller().hit("object_store_fail"):
        raise OSError("object store unavailable (fault-injected)")
    p = report_object_path(report_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".html.tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(p)
    # 元数据旁路文件，便于校验完整性
    (p.parent / f"{report_id}.sha256").write_text(sha256, encoding="utf-8")
    return p


def drain_outbox(db_path: str | Path, *, max_attempts: int = OUTBOX_MAX_ATTEMPTS) -> dict[str, Any]:
    """补偿 outbox 中 pending 的 report_upload 任务；超过上限转 dead_letter。"""
    done = 0
    failed = 0
    dead = 0
    for row in db.list_outbox(db_path, status="pending"):
        if row.get("task_type") != OUTBOX_TASK_REPORT_UPLOAD:
            continue
        payload = row.get("payload") or {}
        report_id = payload.get("report_id") or ""
        try:
            report = db.get_report(db_path, report_id)
            if not report or not report.get("content"):
                raise OSError("report content missing")
            put_report_object(report_id, report.get("sha256") or "", report["content"])
        except Exception as exc:  # noqa: BLE001
            failed += 1
            attempts = int(row.get("attempts") or 0) + 1
            err = f"{type(exc).__name__}: {exc}"[:300]
            if attempts >= max_attempts:
                dead += 1
                db.mark_outbox(db_path, row["id"], status="dead", last_error=err)
                db.insert_dead_letter(db_path, source=f"outbox:{OUTBOX_TASK_REPORT_UPLOAD}", payload=payload, error=err)
            else:
                db.mark_outbox(db_path, row["id"], status="pending", last_error=err)
        else:
            done += 1
            db.mark_outbox(db_path, row["id"], status="done")
    return {"done": done, "failed": failed, "dead": dead}