"""对象存储适配器（P1-10）：本地文件系统 / S3 兼容（MinIO、阿里云 OSS S3 兼容端点等）。

- 统一接口 `ObjectStore`：`put_report(report_id, sha256, html)`、`get_report(report_id)`、`exists(report_id)`、`describe()`；
- 后端选择：`VALUATION_OBJECT_STORE=local`（默认）或 `s3`；
  - local：保持既有语义，写入 `config.object_store_dir()/reports/{id}.html` 与 `.sha256` 元数据旁路；
  - s3：`VALUATION_S3_BUCKET`（必填）、`VALUATION_S3_ENDPOINT_URL`（MinIO/OSS 等自定义端点，可选）、
    `VALUATION_S3_ACCESS_KEY_ID` / `VALUATION_S3_SECRET_ACCESS_KEY`（不配走 boto3 默认凭证链）、
    `VALUATION_S3_REGION`（默认 us-east-1）、`VALUATION_S3_PREFIX`（默认 reports/）、
    `VALUATION_S3_PATH_STYLE`（默认 true，MinIO 需要 path-style）、`VALUATION_S3_TIMEOUT_S`（默认 5）；
- 失败语义：任何上传失败都抛 OSError（含 `object_store_fail` 故障注入），由 reporting 写入 outbox 走补偿/死信；
- 读取不存在返回 None；连接/权限错误抛 OSError，便于调用方区分「不存在」与「暂不可用」。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

from . import config, faults


class ObjectStoreError(OSError):
    """对象存储错误（统一继承 OSError，兼容既有 outbox 补偿捕获逻辑）。"""


def _safe_report_id(report_id: str) -> str:
    if not report_id or "/" in report_id or "\\" in report_id or ".." in report_id:
        raise ValueError("invalid report_id")
    return report_id


class ObjectStore:
    backend: str = "unknown"

    def put_report(self, report_id: str, sha256: str, html: str) -> Any:  # pragma: no cover - 接口
        raise NotImplementedError

    def get_report(self, report_id: str) -> str | None:  # pragma: no cover - 接口
        raise NotImplementedError

    def exists(self, report_id: str) -> bool:  # pragma: no cover - 接口
        raise NotImplementedError

    def describe(self) -> dict[str, Any]:
        return {"backend": self.backend}


class LocalObjectStore(ObjectStore):
    backend = "local"

    def _path(self, report_id: str) -> Path:
        rid = _safe_report_id(report_id)
        return config.object_store_dir() / "reports" / f"{rid}.html"

    def put_report(self, report_id: str, sha256: str, html: str) -> Path:
        if faults.controller().hit("object_store_fail"):
            raise OSError("object store unavailable (fault-injected)")
        p = self._path(report_id)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".html.tmp")
            tmp.write_text(html, encoding="utf-8")
            tmp.replace(p)
            (p.parent / f"{Path(report_id).name}.sha256").write_text(sha256, encoding="utf-8")
        except OSError as exc:
            raise ObjectStoreError(f"local object store put failed: {exc}") from exc
        return p

    def get_report(self, report_id: str) -> str | None:
        p = self._path(report_id)
        try:
            return p.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ObjectStoreError(f"local object store get failed: {exc}") from exc

    def exists(self, report_id: str) -> bool:
        return self._path(report_id).exists()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class S3ObjectStore(ObjectStore):
    backend = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        region: str = "us-east-1",
        prefix: str = "reports/",
        path_style: bool = True,
        timeout_s: float = 5.0,
        client: Any = None,
    ) -> None:
        if not bucket:
            raise RuntimeError("VALUATION_S3_BUCKET 未配置：无法使用 S3 对象存储")
        self.bucket = bucket
        self.endpoint_url = endpoint_url or None
        self.access_key_id = access_key_id or None
        self.secret_access_key = secret_access_key or None
        self.region = region or "us-east-1"
        self.prefix = prefix if prefix.endswith("/") or prefix == "" else prefix + "/"
        self.path_style = bool(path_style)
        self.timeout_s = float(timeout_s)
        self._client = client
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> "S3ObjectStore":
        try:
            timeout_s = float(os.environ.get("VALUATION_S3_TIMEOUT_S", "5") or "5")
        except ValueError:
            timeout_s = 5.0
        return cls(
            bucket=(os.environ.get("VALUATION_S3_BUCKET") or "").strip(),
            endpoint_url=(os.environ.get("VALUATION_S3_ENDPOINT_URL") or "").strip() or None,
            access_key_id=(os.environ.get("VALUATION_S3_ACCESS_KEY_ID") or "").strip() or None,
            secret_access_key=(os.environ.get("VALUATION_S3_SECRET_ACCESS_KEY") or "").strip() or None,
            region=(os.environ.get("VALUATION_S3_REGION") or "us-east-1").strip() or "us-east-1",
            prefix=(os.environ.get("VALUATION_S3_PREFIX") or "reports/").strip() or "reports/",
            path_style=_env_bool("VALUATION_S3_PATH_STYLE", True),
            timeout_s=timeout_s,
        )

    def _client_or_create(self) -> Any:
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is not None:
                return self._client
            try:
                import boto3
                from botocore.config import Config
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("S3 对象存储需要 boto3（请安装 services/api[s3]）") from exc
            cfg = Config(
                signature_version="s3v4",
                s3={"addressing_style": "path" if self.path_style else "auto"},
                connect_timeout=self.timeout_s,
                read_timeout=self.timeout_s,
                retries={"max_attempts": 2, "mode": "standard"},
            )
            kwargs: dict[str, Any] = {"region_name": self.region, "config": cfg}
            if self.endpoint_url:
                kwargs["endpoint_url"] = self.endpoint_url
            if self.access_key_id and self.secret_access_key:
                kwargs["aws_access_key_id"] = self.access_key_id
                kwargs["aws_secret_access_key"] = self.secret_access_key
            self._client = boto3.client("s3", **kwargs)
            return self._client

    def key_for(self, report_id: str) -> str:
        return f"{self.prefix}{_safe_report_id(report_id)}.html"

    def put_report(self, report_id: str, sha256: str, html: str) -> str:
        if faults.controller().hit("object_store_fail"):
            raise OSError("object store unavailable (fault-injected)")
        client = self._client_or_create()
        html_key = self.key_for(report_id)
        sha_key = f"{self.prefix}{report_id}.sha256"
        try:
            client.put_object(
                Bucket=self.bucket, Key=html_key, Body=html.encode("utf-8"),
                ContentType="text/html; charset=utf-8",
            )
            client.put_object(
                Bucket=self.bucket, Key=sha_key, Body=str(sha256).encode("utf-8"),
                ContentType="text/plain; charset=utf-8",
            )
        except Exception as exc:  # noqa: BLE001 - botocore 各类错误统一为 OSError 走 outbox 补偿
            raise ObjectStoreError(f"s3 object store put failed: {type(exc).__name__}: {exc}") from exc
        return f"s3://{self.bucket}/{html_key}"

    def get_report(self, report_id: str) -> str | None:
        client = self._client_or_create()
        key = self.key_for(report_id)
        try:
            obj = client.get_object(Bucket=self.bucket, Key=key)
            body = obj["Body"].read()
            return body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body)
        except Exception as exc:  # noqa: BLE001
            code = _s3_error_code(exc)
            if code in ("NoSuchKey", "404", "NotFound", "NoSuchBucket"):
                return None
            raise ObjectStoreError(f"s3 object store get failed: {type(exc).__name__}: {exc}") from exc

    def exists(self, report_id: str) -> bool:
        client = self._client_or_create()
        try:
            client.head_object(Bucket=self.bucket, Key=self.key_for(report_id))
            return True
        except Exception as exc:  # noqa: BLE001
            code = _s3_error_code(exc)
            if code in ("NoSuchKey", "404", "NotFound", "NoSuchBucket"):
                return False
            raise ObjectStoreError(f"s3 object store head failed: {type(exc).__name__}: {exc}") from exc

    def describe(self) -> dict[str, Any]:
        return {
            "backend": self.backend, "bucket": self.bucket, "endpoint_url": self.endpoint_url,
            "prefix": self.prefix, "path_style": self.path_style, "region": self.region,
        }


def _s3_error_code(exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        err = resp.get("Error") or {}
        code = err.get("Code")
        if code is not None:
            return str(code)
        meta = resp.get("ResponseMetadata") or {}
        status = meta.get("HTTPStatusCode")
        if status is not None:
            return str(status)
    return ""


_cached_store: ObjectStore | None = None
_cached_key: tuple[Any, ...] | None = None
_store_lock = threading.Lock()


def _cache_key() -> tuple[Any, ...]:
    backend = (os.environ.get("VALUATION_OBJECT_STORE") or "local").strip().lower()
    if backend == "local":
        return ("local", str(config.object_store_dir()))
    return (
        "s3",
        os.environ.get("VALUATION_S3_BUCKET", ""),
        os.environ.get("VALUATION_S3_ENDPOINT_URL", ""),
        os.environ.get("VALUATION_S3_ACCESS_KEY_ID", ""),
        os.environ.get("VALUATION_S3_SECRET_ACCESS_KEY", "")[:6],
        os.environ.get("VALUATION_S3_REGION", ""),
        os.environ.get("VALUATION_S3_PREFIX", ""),
        os.environ.get("VALUATION_S3_PATH_STYLE", ""),
        os.environ.get("VALUATION_S3_TIMEOUT_S", ""),
    )


def build_object_store() -> ObjectStore:
    backend = (os.environ.get("VALUATION_OBJECT_STORE") or "local").strip().lower()
    if backend in ("local", "filesystem", "fs", ""):
        return LocalObjectStore()
    if backend == "s3":
        return S3ObjectStore.from_env()
    raise RuntimeError(f"VALUATION_OBJECT_STORE 不支持：{backend!r}（可选 local | s3）")


def get_object_store() -> ObjectStore:
    """按环境变量返回缓存的对象存储适配器（环境/目录变化时自动重建）。"""
    global _cached_store, _cached_key
    key = _cache_key()
    with _store_lock:
        if _cached_store is not None and _cached_key == key:
            return _cached_store
        store = build_object_store()
        _cached_store, _cached_key = store, key
        return store


def reset_object_store_cache() -> None:
    global _cached_store, _cached_key
    with _store_lock:
        _cached_store, _cached_key = None, None


def object_store_info() -> dict[str, Any]:
    try:
        return get_object_store().describe()
    except Exception as exc:  # noqa: BLE001
        return {"backend": "unavailable", "error": f"{type(exc).__name__}: {exc}"}


__all__ = [
    "ObjectStore", "ObjectStoreError", "LocalObjectStore", "S3ObjectStore",
    "build_object_store", "get_object_store", "reset_object_store_cache", "object_store_info",
]