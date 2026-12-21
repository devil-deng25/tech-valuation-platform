"""P1-8 审计归档校验 + 死信重放 + outbox 积压告警测试。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "services" / "api") not in sys.path:
    sys.path.insert(0, str(ROOT / "services" / "api"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from app import config, db, reporting  # noqa: E402
from app.main import create_app  # noqa: E402
from app.security import Principal  # noqa: E402

TOKENS = {
    "admin-token": Principal(user_id="u_admin", role="admin", tenant_id="t_demo", display_name="管理员"),
    "other-admin-token": Principal(user_id="u_other_admin", role="admin", tenant_id="t_other", display_name="他租户管理员"),
    "auditor-token": Principal(user_id="u_auditor", role="auditor", tenant_id="t_demo", display_name="审计员"),
    "analyst-token": Principal(user_id="u_analyst", role="analyst", tenant_id="t_demo", display_name="评估员"),
}
ADMIN = {"Authorization": "Bearer admin-token"}
OTHER_ADMIN = {"Authorization": "Bearer other-admin-token"}
AUDITOR = {"Authorization": "Bearer auditor-token"}
ANALYST = {"Authorization": "Bearer analyst-token"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "object_store_dir", lambda: tmp_path / "objects")
    app = create_app(db_path=str(tmp_path / "test.db"), tokens=TOKENS)
    with TestClient(app) as c:
        yield c


def _seed_dead_letter(db_path: Path, *, report_id: str = "rep-1", tenant_id: str = "t_demo") -> tuple[int, int]:
    """写入报告 + 1 条 dead outbox + 1 条 dead_letter，返回 (dead_letter_id, outbox_id)。"""
    content = "<html><body>report</body></html>"
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    db.insert_report(
        db_path, report_id=report_id, ev_id="ev-1", run_id=None, tenant_id=tenant_id,
        created_by="u_analyst", status="rendered", content=content, sha256=sha,
    )
    payload = {"report_id": report_id, "sha256": sha, "tenant_id": tenant_id}
    oid = db.insert_outbox(db_path, reporting.OUTBOX_TASK_REPORT_UPLOAD, payload)
    db.mark_outbox(db_path, oid, status="dead", last_error="OSError: injected")
    dl_id = db.insert_dead_letter(
        db_path, source=f"outbox:{reporting.OUTBOX_TASK_REPORT_UPLOAD}", payload=payload, error="OSError: injected",
    )
    return dl_id, oid


# --------------------------------------------------------------------------- #
# 审计归档脚本
# --------------------------------------------------------------------------- #
def _seed_audit(db_path: Path) -> None:
    db.init_db(db_path)
    for i in range(3):
        db.append_audit(
            db_path, request_id=f"req-{i}", tenant_id="t_demo", actor_id="u1", actor_role="analyst",
            action="eval.create", resource_type="evaluation", resource_id=f"ev-{i}", outcome="success",
            detail={"i": i},
        )


def _run_script(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "audit_archive_verify.py"), *args],
        capture_output=True, text=True, timeout=60, check=False,
    )


def test_audit_archive_selftest_cli_ok():
    proc = _run_script("--self-test")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["manifest_tamper_detected"] is True
    assert data["audit_tamper_detected"] == {"broken_id": 2, "exit_code": 1}


def test_audit_archive_verify_cli_valid_and_tamper(tmp_path):
    db_path = tmp_path / "audit.db"
    _seed_audit(db_path)
    archive_dir = tmp_path / "archive"
    proc = _run_script("--db", str(db_path), "--archive-dir", str(archive_dir), "--require-nonempty")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    assert report["range"]["count"] == 3
    assert report["verification"]["valid"] is True
    manifest_path = Path(report["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == "valuation-audit-archive/v1"
    assert manifest["head_hash"] == manifest["entries"][-1]["entry_hash"]
    assert manifest["archive_sha256"] == report["archive_sha256"]
    assert (archive_dir / "latest.json").exists()
    assert (archive_dir / "archive_index.jsonl").read_text(encoding="utf-8").strip().count("\n") == 0

    # 再次归档相同内容：清单文件复用且校验通过（幂等）
    proc2 = _run_script("--db", str(db_path), "--archive-dir", str(archive_dir))
    assert proc2.returncode == 0
    assert json.loads(proc2.stdout)["verification"]["valid"] is True

    # 篡改审计记录 → 链校验失败，退出码 1，不产出新的成功归档
    with db.connect(db_path) as conn:
        conn.execute("UPDATE audit_log SET action = 'tampered' WHERE id = 2")
        conn.commit()
    before = set(p.name for p in archive_dir.glob("audit_archive_*.json") if "FAILED" not in p.name)
    proc3 = _run_script("--db", str(db_path), "--archive-dir", str(archive_dir))
    assert proc3.returncode == 1
    bad = json.loads(proc3.stdout)
    assert bad["ok"] is False and bad["reason"] == "audit_chain_invalid" and bad["broken_id"] == 2
    assert Path(bad["failure_report_path"]).exists()
    after = set(p.name for p in archive_dir.glob("audit_archive_*.json") if "FAILED" not in p.name)
    assert before == after


def test_audit_archive_require_nonempty_and_missing_db(tmp_path):
    empty_db = tmp_path / "empty.db"
    db.init_db(empty_db)
    proc = _run_script("--db", str(empty_db), "--archive-dir", str(tmp_path / "a"), "--require-nonempty")
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["reason"] == "audit_log_empty"

    # 空库不加 --require-nonempty 可归档（0 条，创世哈希）
    proc0 = _run_script("--db", str(empty_db), "--archive-dir", str(tmp_path / "a"))
    assert proc0.returncode == 0
    assert json.loads(proc0.stdout)["head_hash"] == db.GENESIS_HASH

    missing = _run_script("--db", str(tmp_path / "nope.db"), "--archive-dir", str(tmp_path / "a"))
    assert missing.returncode == 2
    assert json.loads(missing.stdout)["reason"] == "database_not_found"


def test_audit_archive_manifest_and_hmac_tamper_detection(tmp_path, monkeypatch):
    import audit_archive_verify as aav

    db_path = tmp_path / "audit.db"
    _seed_audit(db_path)
    report = aav.archive_database(db_path, tmp_path / "archive", hmac_key="k-secret")
    manifest = json.loads(Path(report["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["anchors"]["hmac_alg"] == "HMAC-SHA256"
    assert aav.verify_manifest(manifest, hmac_key="k-secret")["valid"] is True
    assert aav.verify_manifest(manifest, hmac_key="wrong-key")["reasons"] == ["hmac_mismatch"]

    tampered = json.loads(json.dumps(manifest))
    tampered["range"]["count"] = 99
    res = aav.verify_manifest(tampered, hmac_key="k-secret")
    assert res["valid"] is False and "archive_sha256_mismatch" in res["reasons"]

    tampered_hash = json.loads(json.dumps(manifest))
    tampered_hash["archive_sha256"] = "0" * 64
    res2 = aav.verify_manifest(tampered_hash, hmac_key="k-secret")
    assert res2["valid"] is False and "hmac_mismatch" in res2["reasons"]

    # 空库清单也可校验
    empty_db = tmp_path / "empty.db"
    db.init_db(empty_db)
    empty = aav.archive_database(empty_db, tmp_path / "archive2", hmac_key="k-secret")
    empty_manifest = json.loads(Path(empty["manifest_path"]).read_text(encoding="utf-8"))
    assert aav.verify_manifest(empty_manifest, hmac_key="k-secret")["valid"] is True


# --------------------------------------------------------------------------- #
# 死信重放
# --------------------------------------------------------------------------- #
def test_dead_letter_replay_success_and_idempotent(client, tmp_path):
    db_path = Path(client.app.state.db_path)
    dl_id, oid = _seed_dead_letter(db_path)
    objects_dir = config.object_store_dir()

    r = client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=ADMIN)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "replayed"
    assert body["report_id"] == "rep-1"
    assert body["replayed_at"]
    assert (objects_dir / "reports" / "rep-1.html").exists()
    assert (objects_dir / "reports" / "rep-1.sha256").exists()

    # 死信标记 replayed，outbox 行同步 done
    dl = db.get_dead_letter(db_path, dl_id)
    assert dl["replayed_at"] and dl["replay_count"] == 1 and dl["last_replay_error"] is None
    ob = [x for x in db.list_outbox(db_path) if x["id"] == oid][0]
    assert ob["status"] == "done"

    # 重复重放 → 409 幂等拒绝
    again = client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=ADMIN)
    assert again.status_code == 409
    assert "已重放" in again.json()["error"]["message"]

    # 审计记录 success
    audit = client.get("/api/v1/audit-logs?limit=200", headers=AUDITOR).json()["items"]
    actions = [(i["action"], i["outcome"], i.get("resource_id")) for i in audit]
    assert ("dead_letter.replay", "success", str(dl_id)) in actions
    assert client.get("/api/v1/audit-logs?limit=200", headers=AUDITOR).json()["chain"]["valid"] is True

    # 死信列表带 payload 与统计
    listing = client.get("/api/v1/dead-letters", headers=AUDITOR).json()
    assert listing["items"][0]["payload"]["report_id"] == "rep-1"
    assert listing["items"][0]["replay_count"] == 1


def test_dead_letter_replay_failure_keeps_dead_letter_and_alerts(client, tmp_path, monkeypatch):
    db_path = Path(client.app.state.db_path)
    dl_id, _ = _seed_dead_letter(db_path)

    def boom(*_a, **_k):
        raise OSError("object store still down")

    monkeypatch.setattr(reporting, "put_report_object", boom)
    r = client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=ADMIN)
    assert r.status_code == 502
    assert "重放失败" in r.json()["error"]["message"]
    dl = db.get_dead_letter(db_path, dl_id)
    assert dl["replayed_at"] is None and dl["replay_count"] == 0
    assert "object store still down" in (dl["last_replay_error"] or "")
    alerts = client.get("/api/v1/alerts", headers=AUDITOR).json()["items"]
    assert any(a["alert_type"] == "DEAD_LETTER_REPLAY_FAILED" and a["severity"] == "high" for a in alerts)
    audit = client.get("/api/v1/audit-logs?limit=200", headers=AUDITOR).json()["items"]
    assert any(i["action"] == "dead_letter.replay" and i["outcome"] == "denied" for i in audit)

    # 恢复后再次重放成功
    monkeypatch.undo()
    ok = client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=ADMIN)
    assert ok.status_code == 200
    assert db.get_dead_letter(db_path, dl_id)["replay_count"] == 1


def test_dead_letter_replay_permissions_and_not_found(client, tmp_path):
    db_path = Path(client.app.state.db_path)
    dl_id, _ = _seed_dead_letter(db_path)
    assert client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=ANALYST).status_code == 403
    assert client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=AUDITOR).status_code == 403
    assert client.post("/api/v1/dead-letters/99999/replay", headers=ADMIN).status_code == 404
    # 跨租户 admin → 404 + CROSS_TENANT_ACCESS 告警
    r = client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=OTHER_ADMIN)
    assert r.status_code == 404
    alerts = client.get("/api/v1/alerts", headers=AUDITOR).json()["items"]
    assert any(a["alert_type"] == "CROSS_TENANT_ACCESS" for a in alerts)
    # 未重放成功前死信保持不变
    assert db.get_dead_letter(db_path, dl_id)["replayed_at"] is None


def test_dead_letter_replay_unsupported_source(client, tmp_path):
    db_path = Path(client.app.state.db_path)
    dl_id = db.insert_dead_letter(db_path, source="other:task", payload={"x": 1}, error="boom")
    r = client.post(f"/api/v1/dead-letters/{dl_id}/replay", headers=ADMIN)
    assert r.status_code == 409
    assert "不支持" in r.json()["error"]["message"]


# --------------------------------------------------------------------------- #
# outbox 积压告警 + drain 死信告警
# --------------------------------------------------------------------------- #
def test_outbox_backlog_alert_threshold_and_age(client, tmp_path, monkeypatch):
    db_path = Path(client.app.state.db_path)
    monkeypatch.setenv("VALUATION_OUTBOX_BACKLOG_THRESHOLD", "1")
    monkeypatch.setenv("VALUATION_OUTBOX_MAX_AGE_S", "3600")
    for i in range(2):
        db.insert_outbox(db_path, reporting.OUTBOX_TASK_REPORT_UPLOAD, {"report_id": f"missing-{i}"})

    stats = reporting.check_outbox_backlog(db_path)
    assert stats["pending"] == 2 and stats["alerted"] is True and stats["threshold"] == 1
    alerts = client.get("/api/v1/alerts", headers=AUDITOR).json()["items"]
    backlog = [a for a in alerts if a["alert_type"] == "OUTBOX_BACKLOG"]
    assert backlog and backlog[-1]["severity"] == "high"
    assert backlog[-1]["detail"]["pending"] == 2

    # API /outbox 暴露统计
    ob = client.get("/api/v1/outbox", headers=ADMIN).json()
    assert ob["stats"]["pending"] == 2 and "oldest_pending_age_s" in ob["stats"]

    # 未超阈值：不新增告警
    monkeypatch.setenv("VALUATION_OUTBOX_BACKLOG_THRESHOLD", "10")
    before = len(client.get("/api/v1/alerts", headers=AUDITOR).json()["items"])
    stats2 = reporting.check_outbox_backlog(db_path)
    assert stats2["alerted"] is False
    after = len(client.get("/api/v1/alerts", headers=AUDITOR).json()["items"])
    assert after == before

    # 超龄告警：最老 pending 年龄超过 max_age_s
    stats3 = reporting.check_outbox_backlog(db_path, threshold=10, max_age_s=-1)
    assert stats3["alerted"] is True


def test_drain_outbox_dead_letter_emits_alerts(client, tmp_path, monkeypatch):
    db_path = Path(client.app.state.db_path)
    content = "<html><body>x</body></html>"
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    db.insert_report(db_path, report_id="rep-drain", ev_id="ev-1", run_id=None, tenant_id="t_demo",
                     created_by="u_analyst", status="rendered", content=content, sha256=sha)
    db.insert_outbox(db_path, reporting.OUTBOX_TASK_REPORT_UPLOAD, {"report_id": "rep-drain", "sha256": sha})

    def boom(*_a, **_k):
        raise OSError("store down")

    monkeypatch.setattr(reporting, "put_report_object", boom)
    res = reporting.drain_outbox(db_path, max_attempts=1)
    assert res == {"done": 0, "failed": 1, "dead": 1}
    dls = db.list_dead_letters(db_path)
    assert len(dls) == 1 and dls[0]["payload"]["report_id"] == "rep-drain"
    assert dls[0]["replayed_at"] is None and dls[0]["replay_count"] == 0
    alerts = client.get("/api/v1/alerts", headers=AUDITOR).json()["items"]
    types = {a["alert_type"] for a in alerts}
    assert "OUTBOX_DEAD_LETTER" in types

    # 恢复对象存储后，死信经 API 重放成功
    monkeypatch.undo()
    r = client.post(f"/api/v1/dead-letters/{dls[0]['id']}/replay", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert (config.object_store_dir() / "reports" / "rep-drain.html").exists()