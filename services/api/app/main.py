"""科技成果评估平台 API（FastAPI）。

能力（Phase 1 基础）：
- 确定性测算：POST /api/v1/evaluations/calc（唯一计算入口，直接调用 valuation_engine）
- 评估记录：创建 / 列表 / 详情 / 复核确认（租户隔离 + 对象级权限）
- 参数查询：GET /api/v1/params/{dataset}（精确月份，过期/缺失显式报错）
- 治理与审计：GET /api/v1/audit-logs（哈希链可校验）、GET /api/v1/dq/issues、GET /api/v1/meta
- 幂等：写接口支持 Idempotency-Key（相同 key + 相同请求体回放；不同请求体 409）
- 所有越权（403）与跨租户访问（404）均写审计链
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException
from valuation_engine import (
    ENGINE_VERSION,
    DataUnavailableError,
    EngineError,
    InputValidationError,
    ParamStore,
    ValuationInput,
    calculate,
    get_default_store,
)
from valuation_engine.months import normalize_month
from valuation_engine.params import KNOWN_DATASETS

from . import alerts, config, db
from .security import (
    ROLE_PERMISSIONS,
    Principal,
    get_principal,
    has_permission,
    load_tokens,
    record_denial,
    require_permission,
)


class EvaluationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: ValuationInput


def _error_response(
    status_code: int,
    code: str,
    message: str,
    request_id: str | None,
    *,
    field: str | None = None,
    details: dict | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {"code": code, "message": message, "field": field, "details": details or {}},
            "request_id": request_id,
        },
        headers=headers,
    )


def _request_hash(obj: Any) -> str:
    """对归一化后的请求模型做规范化 JSON 哈希（字段顺序无关）。"""
    canonical = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _idempotency_precheck(request: Request, principal: Principal, endpoint: str, request_hash: str):
    """返回 (key, request_hash, replay_response)。无 Idempotency-Key 时三者均为 None。"""
    key = request.headers.get("Idempotency-Key")
    if not key:
        return None, None, None
    row = db.get_idempotency(request.app.state.db_path, principal.tenant_id, endpoint, key)
    if row is None:
        return key, request_hash, None
    if row["request_hash"] != request_hash:
        return key, request_hash, _error_response(
            409, "IDEMPOTENCY_CONFLICT", "相同 Idempotency-Key 对应的请求体不一致",
            request.state.request_id, details={"idempotency_key": key},
        )
    replay = JSONResponse(
        status_code=int(row["status_code"]),
        content=json.loads(row["response_json"]),
        headers={"X-Idempotent-Replay": "true"},
    )
    return key, request_hash, replay


def create_app(
    db_path: str | None = None,
    tokens: dict[str, Principal] | None = None,
    clean_dir: str | None = None,
) -> FastAPI:
    app = FastAPI(
        title="科技成果评估平台 API",
        version="0.1.0",
        description="成本法自动测算 · 确定性引擎 · RBAC · 审计链 · 幂等",
    )
    resolved_db = str(db_path or config.db_path())
    db.init_db(resolved_db)
    app.state.db_path = resolved_db
    app.state.tokens = tokens if tokens is not None else load_tokens()
    app.state.params_store: ParamStore = get_default_store(config.params_path())
    app.state.clean_dir = str(clean_dir or config.clean_dir())
    app.state.clean_doc = json.loads(app.state.params_store.path.read_text(encoding="utf-8"))

    # ------------------------------ 中间件：Request-Id 与耗时 ------------------------------ #
    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:16]}"
        request.state.request_id = rid
        start = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-Id"] = rid
        response.headers["X-Elapsed-Ms"] = f"{(time.perf_counter() - start) * 1000:.2f}"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    # ------------------------------ 统一错误处理 ------------------------------ #
    @app.exception_handler(EngineError)
    async def engine_error_handler(request: Request, exc: EngineError):
        status = 422 if isinstance(exc, InputValidationError) else 409
        return _error_response(
            status, exc.code, exc.message, getattr(request.state, "request_id", None),
            field=exc.field, details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        first = errors[0] if errors else {}
        loc = [str(x) for x in first.get("loc", []) if x != "body"]
        field = ".".join(loc) or None
        msg = first.get("msg", "请求体校验失败")
        compact = [
            {"loc": [str(x) for x in e.get("loc", [])], "msg": e.get("msg"), "type": e.get("type")}
            for e in errors[:10]
        ]
        return _error_response(
            422, "E1002", f"请求体校验失败：{field + '：' if field else ''}{msg}",
            getattr(request.state, "request_id", None), field=field, details={"errors": compact},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException):
        code_map = {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 409: "CONFLICT"}
        code = code_map.get(exc.status_code, f"HTTP_{exc.status_code}")
        return _error_response(
            exc.status_code, code, str(exc.detail), getattr(request.state, "request_id", None),
            headers=getattr(exc, "headers", None),
        )

    # ------------------------------ 公共接口 ------------------------------ #
    @app.get("/healthz")
    def healthz(request: Request):
        return {
            "status": "ok",
            "service": "valuation-api",
            "engine_version": ENGINE_VERSION,
            "data_version": request.app.state.params_store.data_version,
        }

    @app.get("/api/v1/meta")
    def meta(request: Request, principal: Principal = Depends(get_principal)):
        clean_doc = request.app.state.clean_doc
        return {
            "engine_version": ENGINE_VERSION,
            "data_version": request.app.state.params_store.data_version,
            "quality": clean_doc.get("quality", {}),
            "coverage": clean_doc.get("meta", {}),
            "source": clean_doc.get("source", {}),
            "role": principal.role,
            "permissions": sorted(ROLE_PERMISSIONS.get(principal.role, set())),
        }

    @app.get("/api/v1/params/{dataset}")
    def get_param(
        dataset: str,
        request: Request,
        month: str = Query(..., description="YYYY-MM 或 YYYY.MM"),
        principal: Principal = Depends(require_permission("param:query", "param.query")),
    ):
        if dataset not in KNOWN_DATASETS:
            raise HTTPException(status_code=404, detail=f"未知参数集 {dataset}")
        try:
            m = normalize_month(month)
        except ValueError as exc:
            raise InputValidationError(str(exc), field="month") from exc
        store: ParamStore = request.app.state.params_store
        earliest, latest = store.available_range(dataset)
        if m < earliest:
            raise DataUnavailableError(
                f"参数 {dataset} 缺失月份 {m}（早于最早覆盖月 {earliest}）", field=dataset, code="E2003",
                details={"dataset": dataset, "month": m, "available": [earliest, latest]},
            )
        if m > latest:
            raise DataUnavailableError(
                f"参数 {dataset} 数据过期：请求 {m}，最新生效月 {latest}", field=dataset, code="E2002",
                details={"dataset": dataset, "month": m, "latest": latest},
            )
        val = store.get_exact(dataset, m)
        safe = {k: str(v) for k, v in val.items()} if isinstance(val, dict) else str(val)
        return JSONResponse(
            {"dataset": dataset, "month": m, "value": safe, "data_version": store.data_version}
        )

    # ------------------------------ 测算 ------------------------------ #
    @app.post("/api/v1/evaluations/calc")
    def calc(
        inp: ValuationInput,
        request: Request,
        principal: Principal = Depends(require_permission("calc:run", "calc.evaluation")),
    ):
        endpoint = "POST /api/v1/evaluations/calc"
        key, request_hash, replay = _idempotency_precheck(
            request, principal, endpoint, _request_hash(inp.model_dump(mode="json"))
        )
        if replay is not None:
            return replay

        started = time.perf_counter()
        result = calculate(inp, request.app.state.params_store)
        calc_ms = (time.perf_counter() - started) * 1000
        rid = request.state.request_id

        audit_id, _ = db.append_audit(
            request.app.state.db_path,
            request_id=rid,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role,
            action="calc.evaluation",
            resource_type="calculation",
            resource_id=None,
            outcome="success",
            detail={
                "eval_value": str(result.detail.eval_value),
                "engine_version": result.engine_version,
                "data_version": result.data_version,
                "warnings": [w.code for w in result.warnings],
                "requires_confirmation": result.requires_confirmation,
                "calc_ms": round(calc_ms, 3),
            },
        )

        payload: dict[str, Any] = result.model_dump(mode="json")
        payload["request_id"] = rid
        payload["audit_id"] = audit_id
        payload["calc_ms"] = round(calc_ms, 3)
        # 服务端处理耗时口径（AC-05）：处理器入口 → 响应体就绪（含引擎计算、审计落库、结果序列化；不含网络/渲染/报告）
        elapsed_ms = (time.perf_counter() - started) * 1000
        payload["elapsed_ms"] = round(elapsed_ms, 3)
        if key and request_hash:
            db.save_idempotency(
                request.app.state.db_path, tenant_id=principal.tenant_id, endpoint=endpoint,
                key=key, request_hash=request_hash, status_code=200, response=payload,
            )
        return JSONResponse(status_code=200, content=payload)

    # ------------------------------ 评估记录 ------------------------------ #
    @app.post("/api/v1/evaluations", status_code=201)
    def create_evaluation(
        body: EvaluationCreateRequest,
        request: Request,
        principal: Principal = Depends(require_permission("eval:create", "evaluation.create")),
    ):
        endpoint = "POST /api/v1/evaluations"
        key, request_hash, replay = _idempotency_precheck(
            request, principal, endpoint, _request_hash(body.input.model_dump(mode="json"))
        )
        if replay is not None:
            return replay

        rid = request.state.request_id
        result = calculate(body.input, request.app.state.params_store)
        ev_id = "ev_" + uuid.uuid4().hex[:12]
        input_json = body.input.model_dump(mode="json")
        result_json = result.model_dump(mode="json")
        db.insert_evaluation(
            request.app.state.db_path,
            ev_id=ev_id,
            tenant_id=principal.tenant_id,
            created_by=principal.user_id,
            status="draft",
            engine_version=result.engine_version,
            data_version=result.data_version,
            input_data=input_json,
            result_data=result_json,
            eval_value=str(result.detail.eval_value),
            request_id=rid,
            idempotency_key=key,
        )
        audit_id, _ = db.append_audit(
            request.app.state.db_path,
            request_id=rid,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role,
            action="evaluation.create",
            resource_type="evaluation",
            resource_id=ev_id,
            outcome="success",
            detail={
                "eval_value": str(result.detail.eval_value),
                "engine_version": result.engine_version,
                "data_version": result.data_version,
                "warnings": [w.code for w in result.warnings],
                "requires_confirmation": result.requires_confirmation,
            },
        )
        row = db.get_evaluation(request.app.state.db_path, ev_id)
        payload = {
            "id": ev_id,
            "status": "draft",
            "created_by": principal.user_id,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "engine_version": result.engine_version,
            "data_version": result.data_version,
            "eval_value": str(result.detail.eval_value),
            "input": input_json,
            "result": result_json,
            "request_id": rid,
            "audit_id": audit_id,
        }
        if key and request_hash:
            db.save_idempotency(
                request.app.state.db_path, tenant_id=principal.tenant_id, endpoint=endpoint,
                key=key, request_hash=request_hash, status_code=201, response=payload,
            )
        return JSONResponse(status_code=201, content=payload)

    @app.get("/api/v1/evaluations")
    def list_evaluations(
        request: Request,
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(get_principal),
    ):
        can_tenant = has_permission(principal, "eval:read:tenant")
        can_own = has_permission(principal, "eval:read:own")
        if not (can_tenant or can_own):
            record_denial(
                request, principal, action="evaluation.list", resource_type="endpoint",
                resource_id=request.url.path, reason="missing_permission",
            )
            raise HTTPException(status_code=403, detail="当前角色无评估记录查看权限")
        rows, total = db.list_evaluations(
            request.app.state.db_path, principal.tenant_id,
            None if can_tenant else principal.user_id, limit, offset,
        )
        items = [
            {
                "id": r["id"], "status": r["status"], "created_by": r["created_by"],
                "created_at": r["created_at"], "updated_at": r["updated_at"],
                "engine_version": r["engine_version"], "data_version": r["data_version"],
                "eval_value": str(r["eval_value"]),
            }
            for r in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/v1/evaluations/{ev_id}")
    def get_evaluation(
        ev_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),
    ):
        row = db.get_evaluation(request.app.state.db_path, ev_id)
        if row is None:
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if row["tenant_id"] != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path,
                alert_type="CROSS_TENANT_ACCESS",
                severity="high",
                tenant_id=row["tenant_id"],
                actor_id=principal.user_id,
                actor_role=principal.role,
                request_id=request.state.request_id,
                resource_type="evaluation",
                resource_id=ev_id,
                detail={"action": "evaluation.read", "actor_tenant": principal.tenant_id, "resource_tenant": row["tenant_id"]},
            )
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if not has_permission(principal, "eval:read:tenant"):
            if not (has_permission(principal, "eval:read:own") and row["created_by"] == principal.user_id):
                record_denial(
                    request, principal, action="evaluation.read", resource_type="evaluation",
                    resource_id=ev_id, reason="not_owner",
                )
                raise HTTPException(status_code=403, detail="无权访问他人的评估记录")
        return {
            "id": row["id"], "status": row["status"], "created_by": row["created_by"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "engine_version": row["engine_version"], "data_version": row["data_version"],
            "eval_value": str(row["eval_value"]),
            "input": json.loads(row["input_json"]), "result": json.loads(row["result_json"]),
            "request_id": row["request_id"],
        }

    @app.post("/api/v1/evaluations/{ev_id}/confirm")
    def confirm_evaluation(
        ev_id: str,
        request: Request,
        principal: Principal = Depends(require_permission("eval:review", "evaluation.confirm")),
    ):
        row = db.get_evaluation(request.app.state.db_path, ev_id)
        if row is None:
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if row["tenant_id"] != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path,
                alert_type="CROSS_TENANT_ACCESS",
                severity="high",
                tenant_id=row["tenant_id"],
                actor_id=principal.user_id,
                actor_role=principal.role,
                request_id=request.state.request_id,
                resource_type="evaluation",
                resource_id=ev_id,
                detail={"action": "evaluation.confirm", "actor_tenant": principal.tenant_id, "resource_tenant": row["tenant_id"]},
            )
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if row["status"] == "confirmed":
            raise HTTPException(status_code=409, detail="该评估记录已复核确认，不能重复确认")
        if row["status"] != "draft":
            raise HTTPException(status_code=409, detail=f"当前状态 {row['status']} 不可确认")
        updated_at = db.set_evaluation_status(request.app.state.db_path, ev_id, "confirmed")
        rid = request.state.request_id
        audit_id, _ = db.append_audit(
            request.app.state.db_path,
            request_id=rid, tenant_id=principal.tenant_id, actor_id=principal.user_id,
            actor_role=principal.role, action="evaluation.confirm", resource_type="evaluation",
            resource_id=ev_id, outcome="success",
            detail={"from_status": "draft", "to_status": "confirmed"},
        )
        return {"id": ev_id, "status": "confirmed", "updated_at": updated_at, "request_id": rid, "audit_id": audit_id}

    # ------------------------------ 审计与数据质量 ------------------------------ #
    @app.get("/api/v1/audit-logs")
    def audit_logs(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(require_permission("audit:read", "audit.read")),
    ):
        rows, total = db.list_audit_logs(request.app.state.db_path, principal.tenant_id, limit, offset)
        chain = db.verify_audit_chain(request.app.state.db_path)
        return {
            "items": [db.audit_row_to_dict(r) for r in rows],
            "total": total, "limit": limit, "offset": offset,
            "chain": chain,
        }

    @app.get("/api/v1/dq/issues")
    def dq_issues(
        request: Request,
        severity: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=500),
        principal: Principal = Depends(require_permission("dq:read", "dq.read")),
    ):
        path = config.clean_dir() / "dq_issues.json"
        if request.app.state.clean_dir:
            from pathlib import Path

            path = Path(request.app.state.clean_dir) / "dq_issues.json"
        if not path.exists():
            return {"available": False, "summary": {}, "total_filtered": 0, "issues": []}
        doc = json.loads(path.read_text(encoding="utf-8"))
        issues = doc.get("issues", [])
        if severity:
            issues = [i for i in issues if i.get("severity") == severity]
        return {
            "available": True, "summary": doc.get("summary", {}),
            "total_filtered": len(issues), "issues": issues[:limit],
        }

    @app.get("/api/v1/alerts")
    def list_alerts(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(require_permission("alert:read", "alert.read")),
    ):
        rows, total = db.list_alerts(request.app.state.db_path, principal.tenant_id, limit, offset)
        return {
            "items": [db.alert_row_to_dict(r) for r in rows],
            "total": total, "limit": limit, "offset": offset,
        }

    return app


app = create_app()