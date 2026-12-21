"""P1-10 对象存储适配器测试：本地适配器、S3 适配器（botocore Stubber 单元 + 可选 MinIO/真实 S3 回归）。"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import sys
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "services" / "api") not in sys.path:
    sys.path.insert(0, str(ROOT / "services" / "api"))

from app import config, db, faults, reporting, storage  # noqa: E402
from app.main import create_app  # noqa: E402

GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = copy.deepcopy(GOLDEN["cases"][0]["input"])
ANALYST = {"Authorization": "Bearer dev-analyst-token"}
ADMIN = {"Authorization": "Bearer dev-admin-token"}


@pytest.fixture(autouse=True)
def _clean_store_env(monkeypatch, tmp_path):
    for name in (
        "VALUATION_OBJECT_STORE", "VALUATION_S3_BUCKET", "VALUATION_S3_ENDPOINT_URL",
        "VALUATION_S3_ACCESS_KEY_ID", "VALUATION_S3_SECRET_ACCESS_KEY", "VALUATION_S3_REGION",
        "VALUATION_S3_PREFIX", "VALUATION_S3_PATH_STYLE", "VALUATION_S3_TIMEOUT_S",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "object_store_dir", lambda: tmp_path / "objects")
    faults.reset()
    storage.reset_object_store_cache()
    yield
    faults.reset()
    storage.reset_object_store_cache()


def _stub_client():
    import boto3
    from botocore.stub import Stubber

    client = boto3.client(
        "s3", region_name="us-east-1", endpoint_url="http://127.0.0.1:9",
        aws_access_key_id="test-key", aws_secret_access_key="test-secret",
    )
    return client, Stubber(client)


# --------------------------------------------------------------------------- #
# 本地适配器
# --------------------------------------------------------------------------- #
def test_local_store_roundtrip_and_validation(tmp_path):
    assert storage.object_store_info()["backend"] == "local"
    store = storage.get_object_store()
    assert isinstance(store, storage.LocalObjectStore)
    p = store.put_report("rep-local", "a" * 64, "<html>local</html>")
    assert isinstance(p, Path) and p.exists()
    assert store.exists("rep-local") is True
    assert store.get_report("rep-local") == "<html>local</html>"
    assert (p.parent / "rep-local.sha256").read_text(encoding="utf-8") == "a" * 64
    assert reporting.read_report_object("rep-local") == "<html>local</html>"
    assert reporting.object_store_exists("rep-local") is True
    assert store.get_report("missing-report") is None
    assert store.exists("missing-report") is False
    for bad in ("", "../escape", "a/b", "a\\b", ".."):
        with pytest.raises(ValueError):
            store.put_report(bad, "x", "<html/>")
    assert reporting.read_report_object("../escape") is None


def test_local_store_fault_injection_raises_oserror():
    store = storage.get_object_store()
    faults.configure("object_store_fail::1")
    with pytest.raises(OSError, match="fault-injected"):
        store.put_report("rep-fault", "b" * 64, "<html>fault</html>")
    # 一次性故障耗尽后恢复正常
    store.put_report("rep-fault", "b" * 64, "<html>fault</html>")
    assert store.exists("rep-fault") is True


# --------------------------------------------------------------------------- #
# S3 适配器单元（botocore Stubber，无网络）
# --------------------------------------------------------------------------- #
def test_s3_store_unit_with_stubber():
    from botocore.response import StreamingBody

    client, stubber = _stub_client()
    store = storage.S3ObjectStore(bucket="bkt", prefix="reports/", client=client)
    assert store.backend == "s3"
    assert store.key_for("rep-1") == "reports/rep-1.html"
    with pytest.raises(ValueError):
        store.key_for("../bad")

    with stubber:
        stubber.add_response("put_object", {})
        stubber.add_response("put_object", {})
        loc = store.put_report("rep-1", "c" * 64, "<html>s3</html>")
        assert loc == "s3://bkt/reports/rep-1.html"

        body = b"<html>s3</html>"
        stubber.add_response("get_object", {"Body": StreamingBody(io.BytesIO(body), len(body)), "ContentLength": len(body)})
        assert store.get_report("rep-1") == "<html>s3</html>"

        stubber.add_response("head_object", {"ContentLength": len(body)})
        assert store.exists("rep-1") is True

        stubber.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
        assert store.get_report("missing") is None
        stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
        assert store.exists("missing") is False

        stubber.add_client_error("put_object", service_error_code="InternalError", http_status_code=500)
        with pytest.raises(OSError, match="s3 object store put failed"):
            store.put_report("rep-2", "d" * 64, "<html>fail</html>")
        stubber.assert_no_pending_responses()

    # 连接不可达（无 stubber 响应）时统一转为 OSError，供 outbox 补偿捕获
    bad_client, _ = _stub_client()
    bad_store = storage.S3ObjectStore(bucket="bkt", client=bad_client, timeout_s=0.5)
    # botocore 对不可达端口直接抛出 EndpointConnectionError（继承 BotoCoreError，不是 OSError）
    # 适配器必须把它包装成 OSError
    with pytest.raises(OSError, match="s3 object store put failed"):
        bad_store.put_report("rep-down", "e" * 64, "<html/>")


def test_s3_store_from_env_validation(monkeypatch):
    monkeypatch.delenv("VALUATION_S3_BUCKET", raising=False)
    with pytest.raises(RuntimeError, match="VALUATION_S3_BUCKET"):
        storage.S3ObjectStore.from_env()

    monkeypatch.setenv("VALUATION_OBJECT_STORE", "s3")
    with pytest.raises(RuntimeError, match="VALUATION_S3_BUCKET"):
        storage.get_object_store()
    monkeypatch.setenv("VALUATION_S3_BUCKET", "bkt")
    monkeypatch.setenv("VALUATION_S3_ENDPOINT_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("VALUATION_S3_PREFIX", "valuation")
    monkeypatch.setenv("VALUATION_S3_PATH_STYLE", "true")
    storage.reset_object_store_cache()
    info = storage.object_store_info()
    assert info["backend"] == "s3" and info["bucket"] == "bkt"
    assert info["endpoint_url"] == "http://127.0.0.1:9000" and info["prefix"] == "valuation/"
    monkeypatch.setenv("VALUATION_OBJECT_STORE", "unknown")
    storage.reset_object_store_cache()
    with pytest.raises(RuntimeError, match="不支持"):
        storage.get_object_store()
    assert storage.object_store_info()["backend"] == "unavailable"


def test_s3_store_in_outbox_dead_letter_replay_flow(tmp_path, monkeypatch):
    """S3 适配器接入 reporting：F20 上传失败 → outbox → 死信 → replay 走 S3 上传成功。"""
    client, stubber = _stub_client()
    store = storage.S3ObjectStore(bucket="bkt", prefix="reports/", client=client)
    monkeypatch.setattr(storage, "get_object_store", lambda: store)
    app = create_app(
        db_path=str(tmp_path / "s3flow.db"), checkpoint_path=str(tmp_path / "s3flow.ck"),
        fault_spec="object_store_fail::1",
    )
    with TestClient(app) as c:
        run = c.post("/api/v1/agent/runs", json={"input": SAMPLE}, headers=ANALYST)
        assert run.status_code == 201, run.text
        body = run.json()
        assert body["status"] == "succeeded"
        report_id = body["report_id"]
        # 首次上传被故障注入拦截 → outbox 待补偿（草稿仍可取）
        pending = c.get("/api/v1/outbox?status=pending", headers=ANALYST)
        assert pending.status_code == 403  # analyst 无 outbox 读取权限
        db_path = Path(app.state.db_path)
        rows = db.list_outbox(db_path, status="pending")
        assert len(rows) == 1 and rows[0]["payload"]["report_id"] == report_id

        # 连续失败达到上限 → dead_letter
        res = reporting.drain_outbox(db_path, max_attempts=1)
        assert res["dead"] == 1
        dls = db.list_dead_letters(db_path)
        assert len(dls) == 1 and dls[0]["payload"]["report_id"] == report_id

        # 恢复 S3：为重放准备两次 PutObject 响应，admin 触发重放
        stubber.activate()
        try:
            stubber.add_response("put_object", {})
            stubber.add_response("put_object", {})
            replay = c.post(f"/api/v1/dead-letters/{dls[0]['id']}/replay", headers=ADMIN)
            assert replay.status_code == 200, replay.text
            assert replay.json()["status"] == "replayed"
            stubber.assert_no_pending_responses()
        finally:
            stubber.deactivate()
        ob = [x for x in db.list_outbox(db_path) if x["payload"].get("report_id") == report_id]
        assert ob and ob[0]["status"] == "done"


# --------------------------------------------------------------------------- #
# 真实 S3 兼容回归（MinIO / CI 服务容器；未配置 VALUATION_TEST_S3_ENDPOINT 自动跳过）
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not os.environ.get("VALUATION_TEST_S3_ENDPOINT"), reason="未配置 VALUATION_TEST_S3_ENDPOINT（MinIO/S3 回归）")
def test_real_s3_minio_put_get_and_f20_compensation(tmp_path, monkeypatch):
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    endpoint = os.environ["VALUATION_TEST_S3_ENDPOINT"]
    access_key = os.environ.get("VALUATION_TEST_S3_ACCESS_KEY", "minioadmin")
    secret_key = os.environ.get("VALUATION_TEST_S3_SECRET_KEY", "minioadmin")
    bucket = os.environ.get("VALUATION_TEST_S3_BUCKET") or f"valuation-test-{uuid.uuid4().hex[:8]}"
    client = boto3.client(
        "s3", endpoint_url=endpoint, aws_access_key_id=access_key, aws_secret_access_key=secret_key,
        region_name="us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, connect_timeout=2, read_timeout=5),
    )
    last_exc: Exception | None = None
    for _ in range(20):
        try:
            client.create_bucket(Bucket=bucket)
            last_exc = None
            break
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") == "BucketAlreadyOwnedByYou":
                last_exc = None
                break
            last_exc = exc
            time.sleep(1)
        except Exception as exc:  # noqa: BLE001 - MinIO 容器尚未就绪
            last_exc = exc
            time.sleep(1)
    if last_exc is not None:
        pytest.fail(f"MinIO/S3 不可用：{type(last_exc).__name__}: {last_exc}")

    monkeypatch.setenv("VALUATION_OBJECT_STORE", "s3")
    monkeypatch.setenv("VALUATION_S3_BUCKET", bucket)
    monkeypatch.setenv("VALUATION_S3_ENDPOINT_URL", endpoint)
    monkeypatch.setenv("VALUATION_S3_ACCESS_KEY_ID", access_key)
    monkeypatch.setenv("VALUATION_S3_SECRET_ACCESS_KEY", secret_key)
    monkeypatch.setenv("VALUATION_S3_REGION", "us-east-1")
    monkeypatch.setenv("VALUATION_S3_PATH_STYLE", "true")
    storage.reset_object_store_cache()

    # 1) 真实 put / get / exists
    store = storage.get_object_store()
    assert isinstance(store, storage.S3ObjectStore)
    html = "<html><body>minio-ok</body></html>"
    sha = hashlib.sha256(html.encode("utf-8")).hexdigest()
    loc = store.put_report("rep-minio", sha, html)
    assert loc == f"s3://{bucket}/reports/rep-minio.html"
    assert store.exists("rep-minio") is True
    assert store.get_report("rep-minio") == html
    assert store.get_report("rep-minio-missing") is None

    # 2) AC-02 F20 回归：故障注入上传失败 → outbox → 死信 → admin replay 成功写入 MinIO
    app = create_app(
        db_path=str(tmp_path / "minio.db"), checkpoint_path=str(tmp_path / "minio.ck"),
        fault_spec="object_store_fail::1",
    )
    with TestClient(app) as c:
        r = c.post("/api/v1/agent/runs", json={"input": SAMPLE}, headers=ANALYST)
        assert r.status_code == 201, r.text
        report_id = r.json()["report_id"]
        db_path = Path(app.state.db_path)
        pending = db.list_outbox(db_path, status="pending")
        assert len(pending) == 1 and pending[0]["payload"]["report_id"] == report_id
        assert store.exists(report_id) is False
        # 首次上传已消耗一次性故障；再注入一次故障，验证补偿达到上限后转死信
        faults.configure("object_store_fail::1")
        assert reporting.drain_outbox(db_path, max_attempts=1)["dead"] == 1
        dl = db.list_dead_letters(db_path)[0]
        replay = c.post(f"/api/v1/dead-letters/{dl['id']}/replay", headers=ADMIN)
        assert replay.status_code == 200, replay.text
        assert store.exists(report_id) is True
        assert "<html" in store.get_report(report_id).lower()
        assert [x for x in db.list_outbox(db_path, status="dead") if x["payload"].get("report_id") == report_id] == []
        assert c.get("/healthz").json()["object_store"]["backend"] == "s3"