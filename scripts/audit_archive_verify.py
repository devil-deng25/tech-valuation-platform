#!/usr/bin/env python3
"""审计链定期归档校验（P1-8）。

功能：
  1. 调用 db.verify_audit_chain 校验整条审计哈希链（篡改任意记录 → 立即失败）；
  2. 校验通过后生成不可变归档清单（含全量哈希链 entry 摘要、范围、head_hash、archive_sha256）；
  3. 可选本地/外部锚：VALUATION_AUDIT_ANCHOR_HMAC_KEY 计算 HMAC-SHA256（防清单被改），
     并可把清单同步到 WORM/对象存储或外部时间戳服务（通过 VALUATION_AUDIT_ARCHIVE_COPY_CMD，
     参数为清单绝对路径；示例：rclone copy、aws s3 cp --object-lock-mode COMPLIANCE）；
  4. 失败时（链不合法）仍写出 failure 报告并返回退出码 1，供定时任务告警。

用法：
  python scripts/audit_archive_verify.py --db var/valuation.db --archive-dir var/audit_archive
  python scripts/audit_archive_verify.py --db postgresql://... --require-nonempty
  python scripts/audit_archive_verify.py --self-test

退出码：0 = 链有效且归档校验通过；1 = 链无效 / 归档校验失败；2 = 参数或运行错误。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "services" / "api") not in sys.path:
    sys.path.insert(0, str(ROOT / "services" / "api"))

from app import db  # noqa: E402

ARCHIVE_SCHEMA = "valuation-audit-archive/v1"
HASH_PREFIX_CHARS = 16


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _db_kind(db_path: str | Path) -> str:
    try:
        from app import pg

        return "postgres" if pg.is_postgres(str(db_path)) else "sqlite"
    except Exception:  # noqa: BLE001
        return "sqlite"


def _db_label(db_path: str | Path, kind: str) -> str:
    raw = str(db_path)
    if kind == "postgres":
        # 脱敏：不把 DSN 口令/主机写入归档清单
        return "postgresql://<redacted>/" + raw.rsplit("/", 1)[-1]
    return Path(raw).name


def build_manifest(
    db_path: str | Path, *, entries: list[dict[str, Any]], chain: dict[str, Any], created_at: str | None = None,
) -> dict[str, Any]:
    """构建归档清单（不含 archive_sha256 / anchors，由 finalize_manifest 追加）。"""
    kind = _db_kind(db_path)
    hashes = [
        {
            "id": e["id"],
            "ts": e["ts"],
            "prev_hash": (e.get("prev_hash") or "")[:HASH_PREFIX_CHARS],
            "entry_hash": e.get("entry_hash") or "",
        }
        for e in entries
    ]
    head_hash = entries[-1]["entry_hash"] if entries else db.GENESIS_HASH
    core: dict[str, Any] = {
        "schema": ARCHIVE_SCHEMA,
        "service": "valuation-platform",
        "created_at": created_at or utc_now(),
        "database": {"kind": kind, "label": _db_label(db_path, kind)},
        "chain": {
            "valid": bool(chain.get("valid")),
            "checked": int(chain.get("checked") or 0),
            "broken_id": chain.get("broken_id"),
        },
        "range": {
            "first_id": entries[0]["id"] if entries else None,
            "last_id": entries[-1]["id"] if entries else None,
            "first_ts": entries[0]["ts"] if entries else None,
            "last_ts": entries[-1]["ts"] if entries else None,
            "count": len(entries),
        },
        "head_hash": head_hash,
        "entries": hashes,
    }
    return core


def finalize_manifest(core: dict[str, Any], *, hmac_key: str | None = None) -> dict[str, Any]:
    """计算 archive_sha256 与可选 HMAC 锚定字段。"""
    manifest = dict(core)
    digest = _sha256_bytes(_canonical_bytes(core))
    manifest["archive_sha256"] = digest
    anchors: dict[str, Any] = {"local_sha256": digest, "hmac_sha256": None, "hmac_alg": None}
    key = hmac_key if hmac_key is not None else os.environ.get("VALUATION_AUDIT_ANCHOR_HMAC_KEY", "")
    if key:
        anchors["hmac_sha256"] = hmac.new(key.encode("utf-8"), digest.encode("ascii"), hashlib.sha256).hexdigest()
        anchors["hmac_alg"] = "HMAC-SHA256"
    manifest["anchors"] = anchors
    return manifest


def verify_manifest(manifest: dict[str, Any], *, hmac_key: str | None = None) -> dict[str, Any]:
    """校验归档清单自身完整性（archive_sha256 + 可选 HMAC + 链 valid 标记）。"""
    reasons: list[str] = []
    if manifest.get("schema") != ARCHIVE_SCHEMA:
        reasons.append("schema_mismatch")
    core = {k: v for k, v in manifest.items() if k not in ("archive_sha256", "anchors")}
    expected = _sha256_bytes(_canonical_bytes(core))
    if manifest.get("archive_sha256") != expected:
        reasons.append("archive_sha256_mismatch")
    entries = manifest.get("entries") or []
    if entries:
        if manifest.get("head_hash") != entries[-1].get("entry_hash"):
            reasons.append("head_hash_mismatch")
        for i in range(1, len(entries)):
            # 仅校验相邻 entry_hash 字段连续（prev_hash 在清单中为前缀形式）
            cur_prev = str(entries[i].get("prev_hash") or "")
            prev_full = str(entries[i - 1].get("entry_hash") or "")
            if not prev_full.startswith(cur_prev):
                reasons.append(f"entry_link_broken_at_{entries[i].get('id')}")
                break
    elif manifest.get("head_hash") != db.GENESIS_HASH:
        reasons.append("empty_archive_head_mismatch")
    if not (manifest.get("chain") or {}).get("valid", False):
        reasons.append("chain_invalid")
    key = hmac_key if hmac_key is not None else os.environ.get("VALUATION_AUDIT_ANCHOR_HMAC_KEY", "")
    if key:
        anchors = manifest.get("anchors") or {}
        want = hmac.new(key.encode("utf-8"), str(manifest.get("archive_sha256", "")).encode("ascii"), hashlib.sha256).hexdigest()
        if not anchors.get("hmac_sha256") or not hmac.compare_digest(str(anchors.get("hmac_sha256")), want):
            reasons.append("hmac_mismatch")
    return {"valid": not reasons, "reasons": reasons}


def _select_audit_entries(db_path: str | Path) -> list[dict[str, Any]]:
    with db.connect(db_path) as conn:
        rows = conn.execute("SELECT id, ts, prev_hash, entry_hash FROM audit_log ORDER BY id ASC").fetchall()
    return [dict(r) for r in rows]


def _copy_to_external(manifest_path: Path) -> dict[str, Any]:
    """可选外部锚：按 VALUATION_AUDIT_ARCHIVE_COPY_CMD 复制清单到 WORM/对象存储/时间戳服务。"""
    cmd = os.environ.get("VALUATION_AUDIT_ARCHIVE_COPY_CMD", "").strip()
    if not cmd:
        return {"configured": False, "ok": None, "detail": "未配置 VALUATION_AUDIT_ARCHIVE_COPY_CMD（WORM/外部时间戳可选钩子）"}
    argv = [*shlex.split(cmd), str(manifest_path)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
        ok = proc.returncode == 0
        return {"configured": True, "ok": ok, "returncode": proc.returncode, "stderr": (proc.stderr or "")[-300:]}
    except Exception as exc:  # noqa: BLE001
        return {"configured": True, "ok": False, "returncode": None, "error": str(exc)[:300]}


def archive_database(
    db_path: str | Path, archive_dir: str | Path, *, require_nonempty: bool = False, write: bool = True,
    hmac_key: str | None = None, external_copy: bool = False,
) -> dict[str, Any]:
    """校验审计链并生成归档清单；返回结构化报告（含 exit_code）。"""
    created_at = utc_now()
    archive_dir = Path(archive_dir)
    chain = db.verify_audit_chain(db_path)
    entries = _select_audit_entries(db_path)
    report: dict[str, Any] = {
        "generated_at": created_at,
        "database": {"kind": _db_kind(db_path), "label": _db_label(db_path, _db_kind(db_path))},
        "chain": chain,
        "range": {
            "first_id": entries[0]["id"] if entries else None,
            "last_id": entries[-1]["id"] if entries else None,
            "count": len(entries),
        },
    }
    if not chain.get("valid"):
        report["ok"] = False
        report["reason"] = "audit_chain_invalid"
        report["broken_id"] = chain.get("broken_id")
        if write:
            archive_dir.mkdir(parents=True, exist_ok=True)
            fail_path = archive_dir / f"audit_archive_FAILED_{created_at.replace(':', '').replace('-', '')}.json"
            fail_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            report["failure_report_path"] = str(fail_path)
        report["exit_code"] = 1
        return report
    if require_nonempty and not entries:
        report["ok"] = False
        report["reason"] = "audit_log_empty"
        report["exit_code"] = 1
        return report

    core = build_manifest(db_path, entries=entries, chain=chain, created_at=created_at)
    manifest = finalize_manifest(core, hmac_key=hmac_key)
    verification = verify_manifest(manifest, hmac_key=hmac_key)
    report["verification"] = verification
    report["head_hash"] = manifest["head_hash"]
    report["archive_sha256"] = manifest["archive_sha256"]
    report["anchors"] = manifest["anchors"]
    if not verification["valid"]:
        report["ok"] = False
        report["reason"] = "manifest_verification_failed"
        report["exit_code"] = 1
        return report

    if write:
        archive_dir.mkdir(parents=True, exist_ok=True)
        stamp = created_at.replace(":", "").replace("-", "").replace(".", "")
        name = f"audit_archive_{stamp}_{manifest['head_hash'][:12]}.json"
        manifest_path = archive_dir / name
        # 若同内容清单已存在（重跑幂等），不覆盖，直接复用已有文件并校验
        if manifest_path.exists():
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            existing_check = verify_manifest(existing, hmac_key=hmac_key)
            if not existing_check["valid"]:
                report["ok"] = False
                report["reason"] = "existing_archive_corrupted"
                report["exit_code"] = 1
                return report
            report["manifest_path"] = str(manifest_path)
            report["reused_existing"] = True
        else:
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            report["manifest_path"] = str(manifest_path)
            report["reused_existing"] = False
        latest_path = archive_dir / "latest.json"
        latest_path.write_text(json.dumps(
            {"manifest": manifest_path.name, "archive_sha256": manifest["archive_sha256"], "head_hash": manifest["head_hash"],
             "created_at": created_at, "count": len(entries), "chain_valid": True},
            ensure_ascii=False, indent=2), encoding="utf-8")
        with (archive_dir / "archive_index.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "manifest": manifest_path.name, "archive_sha256": manifest["archive_sha256"],
                "head_hash": manifest["head_hash"], "created_at": created_at, "count": len(entries),
                "last_id": manifest["range"]["last_id"],
            }, ensure_ascii=False) + "\n")
        if external_copy:
            ext = _copy_to_external(manifest_path)
            report["external_copy"] = ext
            if ext.get("configured") and not ext.get("ok"):
                report["ok"] = False
                report["reason"] = "external_copy_failed"
                report["exit_code"] = 1
                return report
    report["ok"] = True
    report["exit_code"] = 0
    return report


def _self_test() -> dict[str, Any]:
    """离线自检：构造临时审计库，验证归档生成、链篡改检测、清单篡改检测。"""
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        db_path = td_path / "audit.db"
        db.init_db(db_path)
        for i in range(3):
            db.append_audit(
                db_path, request_id=f"req-{i}", tenant_id="t1", actor_id="u1", actor_role="analyst",
                action="eval.create", resource_type="evaluation", resource_id=f"ev-{i}", outcome="success",
                detail={"i": i},
            )
        archive_dir = td_path / "archive"
        ok_report = archive_database(db_path, archive_dir, hmac_key="selftest-key")
        assert ok_report["ok"] and ok_report["exit_code"] == 0, ok_report
        assert ok_report["range"]["count"] == 3
        manifest_path = Path(ok_report["manifest_path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        tampered_manifest = json.loads(json.dumps(manifest))
        tampered_manifest["range"]["count"] = 999
        manifest_tamper_detected = not verify_manifest(tampered_manifest, hmac_key="selftest-key")["valid"]
        assert manifest_tamper_detected

        # 篡改审计记录 → 链校验必须失败，且不生成归档清单
        with db.connect(db_path) as conn:
            conn.execute("UPDATE audit_log SET detail_json = ? WHERE id = 2", (json.dumps({"i": "tampered"}),))
            conn.commit()
        bad_report = archive_database(db_path, archive_dir, hmac_key="selftest-key")
        assert not bad_report["ok"] and bad_report["exit_code"] == 1 and bad_report["reason"] == "audit_chain_invalid"
        assert bad_report["broken_id"] == 2, bad_report
        return {
            "ok": True,
            "valid_archive": {"count": ok_report["range"]["count"], "manifest": manifest_path.name,
                              "archive_sha256": ok_report["archive_sha256"], "hmac": bool(manifest["anchors"]["hmac_sha256"])},
            "manifest_tamper_detected": manifest_tamper_detected,
            "audit_tamper_detected": {"broken_id": bad_report["broken_id"], "exit_code": bad_report["exit_code"]},
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审计链归档校验（P1-8）")
    parser.add_argument("--db", default=os.environ.get("VALUATION_DB_URL") or os.environ.get("VALUATION_DB_PATH") or str(ROOT / "var" / "valuation.db"))
    parser.add_argument("--archive-dir", default=os.environ.get("VALUATION_AUDIT_ARCHIVE_DIR") or str(ROOT / "var" / "audit_archive"))
    parser.add_argument("--require-nonempty", action="store_true", help="空审计日志视为失败（生产定时任务建议开启）")
    parser.add_argument("--no-write", action="store_true", help="只校验，不落归档清单")
    parser.add_argument("--external-copy", action="store_true", help="执行 VALUATION_AUDIT_ARCHIVE_COPY_CMD 外部锚定（WORM/对象存储/时间戳服务）")
    parser.add_argument("--out", default=None, help="把结构化报告写入指定路径")
    parser.add_argument("--self-test", action="store_true", help="离线自检（临时库 + 篡改检测）")
    args = parser.parse_args(argv)

    try:
        if args.self_test:
            result = _self_test()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        db_path = args.db
        if not str(db_path).startswith(("postgresql://", "postgres://")) and not Path(db_path).exists():
            print(json.dumps({"ok": False, "reason": "database_not_found", "db": db_path}, ensure_ascii=False))
            return 2
        report = archive_database(
            db_path, args.archive_dir, require_nonempty=args.require_nonempty,
            write=not args.no_write, external_copy=args.external_copy,
        )
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(report.get("exit_code", 1))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())