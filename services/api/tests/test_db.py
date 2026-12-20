"""审计链防篡改与幂等存储的单元测试。"""
from __future__ import annotations

from app import db


def _append(db_path, i: int):
    return db.append_audit(
        db_path, request_id=f"r{i}", tenant_id="t1", actor_id="u1", actor_role="analyst",
        action="test.action", resource_type="test", resource_id=str(i), outcome="success", detail={"i": i},
    )


def test_audit_chain_valid_and_tamper_detected(tmp_path):
    p = tmp_path / "audit.db"
    db.init_db(p)
    ids = [_append(p, i)[0] for i in range(3)]

    res = db.verify_audit_chain(p)
    assert res == {"valid": True, "checked": 3, "broken_id": None}

    # 篡改中间一条记录的 detail_json
    with db.connect(p) as conn:
        conn.execute("UPDATE audit_log SET detail_json = ? WHERE id = ?", ('{"i":999}', ids[1]))
        conn.commit()
    res = db.verify_audit_chain(p)
    assert res["valid"] is False
    assert res["broken_id"] == ids[1]


def test_idempotency_store_roundtrip(tmp_path):
    p = tmp_path / "idem.db"
    db.init_db(p)
    assert db.get_idempotency(p, "t1", "POST /x", "k1") is None
    db.save_idempotency(p, tenant_id="t1", endpoint="POST /x", key="k1", request_hash="h1", status_code=200, response={"ok": True})
    row = db.get_idempotency(p, "t1", "POST /x", "k1")
    assert row is not None and row["request_hash"] == "h1"
    # 不同租户互不可见
    assert db.get_idempotency(p, "t2", "POST /x", "k1") is None
    # 相同主键重复写入被忽略（不覆盖首次结果）
    db.save_idempotency(p, tenant_id="t1", endpoint="POST /x", key="k1", request_hash="h2", status_code=200, response={"ok": False})
    row = db.get_idempotency(p, "t1", "POST /x", "k1")
    assert row["request_hash"] == "h1"