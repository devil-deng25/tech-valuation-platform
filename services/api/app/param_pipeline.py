"""参数发布闭环（P1-6）：effective 之后自动生成候选参数 → DQ 严格门禁 → 黄金用例重生成与对齐 → 差异报告。

流程：
1. `build_candidate`：以当前生效参数（`data/clean/params_clean.json`）为基线，应用发布单
   `payload.overrides`（`{dataset: {month: value}}`）或整份 `payload.candidate_params`，生成新 `data_version` 候选；
2. `evaluate_candidate`：
   - **DQ 严格门禁**：复用 `scripts/run_dq_pipeline.py::run_dq` + 豁免清单；存在未豁免 high 级问题 → 不通过；
   - **黄金用例重生成**：复用 `scripts/generate_golden_cases.py::ref_calc`（独立参考实现）按候选参数重算 67 组用例；
   - **引擎对齐**：用 `valuation_engine.calculate` + 候选 `ParamStore` 重算全部用例，与独立参考实现逐条比对（容差同黄金用例 0.01 万元）；
   - **差异报告**：与仓库基线 `tests/golden/cases.json` 对比，列出评估值发生变化的用例（基线值 / 候选值 / 差值）；
3. 候选文件与完整差异报告落盘 `var/param_candidates/{release_id}/`（不覆盖线上参数文件）；
   门禁通过 → 发布单保持 `effective`，失败 → 状态置为 `gate_failed` 并保留报告以便复核/撤回。

生效时间窗口与撤回（`db.py` / `main.py`）：
- `effective_from` / `effective_until`（YYYY-MM，闭区间）记录在发布单上；`expire_param_releases()` 将过期单置为 `expired`；
- `revoke_param_release()` 支持对 `effective` 发布单撤回（→ `revoked`，写审计，保留候选与报告供追溯）；
- `GET /api/v1/param-releases/active?month=YYYY-MM` 返回该月生效的发布单。
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import alerts, config, db, metrics

MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
MONEY_TOL = Decimal("0.01")
_ALLOWED_TOP_KEYS = {"overrides", "candidate_params", "source_pr", "etl_run_id", "reason"}


class ParamPipelineError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _repo_root() -> Path:
    return config.REPO_ROOT


def _baseline_params_path() -> Path:
    env = config.params_path()
    return env if env else _repo_root() / "data" / "clean" / "params_clean.json"


def _candidate_root() -> Path:
    env = os.environ.get("VALUATION_PARAM_CANDIDATE_DIR", "").strip()
    return Path(env).expanduser() if env else _repo_root() / "var" / "param_candidates"


_SCRIPT_CACHE: dict[str, Any] = {}


def _load_script(name: str, rel_path: str) -> Any:
    if name in _SCRIPT_CACHE:
        return _SCRIPT_CACHE[name]
    path = _repo_root() / rel_path
    spec = importlib.util.spec_from_file_location(f"_valuation_{name}", path)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ParamPipelineError("E6001", f"无法加载脚本 {rel_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _SCRIPT_CACHE[name] = mod
    return mod


def _norm_month(m: Any) -> str:
    s = str(m).strip().replace(".", "-")
    mm = MONTH_RE.match(s)
    if not mm:
        raise ParamPipelineError("E6010", f"非法月份（需 YYYY-MM）：{m!r}")
    return s


def _month_idx(m: str) -> int:
    y, mo = m.split("-")
    return int(y) * 12 + int(mo) - 1


def _idx_month(i: int) -> str:
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def _refresh_dataset_meta(series: dict[str, Any]) -> dict[str, Any]:
    months = sorted(series)
    if not months:
        return {"earliest": None, "latest": None, "count": 0, "missing_months": []}
    present = {_month_idx(m) for m in months}
    lo, hi = min(present), max(present)
    missing = [_idx_month(i) for i in range(lo, hi + 1) if i not in present]
    return {"earliest": months[0], "latest": months[-1], "count": len(months), "missing_months": missing}


def build_candidate(base_doc: dict[str, Any], *, data_version: str, payload: dict[str, Any] | None = None,
                    release_id: str | None = None) -> dict[str, Any]:
    """基于当前参数文档生成候选（深拷贝，不修改基线）。"""
    if not data_version or not str(data_version).strip():
        raise ParamPipelineError("E6011", "data_version 不能为空")
    payload = payload or {}
    unknown = set(payload) - _ALLOWED_TOP_KEYS
    if unknown:
        raise ParamPipelineError("E6012", f"payload 含不支持的字段：{sorted(unknown)}（支持 overrides / candidate_params）")
    cand = copy.deepcopy(base_doc)
    base_params = cand.get("params") or {}
    if not isinstance(base_params, dict):
        raise ParamPipelineError("E6013", "基线参数文件缺少 params 对象")

    if "candidate_params" in payload:
        cp = payload["candidate_params"]
        if isinstance(cp, dict) and isinstance(cp.get("params"), dict):
            cp = cp["params"]
        if not isinstance(cp, dict) or not cp:
            raise ParamPipelineError("E6014", "candidate_params 必须是非空参数对象 {dataset: {month: value}}")
        for ds, series in cp.items():
            if ds not in base_params:
                raise ParamPipelineError("E6015", f"candidate_params 含未知数据集：{ds}")
            if not isinstance(series, dict) or not series:
                raise ParamPipelineError("E6016", f"candidate_params.{ds} 必须是非空对象")
            cand["params"][ds] = {_norm_month(k): str(v) for k, v in series.items()}

    overrides = payload.get("overrides") or {}
    if overrides:
        if not isinstance(overrides, dict):
            raise ParamPipelineError("E6017", "overrides 必须是 {dataset: {month: value}} 对象")
        for ds, series in overrides.items():
            if ds not in base_params:
                raise ParamPipelineError("E6015", f"overrides 含未知数据集：{ds}（支持 {sorted(base_params)}）")
            if not isinstance(series, dict):
                raise ParamPipelineError("E6017", f"overrides.{ds} 必须是 {{month: value}} 对象")
            for month, value in series.items():
                m = _norm_month(month)
                if isinstance(value, bool) or value is None:
                    raise ParamPipelineError("E6018", f"overrides.{ds}.{m} 取值必须为数值")
                try:
                    dv = Decimal(str(value))
                except (InvalidOperation, ValueError):
                    raise ParamPipelineError("E6018", f"overrides.{ds}.{m} 不是合法数值：{value!r}") from None
                if not dv.is_finite():
                    raise ParamPipelineError("E6018", f"overrides.{ds}.{m} 必须为有限数值")
                cand["params"][ds][m] = format(dv.normalize(), "f") if dv == dv.to_integral_value() and "." not in str(value) else str(value).strip()

    # 数据集序列按月份排序 + 刷新 meta
    meta = cand.setdefault("meta", {})
    for ds, series in cand["params"].items():
        if isinstance(series, dict):
            cand["params"][ds] = {k: series[k] for k in sorted(series)}
            prev_meta = meta.get(ds) if isinstance(meta.get(ds), dict) else {}
            new_meta = _refresh_dataset_meta(cand["params"][ds])
            new_meta = {**prev_meta, **new_meta}
            meta[ds] = new_meta

    now = datetime.now(timezone.utc).isoformat()
    cand["data_version"] = str(data_version).strip()
    cand["generated_at"] = now
    src = cand.setdefault("source", {})
    if isinstance(src, dict):
        src["candidate_of"] = base_doc.get("data_version")
        if release_id:
            src["release_id"] = release_id
        if payload.get("source_pr"):
            src["source_pr"] = payload.get("source_pr")
        if payload.get("etl_run_id"):
            src["etl_run_id"] = payload.get("etl_run_id")
    return cand


def _dq_gate(candidate_doc: dict[str, Any], waivers_path: Path) -> dict[str, Any]:
    dq = _load_script("dq", "scripts/run_dq_pipeline.py")
    thresholds = {k: Decimal(v) for k, v in dq.DEFAULTS.items()}
    for k, v in (candidate_doc.get("thresholds") or {}).items():
        try:
            thresholds[k] = Decimal(str(v))
        except (InvalidOperation, ValueError):
            continue
    params = candidate_doc.get("params") or {}
    clean, issues, _notes = dq.run_dq(params, thresholds)
    waivers = dq.load_waivers(waivers_path) if waivers_path.exists() else []
    dq.apply_waivers(issues, waivers)
    unwaived = [i for i in issues if not i.get("waived")]
    high = [i for i in unwaived if i.get("severity") == "high"]
    # 额外校验：候选与 DQ 清洗结果应基本一致（防止非数值/非法键被静默丢弃）
    shape_ok = set(clean.keys()) == set(params.keys()) and all(len(clean[k]) == len(params[k]) for k in params)
    return {
        "passed": (not high) and shape_ok,
        "total_issues": len(issues),
        "unwaived_issues": len(unwaived),
        "high_unwaived_issues": len(high),
        "shape_ok": shape_ok,
        "issues": [
            {"rule_id": i.get("rule_id"), "severity": i.get("severity"), "dataset": i.get("dataset"),
             "month": i.get("month"), "message": i.get("message"), "waived": bool(i.get("waived"))}
            for i in issues[:30]
        ],
    }


def _golden_gate(candidate_doc: dict[str, Any], candidate_path: Path, baseline_golden_path: Path) -> dict[str, Any]:
    gen = _load_script("golden", "scripts/generate_golden_cases.py")
    from valuation_engine import ParamStore, calculate

    store = ParamStore(candidate_path)
    params = candidate_doc["params"]
    baseline_doc = json.loads(baseline_golden_path.read_text(encoding="utf-8"))
    baseline = {c["id"]: c for c in baseline_doc.get("cases", [])}
    cases = gen.build_cases()
    aligned = 0
    mismatched: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for c in cases:
        ref = gen.ref_calc(c["input"], params)
        ref_eval = Decimal(str(ref["detail"]["eval_value"]))
        res = calculate(c["input"], store=store)
        eng_eval = Decimal(str(res.detail.eval_value))
        if res.ok and abs(eng_eval - ref_eval) <= MONEY_TOL:
            aligned += 1
        else:
            mismatched.append({"id": c["id"], "engine": str(eng_eval), "reference": str(ref_eval)})
        b = baseline.get(c["id"])
        if b is not None:
            base_eval = Decimal(str(b["expected"]["eval_value"]))
            if base_eval != ref_eval:
                changed.append({
                    "id": c["id"], "group": c.get("group"),
                    "baseline": str(base_eval), "candidate": str(ref_eval),
                    "delta": str((ref_eval - base_eval).quantize(Decimal("0.000001"))),
                })
    changed.sort(key=lambda x: abs(Decimal(x["delta"])), reverse=True)
    return {
        "passed": aligned == len(cases) and not mismatched,
        "total": len(cases),
        "aligned": aligned,
        "mismatched": mismatched[:20],
        "changed_vs_baseline_count": len(changed),
        "unchanged_vs_baseline_count": len(cases) - len(changed),
        "changed_vs_baseline": changed[:50],
        "engine_version": getattr(res, "engine_version", None),
        "data_version": candidate_doc.get("data_version"),
    }


def evaluate_candidate(
    candidate_doc: dict[str, Any], *, candidate_path: Path, release_id: str | None = None,
    waivers_path: Path | None = None, baseline_golden_path: Path | None = None,
) -> dict[str, Any]:
    root = _repo_root()
    waivers_path = waivers_path or root / "data" / "quality" / "dq_waivers.json"
    baseline_golden_path = baseline_golden_path or root / "tests" / "golden" / "cases.json"
    candidate_path.parent.mkdir(parents=True, exist_ok=True)
    candidate_path.write_text(json.dumps(candidate_doc, ensure_ascii=False, indent=1), encoding="utf-8")
    dq_report = _dq_gate(candidate_doc, waivers_path)
    golden_report = _golden_gate(candidate_doc, candidate_path, baseline_golden_path)
    passed = bool(dq_report["passed"] and golden_report["passed"])
    report = {
        "release_id": release_id,
        "data_version": candidate_doc.get("data_version"),
        "candidate_of": (candidate_doc.get("source") or {}).get("candidate_of"),
        "candidate_path": _display_path(candidate_path),
        "candidate_sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "passed": passed,
        "dq": dq_report,
        "golden": golden_report,
    }
    return report


def _display_path(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(_repo_root().resolve()))
    except Exception:  # noqa: BLE001
        return str(p)


def run_release_pipeline(db_path: str | Path, release_id: str, *, base_params_path: Path | None = None) -> dict[str, Any]:
    """对已批准（effective）发布单执行候选生成 + DQ/黄金门禁；返回并落库报告。"""
    row = db.get_param_release(db_path, release_id)
    if row is None:
        raise ParamPipelineError("E6000", f"参数发布单不存在：{release_id}")
    out_dir = _candidate_root() / release_id
    candidate_path = out_dir / "params_candidate.json"
    report: dict[str, Any]
    try:
        base_path = base_params_path or _baseline_params_path()
        base_doc = json.loads(Path(base_path).read_text(encoding="utf-8"))
        candidate_doc = build_candidate(base_doc, data_version=str(row["data_version"]), payload=row.get("payload") or {}, release_id=release_id)
        report = evaluate_candidate(candidate_doc, candidate_path=candidate_path, release_id=release_id)
        status = "effective" if report["passed"] else "gate_failed"
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "E6099")
        message = getattr(exc, "message", f"{type(exc).__name__}: {exc}")
        report = {
            "release_id": release_id, "data_version": row["data_version"], "passed": False,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "error": {"code": code, "message": message},
        }
        status = "gate_failed"
    report["status"] = status
    (out_dir).mkdir(parents=True, exist_ok=True)
    try:
        (out_dir / "release_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:  # pragma: no cover
        pass
    db.update_param_release_result(
        db_path, release_id, status=status,
        report=report, candidate_path=report.get("candidate_path"),
    )
    metrics.inc_param_release("pass" if status == "effective" else "fail")
    if status != "effective":
        try:
            alerts.emit_alert(
                db_path, alert_type="PARAM_RELEASE_GATE_FAILED", severity="high",
                tenant_id=row.get("tenant_id"), actor_id=row.get("approved_by") or row.get("created_by"),
                actor_role=row.get("approved_role") or "system", request_id=None,
                resource_type="param_release", resource_id=release_id,
                detail={"data_version": row.get("data_version"), "error": report.get("error"),
                        "dq_high": (report.get("dq") or {}).get("high_unwaived_issues"),
                        "golden_mismatched": len((report.get("golden") or {}).get("mismatched") or [])},
            )
        except Exception:  # pragma: no cover
            pass
    return {"status": status, "report": report}


def evaluate_params_file(params_path: str | Path, *, data_version: str | None = None,
                         baseline_golden_path: Path | None = None, release_id: str = "cli") -> dict[str, Any]:
    """CLI/ETL 入口：对给定参数文件（如 data/clean/params_clean.json）跑 DQ + 黄金重生成 + 差异报告。"""
    p = Path(params_path)
    doc = json.loads(p.read_text(encoding="utf-8"))
    if data_version:
        doc["data_version"] = data_version
    out_dir = _candidate_root() / release_id
    out_path = out_dir / "params_candidate.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    # 写临时候选文件供 ParamStore 读取
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    report = evaluate_candidate(doc, candidate_path=out_path, release_id=release_id, baseline_golden_path=baseline_golden_path)
    report["status"] = "passed" if report["passed"] else "gate_failed"
    (out_dir / "release_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


__all__ = [
    "ParamPipelineError", "build_candidate", "evaluate_candidate", "run_release_pipeline", "evaluate_params_file",
]