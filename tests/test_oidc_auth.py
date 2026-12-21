"""P1-10 OIDC / JWT 认证测试（RS256 离线 JWKS、远程 JWKS、HS256、hybrid、声明映射与拒绝路径）。"""
from __future__ import annotations

import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "services" / "api") not in sys.path:
    sys.path.insert(0, str(ROOT / "services" / "api"))

from app import config, security, storage  # noqa: E402
from app.main import create_app  # noqa: E402

GOLDEN = json.loads((ROOT / "tests" / "golden" / "cases.json").read_text(encoding="utf-8"))
SAMPLE = GOLDEN["cases"][0]["input"]

ISSUER = "https://issuer.example.test"
AUDIENCE = "valuation-api"


def _b64u(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _make_key():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")
    pub = priv.public_key().public_numbers()
    jwk = {"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256", "n": _b64u(pub.n), "e": _b64u(pub.e)}
    return priv_pem, jwk


KEY, JWK = _make_key()
OTHER_KEY, _ = _make_key()


def _claims(**over) -> dict:
    now = int(time.time())
    base = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": "oidc-user-1", "role": "viewer",
        "tenant_id": "t_demo", "name": "OIDC 复核人", "iat": now, "exp": now + 300,
    }
    base.update(over)
    return base


def _token(claims: dict | None = None, *, key: str | None = None, alg: str = "RS256", kid: str | None = "k1") -> str:
    import jwt

    headers = {"kid": kid} if kid else None
    return jwt.encode(claims if claims is not None else _claims(), key or KEY, algorithm=alg, headers=headers)


def _set_oidc_env(monkeypatch, tmp_path: Path, *, mode: str = "oidc") -> Path:
    jwks_path = tmp_path / "jwks.json"
    jwks_path.write_text(json.dumps({"keys": [JWK]}), encoding="utf-8")
    monkeypatch.setenv("VALUATION_AUTH_MODE", mode)
    monkeypatch.setenv("VALUATION_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VALUATION_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VALUATION_OIDC_JWKS_FILE", str(jwks_path))
    monkeypatch.setenv("VALUATION_OIDC_ALGORITHMS", "RS256")
    monkeypatch.delenv("VALUATION_OIDC_JWKS_URL", raising=False)
    monkeypatch.delenv("VALUATION_OIDC_HS_SECRET", raising=False)
    return jwks_path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for name in (
        "VALUATION_AUTH_MODE", "VALUATION_OIDC_ISSUER", "VALUATION_OIDC_AUDIENCE",
        "VALUATION_OIDC_JWKS_URL", "VALUATION_OIDC_JWKS_FILE", "VALUATION_OIDC_ALGORITHMS",
        "VALUATION_OIDC_HS_SECRET", "VALUATION_OIDC_ROLE_CLAIM", "VALUATION_OIDC_TENANT_CLAIM",
        "VALUATION_OIDC_NAME_CLAIM",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "object_store_dir", lambda: tmp_path / "objects")
    storage.reset_object_store_cache()
    yield
    storage.reset_object_store_cache()


def _client(tmp_path: Path, **kwargs) -> TestClient:
    app = create_app(
        db_path=str(tmp_path / "auth.db"), checkpoint_path=str(tmp_path / "auth.ck"), **kwargs,
    )
    return TestClient(app)


def test_oidc_valid_token_maps_to_principal_and_permissions(monkeypatch, tmp_path):
    _set_oidc_env(monkeypatch, tmp_path, mode="oidc")
    with _client(tmp_path) as c:
        hdr = {"Authorization": f"Bearer {_token()}"}
        meta = c.get("/api/v1/meta", headers=hdr)
        assert meta.status_code == 200, meta.text
        assert meta.json()["role"] == "viewer"
        # viewer 按策略矩阵默认拒绝：无 audit:read、无 calc:run（但身份认证通过 → 403 而非 401）
        assert c.get("/api/v1/audit-logs", headers=hdr).status_code == 403
        assert c.post("/api/v1/evaluations/calc", json=SAMPLE, headers=hdr).status_code == 403
        # OIDC 声明的 reviewer 角色可访问审计日志（证明按声明角色走 RBAC 而非写死）
        rev = {"Authorization": f"Bearer {_token(_claims(role='reviewer'))}"}
        assert c.get("/api/v1/meta", headers=rev).json()["role"] == "reviewer"
        assert c.get("/api/v1/audit-logs", headers=rev).status_code == 200
        # 静态开发 Token 在 oidc 模式下必须被拒绝
        assert c.get("/api/v1/meta", headers={"Authorization": "Bearer dev-analyst-token"}).status_code == 401
        # 健康检查暴露 auth_mode
        assert c.get("/healthz").json()["auth_mode"] == "oidc"

        # 自定义声明名（role→roles 列表 / tenant_id→org_id）
        cfg = security.OIDCConfig.from_env()
        p = security.verify_oidc_token(_token(_claims(roles=["auditor"], org_id="t_acme")), cfg)
        assert p.role == "viewer"  # 默认 role 声明仍存在
        monkeypatch.setenv("VALUATION_OIDC_ROLE_CLAIM", "roles")
        monkeypatch.setenv("VALUATION_OIDC_TENANT_CLAIM", "org_id")
        cfg2 = security.OIDCConfig.from_env()
        p2 = security.verify_oidc_token(_token(_claims(roles=["auditor"], org_id="t_acme")), cfg2)
        assert p2.user_id == "oidc-user-1" and p2.role == "auditor" and p2.tenant_id == "t_acme"
        assert p2.display_name == "OIDC 复核人"


@pytest.mark.parametrize(
    "label,claims,key,kwargs",
    [
        ("expired", _claims(exp=int(time.time()) - 120), None, {}),
        ("wrong_audience", _claims(aud="other-api"), None, {}),
        ("wrong_issuer", _claims(iss="https://evil.example"), None, {}),
        ("wrong_signature", _claims(), OTHER_KEY, {}),
        ("missing_exp", {k: v for k, v in _claims().items() if k != "exp"}, None, {}),
        ("missing_sub", _claims(sub=""), None, {}),
        ("role_not_allowed", _claims(role="superadmin"), None, {}),
        ("role_missing", _claims(role=""), None, {}),
        ("tenant_missing", _claims(tenant_id=""), None, {}),
        ("bad_kid", _claims(), None, {"kid": "unknown-kid"}),
        ("alg_not_allowed", _claims(), "hs-secret-hs-secret-hs-secret-hs-sec", {"alg": "HS256", "kid": None}),
    ],
)
def test_oidc_rejects_invalid_tokens(monkeypatch, tmp_path, label, claims, key, kwargs):
    _set_oidc_env(monkeypatch, tmp_path, mode="oidc")
    token = _token(claims, key=key, **kwargs)
    with _client(tmp_path) as c:
        r = c.get("/api/v1/meta", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, f"{label} → {r.status_code} {r.text}"
        assert r.json()["error"]["code"] == "AUTH_REQUIRED"
        assert r.headers.get("WWW-Authenticate") == "Bearer"


def test_oidc_missing_and_malformed_bearer(monkeypatch, tmp_path):
    _set_oidc_env(monkeypatch, tmp_path, mode="oidc")
    with _client(tmp_path) as c:
        assert c.get("/api/v1/meta").status_code == 401
        r = c.get("/api/v1/meta", headers={"Authorization": "Bearer not.a.jwt"})
        assert r.status_code == 401 and "无效的访问令牌" in r.json()["error"]["message"]


def test_token_mode_rejects_oidc_jwt(monkeypatch, tmp_path):
    monkeypatch.setenv("VALUATION_AUTH_MODE", "token")
    with _client(tmp_path) as c:
        assert c.get("/api/v1/meta", headers={"Authorization": "Bearer dev-analyst-token"}).status_code == 200
        assert c.get("/api/v1/meta", headers={"Authorization": f"Bearer {_token()}"}).status_code == 401
        assert c.get("/healthz").json()["auth_mode"] == "token"


def test_hybrid_mode_accepts_static_and_oidc_tokens(monkeypatch, tmp_path):
    _set_oidc_env(monkeypatch, tmp_path, mode="hybrid")
    with _client(tmp_path) as c:
        static = c.get("/api/v1/meta", headers={"Authorization": "Bearer dev-analyst-token"})
        assert static.status_code == 200 and static.json()["role"] == "analyst"
        oidc = c.get("/api/v1/meta", headers={"Authorization": f"Bearer {_token(_claims(role='reviewer'))}"})
        assert oidc.status_code == 200 and oidc.json()["role"] == "reviewer"
        # hybrid 模式下未知 token 统一返回 401 且不泄露具体校验细节
        bad = c.get("/api/v1/meta", headers={"Authorization": f"Bearer {_token(_claims(exp=int(time.time()) - 500))}"})
        assert bad.status_code == 401
        assert bad.json()["error"]["message"] == "无效的访问令牌"


def test_oidc_hs256_explicit_secret(monkeypatch, tmp_path):
    monkeypatch.setenv("VALUATION_AUTH_MODE", "oidc")
    monkeypatch.setenv("VALUATION_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("VALUATION_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VALUATION_OIDC_ALGORITHMS", "HS256")
    monkeypatch.setenv("VALUATION_OIDC_HS_SECRET", "unit-test-hs-secret-unit-test-hs-secre")
    with _client(tmp_path) as c:
        ok = c.get("/api/v1/meta", headers={"Authorization": f"Bearer {_token(_claims(role='reviewer'), alg='HS256', key='unit-test-hs-secret-unit-test-hs-secre', kid=None)}"})
        assert ok.status_code == 200 and ok.json()["role"] == "reviewer"
        bad = c.get("/api/v1/meta", headers={"Authorization": f"Bearer {_token(alg='HS256', key='wrong-secret-wrong-secret-wrong-secre', kid=None)}"})
        assert bad.status_code == 401


def test_oidc_remote_jwks_url(monkeypatch, tmp_path):
    jwks_bytes = json.dumps({"keys": [JWK]}).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/jwks":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(jwks_bytes)))
                self.end_headers()
                self.wfile.write(jwks_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):  # noqa: D401
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("VALUATION_AUTH_MODE", "oidc")
        monkeypatch.setenv("VALUATION_OIDC_ISSUER", ISSUER)
        monkeypatch.setenv("VALUATION_OIDC_AUDIENCE", AUDIENCE)
        monkeypatch.setenv("VALUATION_OIDC_JWKS_URL", f"http://127.0.0.1:{server.server_port}/jwks")
        monkeypatch.setenv("VALUATION_OIDC_ALGORITHMS", "RS256")
        security._jwks_clients.clear()
        with _client(tmp_path) as c:
            r = c.get("/api/v1/meta", headers={"Authorization": f"Bearer {_token(_claims(role='reviewer'))}"})
            assert r.status_code == 200, r.text
            assert r.json()["role"] == "reviewer"
    finally:
        server.shutdown()
        server.server_close()
        security._jwks_clients.clear()


def test_oidc_config_validation_errors(monkeypatch, tmp_path):
    # 非法模式
    with pytest.raises(RuntimeError, match="VALUATION_AUTH_MODE"):
        security.OIDCConfig.from_env({"VALUATION_AUTH_MODE": "magic"})
    # 禁止 none 算法
    with pytest.raises(RuntimeError, match="none"):
        security.OIDCConfig.from_env({"VALUATION_AUTH_MODE": "oidc", "VALUATION_OIDC_ALGORITHMS": "none"})
    # 缺 issuer/audience
    with pytest.raises(RuntimeError, match="VALUATION_OIDC_ISSUER"):
        security.OIDCConfig.from_env({"VALUATION_AUTH_MODE": "oidc"})
    # 缺公钥来源
    with pytest.raises(RuntimeError, match="JWKS"):
        security.OIDCConfig.from_env({
            "VALUATION_AUTH_MODE": "oidc", "VALUATION_OIDC_ISSUER": ISSUER, "VALUATION_OIDC_AUDIENCE": AUDIENCE,
        })
    with pytest.raises(RuntimeError, match="HS256"):
        security.OIDCConfig.from_env({
            "VALUATION_AUTH_MODE": "oidc", "VALUATION_OIDC_ISSUER": ISSUER,
            "VALUATION_OIDC_AUDIENCE": AUDIENCE, "VALUATION_OIDC_ALGORITHMS": "HS256",
        })
    # 启动时配置非法 → create_app 直接失败，避免带病上线
    monkeypatch.setenv("VALUATION_AUTH_MODE", "oidc")
    with pytest.raises(RuntimeError, match="VALUATION_OIDC_ISSUER"):
        create_app(db_path=str(tmp_path / "bad.db"))