"""真实行评绑定原始坐标，无法核实上下文时只展示本地证据。"""
import httpx
import pytest
from fastapi.testclient import TestClient

from app import demo, main
from app.db import Issue, Pull, connect
from app.github import GitHub
from app.repositories import Repository

AUTH = ("admin", "test")
PATH = "/api/issues/1/code"
SNIPPET = "return a / b"
COMMENT = dict(id=71, path="old.py", side="RIGHT", original_line=23, line=42,
               diff_hunk="@@ -5,6 +20,8 @@ def f():\n unchanged\n-    return 0\n+    a = x\n     b = y\n+    return a / b")


@pytest.fixture
def portal(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIC_DASHBOARD", "true")
    monkeypatch.setenv("ADMIN_PASSWORD", AUTH[1])
    monkeypatch.setenv("GITHUB_BOT_LOGIN", "review[bot]")
    db = connect("sqlite:///" + str(tmp_path / "code.db"))
    with db.begin() as s:
        s.add(Pull(id=1, repo="org/demo", number=2, installation=11))
        s.add(Issue(id=1, pr_id=1, path="new.py", line=42, snippet=SNIPPET, comment_id=71))
    return TestClient(main.create_app(db)), db


def test_original_review_context_is_private_and_loaded_on_demand(portal, monkeypatch):
    client, db = portal
    calls = []

    def request(self, method, path):
        assert db.kw["bind"].pool.checkedout() == 0
        calls.append((method, self.base + path))
        return httpx.Response(200, json=COMMENT)

    monkeypatch.setattr(GitHub, "_request", request)
    assert client.get(PATH).status_code == 401
    assert client.get("/api/issues/404/code", auth=AUTH).status_code == 404
    assert "snippet" not in client.get("/api/dashboard", auth=AUTH).json()["issues"][0]
    assert not calls
    r = client.get(PATH, auth=AUTH)
    assert r.headers["cache-control"] == "no-store"
    assert calls == [("GET", "/repos/org/demo/pulls/comments/71")]
    assert r.json() == dict(path="old.py", line=23, snippet=SNIPPET, rows=[
        dict(old=5, new=20, kind="context", text="unchanged"),
        dict(old=6, new=None, kind="delete", text="    return 0"),
        dict(old=None, new=21, kind="add", text="    a = x"),
        dict(old=7, new=22, kind="context", text="    b = y"),
        dict(old=None, new=23, kind="add", text="    return a / b"),
    ])


@pytest.mark.parametrize("reply", [dict(COMMENT, original_line=21), dict(COMMENT, side="LEFT"),
                                    dict(COMMENT, diff_hunk="bad hunk"), dict(COMMENT, path=".env"),
                                    None, httpx.ReadTimeout("private details")])
def test_unavailable_or_unverified_diff_only_returns_local_snippet(portal, monkeypatch, reply):
    def request(*args):
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json=reply) if reply else httpx.Response(200, content=b"null")
    monkeypatch.setattr(GitHub, "_request", request)
    client, _ = portal
    assert client.get(PATH, auth=AUTH).json() == dict(path="new.py", line=42, snippet=SNIPPET, rows=[])


def test_revoked_or_unpublished_review_never_contacts_github(portal, monkeypatch):
    client, db = portal
    monkeypatch.setattr(GitHub, "_request", lambda *a: pytest.fail("unexpected request"))
    with db.begin() as s:
        s.query(Repository).one().authorized = False
    assert client.get(PATH, auth=AUTH).json()["snippet"] == SNIPPET
    with db.begin() as s:
        s.query(Repository).one().authorized = True
        s.get(Issue, 1).comment_id = None
        s.get(Issue, 1).snippet = None
    assert client.get(PATH, auth=AUTH).json() == dict(path="new.py", line=42, snippet="", rows=[])


def test_demo_has_local_review_context(tmp_path, monkeypatch):
    db = connect("sqlite:///" + str(tmp_path / "demo.db"))
    demo.seed(db)
    client = TestClient(main.create_app(db, demo=True))
    monkeypatch.setattr(GitHub, "_request", lambda *a: pytest.fail("unexpected request"))
    dashboard = client.get("/api/dashboard").json()
    roots = {c["id"] for c in dashboard["comments"] if c["author"].endswith("[bot]")}
    for issue in dashboard["issues"][:6]:
        assert issue["comment_id"] in roots
        code = client.get(f"/api/issues/{issue['id']}/code").json()
        assert len(code["rows"]) >= 3 and code["snippet"]
        assert any(row["new"] == issue["line"] and row["text"].strip() == code["snippet"] for row in code["rows"])


def test_context_window_is_bounded_and_preserves_source_indentation(portal, monkeypatch):
    client, _ = portal
    patch = "@@ -0,0 +1,12 @@\n" + "\n".join(["+first"] * 8 + ["+    " + SNIPPET, "+next", "+more", "+last"])
    comment = dict(COMMENT, original_line=9, diff_hunk=patch)
    monkeypatch.setattr(GitHub, "_request", lambda *a: httpx.Response(200, json=comment))
    rows = client.get(PATH, auth=AUTH).json()["rows"]
    assert [row["new"] for row in rows] == [5, 6, 7, 8, 9, 10, 11]
    assert rows[4]["text"] == "    " + SNIPPET


@pytest.mark.parametrize("matches", [True, False])
def test_unpublished_issue_uses_only_verified_pr_source(portal, monkeypatch, matches):
    import base64

    client, db = portal
    head = "a" * 40
    with db.begin() as s:
        s.get(Pull, 1).head = head
        issue = s.get(Issue, 1)
        issue.comment_id, issue.path, issue.line = None, "lib/a #1.py", 3

    def request(self, method, path, params):
        assert method == "GET" and path == "/contents/lib/a%20%231.py"
        assert params == {"ref": head}
        code = "def divide(a, b):\n    log()\n    " + (SNIPPET if matches else "return 0")
        return httpx.Response(200, json=dict(type="file", path="lib/a #1.py", encoding="base64",
                                             content=base64.b64encode(code.encode()).decode()))

    monkeypatch.setattr(GitHub, "_request", request)
    code = client.get(PATH, auth=AUTH).json()
    assert code["snippet"] == SNIPPET
    if matches:
        assert code["head"] == head
        assert [r["new"] for r in code["rows"]] == [1, 2, 3]
        assert all(r["kind"] == "context" for r in code["rows"])
    else:
        assert code["rows"] == []
