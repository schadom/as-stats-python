import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from asstats.config import get_config
from asstats.web import oidc
from asstats.web.app import create_app

H = {"X-Requested-With": "XMLHttpRequest"}
ISSUER = "https://idp.example/application/o/asstats"


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.c2ln"


class FakeIdP:
    def __init__(self):
        self.nonce = None
        self.claims = {"sub": "u-1", "preferred_username": "alice", "groups": ["netops"]}
        self.token_status = 200
        self.token_requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER,
                "authorization_endpoint": "https://idp.example/authorize",
                "token_endpoint": "https://idp.example/token",
                "userinfo_endpoint": "https://idp.example/userinfo",
            })
        if url == "https://idp.example/token":
            self.token_requests.append(request)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            id_claims = {"iss": ISSUER, "aud": "asstats", "exp": time.time() + 300, "nonce": self.nonce, "sub": self.claims["sub"]}
            return httpx.Response(200, json={"id_token": _jwt(id_claims), "access_token": "at"})
        if url == "https://idp.example/userinfo":
            assert request.headers["authorization"] == "Bearer at"
            return httpx.Response(200, json=self.claims)
        return httpx.Response(404)


@pytest.fixture()
def idp(monkeypatch):
    fake = FakeIdP()
    monkeypatch.setattr(oidc, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handler)))
    oidc._discovery.clear()
    return fake


def _client(engine, monkeypatch, **env):
    base = {"OIDC_ISSUER": ISSUER + "/", "OIDC_CLIENT_ID": "asstats", "OIDC_CLIENT_SECRET": "s3cret"}
    for key, value in {**base, **env}.items():
        monkeypatch.setenv(f"ASSTATS_{key}", value)
    get_config.cache_clear()
    return TestClient(create_app())


@pytest.fixture()
def client(engine, monkeypatch, idp):
    with _client(engine, monkeypatch) as c:
        yield c
    monkeypatch.undo()
    get_config.cache_clear()


def sso_login(c, idp, state=None):
    r = c.get("/api/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == ["http://testserver/api/auth/oidc/callback"]
    idp.nonce = q["nonce"][0]
    return c.get("/api/auth/oidc/callback", params={"code": "abc", "state": state or q["state"][0]}, follow_redirects=False)


def test_config_is_public(client):
    assert client.get("/api/auth/config").json() == {"oidc": True, "oidc_label": "Single sign-on"}


def test_first_login_creates_readonly_account(client, idp):
    r = sso_login(client, idp)
    assert r.status_code == 303 and r.headers["location"] == "/"
    me = client.get("/api/auth/me").json()
    assert me["username"] == "alice" and me["role"] == "readonly" and me["sso"] is True
    # client secret sent with HTTP basic auth, PKCE verifier sent along
    token_req = idp.token_requests[0]
    assert token_req.headers["authorization"] == "Basic " + base64.b64encode(b"asstats:s3cret").decode()
    assert "code_verifier=" in token_req.content.decode()
    # SSO accounts have no password
    r = client.post("/api/auth/password", json={"current_password": "x", "new_password": "y" * 8}, headers=H)
    assert r.status_code == 400
    assert client.post("/api/auth/login", json={"username": "alice", "password": ""}, headers=H).status_code == 422


def test_role_set_by_admin_is_kept(client, idp):
    sso_login(client, idp)
    uid = client.get("/api/auth/me").json()["id"]
    client.post("/api/auth/logout", headers=H)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}, headers=H)
    assert client.patch(f"/api/users/{uid}", json={"role": "admin"}, headers=H).status_code == 200
    assert client.patch(f"/api/users/{uid}", json={"password": "something-long"}, headers=H).status_code == 400
    client.post("/api/auth/logout", headers=H)
    sso_login(client, idp)
    me = client.get("/api/auth/me").json()
    assert me["id"] == uid and me["role"] == "admin"


def test_existing_local_account_is_not_taken_over(client, idp):
    idp.claims["preferred_username"] = "admin"
    r = sso_login(client, idp)
    assert "sso_error=" in r.headers["location"]
    assert client.get("/api/auth/me").status_code == 401


def test_disabled_account_and_bad_state(client, idp):
    assert "sso_error=" in sso_login(client, idp, state="forged").headers["location"]
    sso_login(client, idp)
    uid = client.get("/api/auth/me").json()["id"]
    client.post("/api/auth/logout", headers=H)
    client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}, headers=H)
    client.patch(f"/api/users/{uid}", json={"is_active": False}, headers=H)
    client.post("/api/auth/logout", headers=H)
    assert "disabled" in sso_login(client, idp).headers["location"]


def test_token_refused(client, idp):
    idp.token_status = 400
    assert "sso_error=" in sso_login(client, idp).headers["location"]


def test_allowed_groups(engine, monkeypatch, idp):
    with _client(engine, monkeypatch, OIDC_ALLOWED_GROUPS="asstats-users, noc") as c:
        assert "sso_error=" in sso_login(c, idp).headers["location"]
        idp.claims["groups"] = ["noc"]
        assert sso_login(c, idp).headers["location"] == "/"
    monkeypatch.undo()
    get_config.cache_clear()


def test_wrong_nonce_is_refused(client, idp, monkeypatch):
    r = client.get("/api/auth/oidc/login", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    idp.nonce = "something-else"
    r = client.get("/api/auth/oidc/callback", params={"code": "abc", "state": state}, follow_redirects=False)
    assert "sso_error=" in r.headers["location"]


def test_disabled_without_issuer(engine):
    get_config.cache_clear()
    with TestClient(create_app()) as c:
        assert c.get("/api/auth/config").json()["oidc"] is False
        assert c.get("/api/auth/oidc/login", follow_redirects=False).status_code == 404


def test_provider_error_text_is_not_echoed(client):
    r = client.get("/api/auth/oidc/callback", params={"error": "access_denied", "error_description": "Call 555-0100"}, follow_redirects=False)
    assert "access_denied" in r.headers["location"] and "555" not in r.headers["location"]


def test_existing_database_gets_the_column(tmp_path):
    from sqlalchemy import inspect, text

    from asstats import db

    eng = db._make_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, role VARCHAR(16) NOT NULL, is_active BOOLEAN NOT NULL, "
            "must_change_password BOOLEAN NOT NULL, created_at INTEGER NOT NULL, last_login INTEGER)"
        ))
    db.migrate(eng)
    assert "oidc_subject" in {c["name"] for c in inspect(eng).get_columns("users")}
    eng.dispose()


def test_plain_http_issuer_is_refused(engine, monkeypatch, idp):
    with _client(engine, monkeypatch, OIDC_ISSUER="http://idp.example/o/asstats") as c:
        r = c.get("/api/auth/oidc/login", follow_redirects=False)
        assert "sso_error=" in r.headers["location"] and "HTTPS" in r.headers["location"]
    monkeypatch.undo()
    get_config.cache_clear()

