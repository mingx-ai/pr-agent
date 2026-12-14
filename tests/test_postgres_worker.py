"""可选集成测试。每例使用独立 PostgreSQL schema，Celery 只连接内存队列。"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from celery.contrib.testing.app import TestApp, setup_default_app
from celery.contrib.testing.worker import start_worker
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from app import main, pipeline, reviewer, worker
from app.db import connect
from test_flow import AUTH, SECRET, FakeGitHub, data, model, post

pytestmark = pytest.mark.skipif(not os.getenv("PR_AGENT_TEST_DB"), reason="未配置 PostgreSQL 测试库")


@pytest.fixture
def api(monkeypatch):
    url = make_url(os.environ["PR_AGENT_TEST_DB"])
    assert url.get_backend_name() == "postgresql"
    schema = "pr_test_" + uuid4().hex
    admin = create_engine(url)
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("ADMIN_PASSWORD", AUTH[1])
    with admin.begin() as conn:
        conn.execute(CreateSchema(schema))
    try:
        # 所有线程的连接都只查找本次 schema，不读取 public 中的同名表。
        db = connect(url.update_query_dict({"options": "-csearch_path=" + schema}))
        try:
            with TestClient(main.create_app(db)) as client:
                client.db = db
                yield client
        finally:
            db.kw["bind"].dispose()
    finally:
        with admin.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
        admin.dispose()


def concurrent_requests(api, send):
    # 同一个 TestClient 共用事件循环。并发请求各自创建客户端，共享同一数据库。
    ready = Barrier(2, timeout=10)

    def request():
        with TestClient(api.app) as client:
            ready.wait()
            return send(client)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = [pool.submit(request) for _ in range(2)]
        return sorted(r.result() for r in responses)


def test_concurrent_webhook_and_dashboard(api):
    assert concurrent_requests(api, lambda client: post(client).json()["status"]) == ["duplicate", "queued"]
    assert post(api, "2").json()["status"] == "duplicate"
    view = data(api)
    assert len(view["events"]) == 2 and len(view["prs"]) == len(view["runs"]) == 1
    git = FakeGitHub()
    git.published = []
    pipeline.process(api.db, view["runs"][0]["id"], git, model)
    url = "/api/dashboard/view"
    home = api.get(url, auth=AUTH).json()
    assert home["prs"][0]["stage"] == "completed"
    assert home["overview"]["daily"] == dict(prs=1, runs=1, added=1, risks=1)
    issues = api.get(url, params={"tab": "issues", "q": "#12", "status": "active"}, auth=AUTH).json()
    assert issues["total"] == 1 and issues["issues"][0]["path"] == "search.py"


def test_partial_coverage_survives_new_worker_session(api, monkeypatch):
    git = FakeGitHub()
    files = [dict(filename=path, patch="@@ -0,0 +1 @@\n+pass") for path in ("a.py", "b.py")]
    git.files = lambda: files
    git.compare = lambda *_: []
    calls = []

    def completion(messages, *args):
        calls.append([f["path"] for f in json.loads(messages[1]["content"])])
        issues = [{"path": "b.py"}] if git.head == "a" else []
        reply = json.dumps(dict(issues=issues, checks=[], summary="ok"))
        return dict(choices=[dict(message=dict(content=reply))])

    monkeypatch.setattr(reviewer, "_completion", completion)
    for ident, head in enumerate("ab", 1):
        git.head = head
        post(api, head, "synchronize", head)
        pipeline.process(api.db, ident, git)
    runs = api.get("/api/pulls/1", auth=AUTH).json()["runs"]
    assert calls == [["a.py", "b.py"], ["b.py"]]
    assert runs[1]["incomplete_files"] == ["b.py"]
    assert runs[0]["mode"] == "incremental" and runs[0]["status"] == "completed"


def test_concurrent_manual_decisions_preserve_one_history_entry(api):
    post(api)
    pipeline.process(api.db, 1, FakeGitHub(), model)
    issue, = data(api)["issues"]
    body = dict(status="fixed", updated_at=issue["updated_at"])
    url = f"/api/issues/{issue['id']}/status"
    assert concurrent_requests(api, lambda c: c.post(url, auth=AUTH, json=body).status_code) == [200, 409]
    assert [h["status"] for h in data(api)["history"]] == ["fixed", "open"]


def test_celery_duplicate_claim_and_concurrent_publication_retry(api, monkeypatch):
    assert post(api).json()["status"] == "queued"
    run_id = data(api)["runs"][0]["id"]
    git = FakeGitHub()
    git.published = []
    git.files = lambda: [dict(filename="search.py", patch="@@ -7,0 +8 @@\n+query(input)")]
    # 行评成功而摘要失败。只允许补发摘要，不能重复分析、记账或发评。
    git.summary = Mock(side_effect=[TimeoutError, None])
    started, release = Event(), Event()

    def completion(*args):
        started.set()
        assert release.wait(15)
        reply = json.dumps(model([], [], None))
        return dict(choices=[dict(message=dict(content=reply))], usage={"total_tokens": 12})

    monkeypatch.setattr(worker, "database", lambda: api.db)
    monkeypatch.setattr(pipeline, "GitHub", lambda *args, **kwargs: git)
    monkeypatch.setattr(reviewer, "_completion", completion)
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    monkeypatch.setenv("CELERY_RESULT_BACKEND", "cache+memory://")
    monkeypatch.delenv("TEST_BROKER", raising=False)
    app = TestApp()
    with setup_default_app(app), start_worker(app, pool="threads", concurrency=2, perform_ping_check=False):
        execute = app.tasks[worker.execute.name]
        first = execute.delay(run_id)
        try:
            assert started.wait(10)
            # 第一条任务仍在等待模型时，重复消息必须已经正常退出。
            execute.delay(run_id).get(timeout=10)
            assert data(api)["runs"][0]["status"] == "running"
        finally:
            release.set()
        first.get(timeout=10)
        assert data(api)["runs"][0]["status"] == "failed"
        url = f"/api/runs/{run_id}/retry"
        assert concurrent_requests(api, lambda c: c.post(url, auth=AUTH).status_code) == [200, 409]
        execute.delay(run_id).get(timeout=10)
    view = data(api)
    run, = view["runs"]
    assert run["status"] == "completed" and run["tokens"] == 12
    assert len(git.published) == len(view["issues"]) == len(view["comments"]) == 1


def test_simultaneous_dispatch_does_not_duplicate_messages(api):
    from app.db import DispatchLease
    post(api)
    sent = []
    ready = Barrier(2, timeout=10)
    def dispatch():
        ready.wait()
        worker.dispatch(api.db, sent.append)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(dispatch) for _ in range(2)]
        for future in futures:
            future.result()
    assert sent == [1]
    pipeline.process(api.db, 1, FakeGitHub(), model)
    with api.db() as s:
        assert s.get(DispatchLease, 1) is None


def test_paginated_current_runs_postgres(api):
    from app.db import Pull, Run
    with api.db.begin() as s:
        s.add_all(Pull(id=i, repo="team/demo", number=i, head="a") for i in range(1, 15))
        s.flush()
        s.add_all(Run(pr_id=i, head="a", status="failed" if i==1 else "completed") for i in range(1, 15))
    url = "/api/dashboard/view?tab=prs"
    page = api.get(url+"&page=2", auth=AUTH).json()
    assert len(page["prs"]) == 2 and page["total"] == 14
    assert api.get(url+"&stage=failed", auth=AUTH).json()["prs"][0]["id"] == 1
    scoped = api.get(url+"&stage=failed&repo=team/demo&q=%231", auth=AUTH).json()
    assert scoped["total"] == 1 and scoped["prs"][0]["id"] == 1


def test_concurrent_supplement_and_comment_order(api):
    from app.db import Comment, Issue, Run
    from app.repositories import Repository
    post(api)
    git = FakeGitHub()
    git.published = []
    pipeline.process(api.db, 1, git, lambda *a: dict(model(*a), partial=True, incomplete_files=["search.py"]))
    url = "/api/runs/1/supplement"
    assert concurrent_requests(api, lambda c: c.post(url, auth=AUTH).status_code) == [202, 409]
    with api.db.begin() as s:
        assert s.query(Run).count() == 2 and s.query(Issue).one().side == "RIGHT"
        s.add(Repository(name="team/repo", enabled=True))
    page = api.get("/api/repositories?page=1", auth=AUTH).json()
    assert page["active"] == 1 and page["items"][0]["runs"] == 2

    order = iter(["01", "02"])
    def edit(client):
        second = next(order)
        comment = dict(id=89, in_reply_to_id=88, user={"login":"test"}, body=second,
                       updated_at=f"2026-01-02T10:00:{second}Z")
        return post(client, "change"+second, "edited", event="pull_request_review_comment",
                    comment=comment).status_code
    assert concurrent_requests(api, edit) == [202, 202]
    with api.db() as s:
        assert s.get(Comment, 89).body == "02"


def test_concurrent_upgrade_preserves_old_issue_and_recreates_index(api):
    from app.db import Issue, Pull
    from sqlalchemy import inspect, text
    with api.db.begin() as s:
        s.add(Pull(id=1, repo="team/old", number=1))
        s.flush()
        s.add(Issue(id=1, pr_id=1, line=18))
        s.flush()
        # 仅修改该用例新建的独立 schema，模拟旧版本数据库。
        s.execute(text("ALTER TABLE issues DROP COLUMN side"))
        s.execute(text("DROP INDEX ix_review_runs_latest"))
    ready = Barrier(2, timeout=10)
    def upgrade():
        ready.wait()
        db = connect(api.db.kw["bind"].url)
        try:
            with db() as s:
                issue = s.get(Issue, 1)
                assert (issue.side, issue.line) == ("RIGHT", 18)
            indexes = inspect(db.kw["bind"]).get_indexes("review_runs")
            assert any(i["name"] == "ix_review_runs_latest" for i in indexes)
        finally:
            db.kw["bind"].dispose()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(upgrade) for _ in range(2)]
        for future in futures:
            future.result()
