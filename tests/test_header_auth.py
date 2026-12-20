import pytest
from fastapi.testclient import TestClient

from asstats.config import get_config
from asstats.web.app import create_app

H = {"X-Requested-With": "XMLHttpRequest"}
SECRET = "proxy-shared-secret"


def proxy(user, groups=None, secret=SECRET):
    h = {"X-Forwarded-User": user, "X-AS-Stats-Proxy-Secret": secret}
    if groups is not None:
        h["X-Forwarded-Groups"] = groups
    return h


@pytest.fixture()
def header_env(monkeypatch):
    monkeypatch.setenv("ASSTATS_AUTH_HEADER", "X-Forwarded-User")
    monkeypatch.setenv("ASSTATS_AUTH_HEADER_SECRET", SECRET)
    monkeypatch.setenv("ASSTATS_AUTH_GROUPS_HEADER", "X-Forwarded-Groups")
    monkeypatch.setenv("ASSTATS_AUTH_ADMIN_GROUPS", "netadmins, noc")
    get_config.cache_clear()
    yield
    get_config.cache_clear()


@pytest.fixture()
def client(engine):
    with TestClient(create_app()) as c:
        yield c


def test_header_ignored_when_not_configured(client):
    get_config.cache_clear()
    assert client.get("/api/auth/me", headers=proxy("alice")).status_code == 401


def test_header_user_is_created_and_gets_a_session(header_env, client):
    r = client.get("/api/auth/me", headers=proxy("alice"))
    assert r.status_code == 200, r.text
    me = r.json()
    assert me["username"] == "alice" and me["role"] == "readonly" and not me["must_change_password"]
    assert "asstats_session" in r.cookies
    # the cookie alone keeps working
    assert client.get("/api/auth/me").json()["username"] == "alice"


def test_wrong_or_missing_secret_is_rejected(header_env, client):
    assert client.get("/api/auth/me", headers=proxy("alice", secret="guess")).status_code == 401
    assert client.get("/api/auth/me", headers={"X-Forwarded-User": "alice"}).status_code == 401


def test_invalid_username_is_rejected(header_env, client):
    assert client.get("/api/auth/me", headers=proxy("bad name")).status_code == 401
    assert client.get("/api/auth/me", headers=proxy("x" * 65)).status_code == 401


def test_role_follows_groups(header_env, client):
    assert client.get("/api/auth/me", headers=proxy("bob", "staff|noc")).json()["role"] == "admin"
    assert client.get("/api/settings", headers=proxy("bob", "staff|noc")).status_code == 200
    assert client.get("/api/auth/me", headers=proxy("bob", "staff")).json()["role"] == "readonly"
    assert client.get("/api/settings", headers=proxy("bob", "staff")).status_code == 403


def test_proxy_user_wins_over_an_existing_session(header_env, client):
    client.get("/api/auth/me", headers=proxy("alice"))
    r = client.get("/api/auth/me", headers=proxy("carol"))
    assert r.json()["username"] == "carol"


def test_disabled_user_is_refused(header_env, client):
    dave = client.get("/api/auth/me", headers=proxy("dave")).json()
    client.cookies.clear()
    r = client.patch(f"/api/users/{dave['id']}", json={"is_active": False}, headers={**H, **proxy("erin", "noc")})
    assert r.status_code == 200, r.text
    client.cookies.clear()
    assert client.get("/api/auth/me", headers=proxy("dave")).status_code == 401


def test_no_auto_create(header_env, client, monkeypatch):
    monkeypatch.setenv("ASSTATS_AUTH_AUTO_CREATE", "false")
    get_config.cache_clear()
    assert client.get("/api/auth/me", headers=proxy("frank")).status_code == 401
    # an existing user is still admitted
    assert client.get("/api/auth/me", headers=proxy("admin")).json()["username"] == "admin"


def test_local_login_still_works(header_env, client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}, headers=H)
    assert r.status_code == 200
    assert client.get("/api/auth/me").json()["username"] == "admin"
