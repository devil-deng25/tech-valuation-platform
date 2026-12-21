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
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import alerts, config, db, faults, metrics, storage

TEMPLATE_VERSION = "report-v1"
OUTBOX_TASK_REPORT_UPLOAD = "report_upload"
OUTBOX_MAX_ATTEMPTS = 3
OUTBOX_BACKLOG_THRESHOLD_DEFAULT = 5
OUTBOX_MAX_AGE_S_DEFAULT = 3600


class DeadLetterReplayError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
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


def put_report_object(report_id: str, sha256: str, html: str) -> Any:
    """上传报告对象（经对象存储适配器：local 文件系统 / S3 兼容）；失败抛 OSError 走 outbox 补偿。"""
    _safe_id = report_id
    if not _safe_id or "/" in _safe_id or ".." in _safe_id:
        raise ValueError("invalid report_id")
    return storage.get_object_store().put_report(report_id, sha256, html)


def read_report_object(report_id: str) -> str | None:
    """从对象存储适配器读取报告 HTML；不存在返回 None，存储不可用抛 OSError。"""
    if not report_id or "/" in report_id or ".." in report_id:
        return None
    return storage.get_object_store().get_report(report_id)


def object_store_exists(report_id: str) -> bool:
    if not report_id or "/" in report_id or ".." in report_id:
        return False
    return storage.get_object_store().exists(report_id)


def drain_outbox(db_path: str | Path, *, max_attempts: int = OUTBOX_MAX_ATTEMPTS) -> dict[str, Any]:
    """补偿 outbox 中 pending 的 report_upload 任务；超过上限转 dead_letter 并告警。"""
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
                dl_id = db.insert_dead_letter(db_path, source=f"outbox:{OUTBOX_TASK_REPORT_UPLOAD}", payload=payload, error=err)
                try:
                    alerts.emit_alert(
                        db_path, alert_type="OUTBOX_DEAD_LETTER", severity="high", tenant_id=None,
                        actor_id="system", actor_role="system", request_id=None,
                        resource_type="outbox", resource_id=str(row["id"]),
                        detail={"dead_letter_id": dl_id, "task_type": OUTBOX_TASK_REPORT_UPLOAD,
                                "report_id": report_id, "attempts": attempts, "error": err},
                    )
                except Exception:  # pragma: no cover
                    pass
            else:
                db.mark_outbox(db_path, row["id"], status="pending", last_error=err)
        else:
            done += 1
            db.mark_outbox(db_path, row["id"], status="done")
    try:
        check_outbox_backlog(db_path)
    except Exception:  # pragma: no cover - 统计/告警失败不影响补偿结果
        pass
    return {"done": done, "failed": failed, "dead": dead}


def outbox_stats(db_path: str | Path) -> dict[str, Any]:
    """补偿队列统计：pending / dead / dead_letters 计数与最老 pending 任务年龄（秒）。"""
    pending = db.list_outbox(db_path, status="pending")
    dead = db.list_outbox(db_path, status="dead")
    dead_letters = db.list_dead_letters(db_path)
    oldest_age = 0.0
    if pending:
        now = datetime.now(timezone.utc)
        for row in pending:
            try:
                created = datetime.fromisoformat(str(row.get("created_at")))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                oldest_age = max(oldest_age, max(0.0, (now - created).total_seconds()))
            except (TypeError, ValueError):
                continue
    return {
        "pending": len(pending), "dead": len(dead), "dead_letters": len(dead_letters),
        "oldest_pending_age_s": round(oldest_age, 3),
    }


def check_outbox_backlog(
    db_path: str | Path, *, threshold: int | None = None, max_age_s: float | None = None,
) -> dict[str, Any]:
    """outbox 积压告警（P1-8）：pending 数超过阈值或最老任务等待超过 max_age_s → OUTBOX_BACKLOG 告警。"""
    if threshold is None:
        try:
            threshold = int(os.environ.get("VALUATION_OUTBOX_BACKLOG_THRESHOLD", str(OUTBOX_BACKLOG_THRESHOLD_DEFAULT)))
        except ValueError:
            threshold = OUTBOX_BACKLOG_THRESHOLD_DEFAULT
    if max_age_s is None:
        try:
            max_age_s = float(os.environ.get("VALUATION_OUTBOX_MAX_AGE_S", str(OUTBOX_MAX_AGE_S_DEFAULT)))
        except ValueError:
            max_age_s = float(OUTBOX_MAX_AGE_S_DEFAULT)
    stats = outbox_stats(db_path)
    metrics.set_backlog(pending=stats["pending"], dead=stats["dead"], dead_letters=stats["dead_letters"])
    breached = stats["pending"] > threshold or (stats["pending"] > 0 and stats["oldest_pending_age_s"] > max_age_s)
    stats.update({"threshold": threshold, "max_age_s": max_age_s, "alerted": False})
    if breached:
        stats["alerted"] = True
        try:
            alerts.emit_alert(
                db_path, alert_type="OUTBOX_BACKLOG", severity="high", tenant_id=None,
                actor_id="system", actor_role="system", request_id=None,
                resource_type="outbox", resource_id="pending",
                detail={"pending": stats["pending"], "dead": stats["dead"], "dead_letters": stats["dead_letters"],
                        "oldest_pending_age_s": stats["oldest_pending_age_s"], "threshold": threshold, "max_age_s": max_age_s},
            )
        except Exception:  # pragma: no cover
            pass
    return stats


def replay_dead_letter(db_path: str | Path, dead_letter_id: int) -> dict[str, Any]:
    """死信重放（P1-8）：重新执行 report_upload 补偿；成功标记 replayed_at 并同步对应 outbox 行。"""
    dl = db.get_dead_letter(db_path, dead_letter_id)
    if dl is None:
        raise DeadLetterReplayError("E7104", f"死信记录不存在：{dead_letter_id}", status_code=404)
    expected_source = f"outbox:{OUTBOX_TASK_REPORT_UPLOAD}"
    if dl.get("source") != expected_source:
        raise DeadLetterReplayError("E7102", f"不支持重放的死信来源：{dl.get('source')}", status_code=409)
    if dl.get("replayed_at"):
        raise DeadLetterReplayError("E7103", "该死信已重放成功，无需重复重放", status_code=409)
    payload = dl.get("payload") or {}
    report_id = payload.get("report_id") or ""
    try:
        report = db.get_report(db_path, report_id)
        if not report or not report.get("content"):
            raise OSError("report content missing")
        if report.get("tenant_id") is not None and payload.get("tenant_id") and report["tenant_id"] != payload["tenant_id"]:
            raise OSError("tenant mismatch")
        put_report_object(report_id, report.get("sha256") or "", report["content"])
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"[:300]
        db.mark_dead_letter_replayed(db_path, dead_letter_id, replayed=False, error=err)
        raise DeadLetterReplayError("E7101", f"死信重放失败：{err}", status_code=502) from exc
    db.mark_dead_letter_replayed(db_path, dead_letter_id, replayed=True)
    # 同步把对应 dead 状态的 outbox 行置为 done（同一 report_id）
    for row in db.list_outbox(db_path, status="dead"):
        rp = row.get("payload") or {}
        if row.get("task_type") == OUTBOX_TASK_REPORT_UPLOAD and rp.get("report_id") == report_id:
            db.mark_outbox(db_path, row["id"], status="done", last_error="replayed via /dead-letters")
    try:
        check_outbox_backlog(db_path)
    except Exception:  # pragma: no cover
        pass
    return {"id": dead_letter_id, "status": "replayed", "report_id": report_id,
            "sha256": report.get("sha256"), "replayed_at": db.get_dead_letter(db_path, dead_letter_id).get("replayed_at")}