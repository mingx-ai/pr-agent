"""浏览器持有随机会话，服务端负责过期、续期和撤销。"""
from http.cookies import SimpleCookie

import pytest
from fastapi.testclient import TestClient

from app import main
from app.db import connect

PORTAL = {"X-Portal-Request": "1"}
REQUIRED = {**PORTAL, "X-Portal-Session": "required"}
LOGIN = {"username": "admin", "password": "test-口令"}
WEEK = 7 * 86400


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIC_DASHBOARD", "true")
    monkeypatch.setenv("ADMIN_PASSWORD", LOGIN["password"])
    return connect("sqlite:///" + str(tmp_path / "sessions.db"))


def client(db, **options):
    return TestClient(main.create_app(db, **options), base_url="https://portal.test")


def login(c):
    r = c.post("/api/session", headers=PORTAL, json=LOGIN)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    cookie, = SimpleCookie(r.headers["set-cookie"]).values()
    assert cookie["httponly"] and cookie["secure"] and cookie["samesite"].lower() == "strict"
    assert cookie.key.startswith("__Host-") and cookie["path"] == "/" and not cookie["domain"]
    assert int(cookie["max-age"]) == WEEK
    return cookie.value


def test_refresh_restart_and_logout(db):
    c = client(db)
    assert c.get("/api/dashboard").json()["readonly"]
    token = login(c)
    with db.kw["bind"].connect() as connection:
        assert token not in "\n".join(connection.connection.driver_connection.iterdump())
    other = client(db)
    other.cookies.update(c.cookies)
    page = other.get("/api/dashboard").json()
    assert page["authenticated"] and not page["readonly"]
    assert other.get("/api/settings", headers=REQUIRED).is_success
    assert other.delete("/api/session", headers=PORTAL).is_success
    assert not other.cookies
    assert c.get("/api/settings").status_code == 401
    assert c.get("/api/dashboard", headers=REQUIRED).status_code == 401
    assert c.get("/api/dashboard").json()["readonly"]


def test_expiry_and_real_activity(db, monkeypatch):
    from app import sessions
    clock = 1800000000
    monkeypatch.setattr(sessions, "time", lambda: clock)
    c = client(db)
    login(c)
    clock += WEEK - 100
    assert "set-cookie" not in c.get("/api/agent", headers=REQUIRED).headers
    page = c.get("/api/dashboard", headers=REQUIRED)
    assert page.is_success and f"Max-Age={WEEK}" in page.headers["set-cookie"]
    clock += 200
    assert c.get("/api/settings", headers=REQUIRED).is_success
    clock += WEEK
    assert c.get("/api/dashboard", headers=REQUIRED).status_code == 401


def test_password_change_and_rotation(db, monkeypatch):
    c = client(db)
    old = login(c)
    replay = client(db)
    replay.cookies.update(c.cookies)
    assert login(c) != old
    assert replay.get("/api/settings").status_code == 401
    monkeypatch.setenv("ADMIN_PASSWORD", "changed")
    assert c.get("/api/settings").status_code == 401
    assert c.get("/api/dashboard").json()["readonly"]


def test_cookie_writes_need_same_origin_and_custom_header(db):
    c = client(db)
    assert c.post("/api/session", json=LOGIN).status_code == 403
    assert c.post("/api/session", headers=PORTAL, json=dict(LOGIN, password="wrong")).status_code == 401
    assert not c.cookies
    login(c)
    for headers in ({}, {**PORTAL, "Sec-Fetch-Site": "same-site"}, {**PORTAL, "Sec-Fetch-Site": "cross-site"}):
        assert c.delete("/api/session", headers=headers).status_code == 403
        assert c.post("/api/issues/1/status", headers=headers, json={"status":"fixed"}).status_code == 403
    assert c.post("/api/issues/1/status", headers=REQUIRED, json={"status":"fixed", "updated_at":"old"}).status_code == 404
    assert c.get("/api/settings").is_success


def test_polling_alone_does_not_keep_session_alive(db, monkeypatch):
    from app import sessions
    clock = 1800000000
    monkeypatch.setattr(sessions, "time", lambda: clock)
    c = client(db)
    login(c)
    clock += WEEK - 1
    assert c.get("/api/agent", headers=REQUIRED).is_success
    clock += 1
    assert c.get("/api/agent", headers=REQUIRED).status_code == 401


def test_background_and_subdomain_requests_never_renew(db):
    c = client(db)
    login(c)
    for headers in ({}, {**REQUIRED, "X-Portal-Background": "1"}, {**PORTAL, "Sec-Fetch-Site": "same-site"}):
        assert "set-cookie" not in c.get("/api/dashboard", headers=headers).headers


def test_malformed_password_is_rejected(db):
    r = client(db).post("/api/session", headers={**PORTAL, "Content-Type": "application/json"},
                        content=r'{"username":"admin","password":"\ud800"}')
    assert r.status_code == 401 and "set-cookie" not in r.headers


def test_demo_loopback_and_private_basic_compatibility(db, monkeypatch):
    c = TestClient(main.create_app(db, demo=True), base_url="http://127.0.0.1")
    assert c.post("/api/session", headers=PORTAL, json=dict(LOGIN, password="demo-only")).is_success
    assert c.get("/api/dashboard").json()["authenticated"]
    assert c.get("/api/settings", headers=REQUIRED).is_success
    monkeypatch.delenv("PUBLIC_DASHBOARD")
    monkeypatch.setenv("ADMIN_PASSWORD", "local-test")
    private = client(db)
    assert private.get("/api/dashboard").status_code == 401
    basic = private.get("/api/dashboard", auth=("admin", "local-test"))
    assert basic.is_success and not basic.json()["authenticated"]
    assert private.post("/api/session", headers=PORTAL, json=dict(LOGIN, password="local-test")).is_success
    assert private.get("/api/dashboard").json()["authenticated"]


def test_password_rollback_cannot_restore_unused_cookie(db, monkeypatch):
    c = client(db)
    login(c)
    monkeypatch.setenv("ADMIN_PASSWORD", "new-password")
    client(db)  # 使用新配置重启，旧浏览器在此期间没有发出请求。
    monkeypatch.setenv("ADMIN_PASSWORD", LOGIN["password"])
    restored = client(db)
    restored.cookies.update(c.cookies)
    assert restored.get("/api/settings").status_code == 401
