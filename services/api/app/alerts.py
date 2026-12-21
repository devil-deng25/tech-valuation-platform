"""安全告警：落库 alert_log + 结构化日志 + 可选 Webhook 推送。

- 告警落库在 `alert_log` 表（可按租户查询：GET /api/v1/alerts）；
- 同时以 logger `valuation.alert` 输出 `SECURITY_ALERT {...}` 结构化日志，便于接入采集器；
- 若设置环境变量 `VALUATION_ALERT_WEBHOOK`，后台线程异步 POST 一条 JSON 告警（失败不影响业务）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

from . import db, faults

logger = logging.getLogger("valuation.alert")

# 故障注入「告警通道挂起」的模拟时长（秒）：只发生在后台线程，不阻塞业务
HANG_SECONDS = 2.5


def emit_alert(
    db_path: str,
    *,
    alert_type: str,
    severity: str,
    tenant_id: str | None,
    actor_id: str | None,
    actor_role: str | None,
    request_id: str | None,
    resource_type: str | None,
    resource_id: str | None,
    detail: dict[str, Any] | None = None,
) -> int | None:
    ts = datetime.now(timezone.utc).isoformat()
    detail = detail or {}
    alert_id: int | None = None
    try:
        alert_id = db.insert_alert(
            db_path,
            ts=ts,
            alert_type=alert_type,
            severity=severity,
            tenant_id=tenant_id,
            actor_id=actor_id,
            actor_role=actor_role,
            request_id=request_id,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail,
        )
    except Exception:  # pragma: no cover - 告警落库失败不应改变业务流程
        logger.exception("failed to persist alert")

    record = {
        "alert_id": alert_id,
        "ts": ts,
        "alert_type": alert_type,
        "severity": severity,
        "tenant_id": tenant_id,
        "actor_id": actor_id,
        "actor_role": actor_role,
        "request_id": request_id,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "detail": detail,
    }
    logger.warning("SECURITY_ALERT %s", json.dumps(record, ensure_ascii=False, separators=(",", ":")))

    webhook = os.environ.get("VALUATION_ALERT_WEBHOOK")
    hang = faults.controller().hit("alert_hang")
    if hang:
        # 故障注入：模拟告警通道挂起。必须发生在后台线程，业务响应不受影响（AC-02 F11）
        def _hang() -> None:
            time.sleep(HANG_SECONDS)
            logger.warning("ALERT_CHANNEL_HANG_SIMULATED seconds=%s", HANG_SECONDS)

        threading.Thread(target=_hang, daemon=True).start()
        return alert_id
    if webhook:
        def _post() -> None:
            try:
                req = urllib.request.Request(
                    webhook,
                    data=json.dumps(record, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:  # noqa: S310
                    resp.read()
            except Exception:  # pragma: no cover
                logger.exception("alert webhook push failed")

        threading.Thread(target=_post, daemon=True).start()
    return alert_id