"""仅在启用公开看板的站点允许匿名浏览，所有写接口仍由后端鉴权。"""
import pytest
from fastapi.testclient import TestClient

from app import main
from app.activity import Activity
from app.db import Comment, Event, History, Issue, Pull, Run, connect
from app.rules import Rule

AUTH = ("admin", "viewer-test")


@pytest.fixture
def public(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIC_DASHBOARD", "true")
    monkeypatch.setenv("ADMIN_PASSWORD", AUTH[1])
    db = connect("sqlite:///" + str(tmp_path / "viewer.db"))
    # 真实写入易辨认的内部信息，检查匿名请求的整份 JSON，避免仅在界面遮挡。
    with db.begin() as s:
        s.add(Pull(id=1, repo="example/app", title="标题", number=1, state="open", head="abc"))
        s.add(Run(id=1, pr_id=1, summary="private-summary", files=["private-source"], status="running"))
        s.add(Activity(id=1, files=["private-file"], rules=[dict(id=1, title="规则", content="private-rule")]))
        s.add(Rule(id=1, title="规则", content="private-rule"))
        s.add(Issue(id=1, pr_id=1, title="问题", path="private-path", snippet="private-code",
                    description="private-description", verification="private-check", suggestion="private-fix"))
        s.add(History(issue_id=1, status="open", reason="private-reason"))
        s.add(Comment(id=1, issue_id=1, body="private-comment"))
        s.add(Event(id="private-delivery", event="ping"))
    return TestClient(main.create_app(db))


def test_public_views(public):
    for path in ("dashboard", "repositories", "rules", "agent", "runs/1/rules"):
        r = public.get("/api/"+path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert "private-" not in r.text
    guest = public.get("/api/dashboard").json()
    assert guest["readonly"] and guest["prs"][0]["repo"] == "example/app"
    assert not guest["demo"] and len(guest["comments"]) == 1
    # 登录后能读取完整内容，退出后没有可复用的服务器会话。
    admin = public.get("/api/dashboard", auth=AUTH).json()
    assert not admin["readonly"] and admin["comments"][0]["body"] == "private-comment"
    assert public.get("/api/dashboard").json()["readonly"]
    assert public.get("/api/settings", auth=AUTH).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("GET","settings"), ("PUT","settings"), ("POST","settings/test/model"), ("POST","settings/sync"),
    ("POST","rules"), ("PUT","rules/1"), ("DELETE","rules/1"), ("POST","repositories/sync"),
    ("PUT","repositories/1"), ("POST","runs/1/retry"), ("POST","issues/1/status")])
def test_guest_permissions(public, method, path):
    # 不能通过直接调用 API 绕过前端隐藏的操作，也不向浏览器发起 Basic 弹窗挑战。
    r = public.request(method, "/api/"+path)
    assert r.status_code == 401 and "www-authenticate" not in r.headers


def test_admin_writes(public):
    path = "/api/issues/1/status"
    assert public.post(path, auth=AUTH, headers={"Sec-Fetch-Site":"cross-site"}, json={"status":"fixed"}).status_code == 403
    version = public.get("/api/issues/1", auth=AUTH).json()["issue"]["updated_at"]
    assert public.post(path, auth=AUTH, json={"status":"fixed", "updated_at":version}).is_success
    assert public.get("/api/dashboard").json()["issues"][0]["status"] == "fixed"


def test_compact_dashboard_defers_discussion_and_body(public):
    for auth in (None, AUTH):
        data = public.get("/api/dashboard?compact=true", auth=auth).json()
        assert not data["comments"] and not data["history"]
        assert data["issues"][0]["comment_count"] == 1
        assert "private-description" not in str(data) and "private-comment" not in str(data)
        assert "private-reason" not in str(data)


def test_issue_reader_checks_repo_and_keeps_writes_private(public, monkeypatch):
    checked = []
    monkeypatch.setattr(main, "require_public", lambda db, pr_id: checked.append(pr_id))
    detail = public.get("/api/issues/1")
    assert detail.headers["cache-control"] == "no-store"
    assert detail.json()["issue"]["description"] == "private-description"
    assert detail.json()["comments"][0]["body"] == "private-comment"
    assert detail.json()["history"][0]["reason"] == "private-reason"
    assert public.get("/api/pulls/1/issue-locations").json() == {"1": {"path":"private-path", "line":None}}
    assert checked == [1, 1]
    assert public.post("/api/issues/1/status", json={"status":"fixed"}).status_code == 401


def test_private_issue_details_require_admin(public):
    for path in ("/api/issues/1", "/api/issues/1/code", "/api/pulls/1/issue-locations"):
        denied = public.get(path)
        assert denied.status_code == 401 and "private-" not in denied.text
        assert public.get(path, auth=AUTH).is_success
