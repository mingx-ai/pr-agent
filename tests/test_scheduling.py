"""定时扫描、超时与恢复都以数据库记录为准，不访问真实 Redis。"""
import json
from datetime import datetime, timedelta

import pytest

from app import pipeline, reviewer, worker
from app.db import CHINA, Pull, ReviewBatch, Run, connect
from test_flow import FakeGitHub


def queued(count):
    db = connect("sqlite://")
    with db.begin() as s:
        for i in range(1, count+1):
            s.add(Pull(id=i, repo="example/test", number=i, state="open", head="a"*40))
            s.add(Run(id=i, pr_id=i, head="a"*40))
    return db


def test_lease_suppresses_duplicate_scans_and_recovers_lost_message(monkeypatch):
    db = queued(2)
    sent = []
    worker.dispatch(db, sent.append)
    worker.dispatch(db, sent.append)
    assert sent == [1, 2]
    with db.begin() as s:
        s.get(Run, 1).status = "completed"
    class Later(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.now(tz) + timedelta(minutes=2)
    monkeypatch.setattr(worker, "datetime", Later)
    worker.dispatch(db, sent.append)
    assert sent == [1, 2, 2]


def test_failed_submit_releases_only_unsent_tasks():
    db = queued(3)
    sent = []
    def submit(i):
        if i == 2:
            raise ConnectionError
        sent.append(i)
    with pytest.raises(ConnectionError):
        worker.dispatch(db, submit)
    worker.dispatch(db, sent.append)
    assert sent == [1, 2, 3]


def test_dispatch_bounded_while_workers_busy():
    db = queued(42)
    sent = []
    for _ in range(5):
        worker.dispatch(db, sent.append)
    assert sent == list(range(1, 21))
    pipeline.process(db, 1, FakeGitHub(), lambda *_: dict(
        issues=[], checks=[], summary="ok", partial=False, tokens=0))
    worker.dispatch(db, sent.append)
    assert sent == list(range(1, 22))


def test_separate_celery_routes_and_limits():
    router = worker.celery.amqp.router
    assert [router.route({}, t.name)["queue"].name for t in (
        worker.execute, worker.sync_repositories, worker.scan)] == ["reviews", "repositories", "dispatch"]
    assert 0 < worker.execute.soft_time_limit < worker.execute.time_limit


def test_budget_protects_finalization_and_keeps_last_good_batch(monkeypatch):
    from app import budget
    db = queued(1)
    clock = [0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reviewer, "MAX_CHARS", 160)
    git = FakeGitHub()
    git.files = lambda: [dict(filename=f"{i}.py", patch="@@ -0,0 +1 @@\n+pass") for i in range(3)]
    requests = []
    def reply(messages, config, timeout, truncated):
        requests.append(timeout)
        if len(requests) <= 2:
            clock[0] = budget.SOFT_LIMIT - budget.PUBLISH_RESERVE - (15 if len(requests) == 1 else 0)
        return dict(choices=[dict(message=dict(content=json.dumps(dict(summary="ok", issues=[], checks=[]))))],
                    usage=dict(total_tokens=5))
    monkeypatch.setattr(reviewer, "_completion", reply)
    pipeline.process(db, 1, git)
    assert requests == [90, 15]
    with db.begin() as s:
        run = s.get(Run, 1)
        assert run.status == "failed" and "时间预算" in run.error and run.tokens == 10
        assert s.query(ReviewBatch).count() == 2 and run.publish_ids is None
        run.status = "queued"
    clock[0] = 0
    pipeline.process(db, 1, git)
    with db() as s:
        run = s.get(Run, 1)
        assert run.status == "completed" and run.tokens == 15 and requests == [90, 15, 90]
        assert not s.query(ReviewBatch).count()


def test_late_model_format_error_never_starts_retry(monkeypatch):
    from app import budget
    db = queued(1)
    clock = [0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    git = FakeGitHub()
    git.files = lambda: [dict(filename="a.py", patch="@@ -0,0 +1 @@\n+pass")]
    requests = []
    def bad(*args):
        clock[0] = budget.SOFT_LIMIT - budget.PUBLISH_RESERVE
        requests.append(1)
        return dict(choices=[dict(message=dict(content="invalid"))], usage=dict(total_tokens=2))
    monkeypatch.setattr(reviewer, "_completion", bad)
    pipeline.process(db, 1, git)
    with db() as s:
        run = s.get(Run, 1)
        assert requests == [1] and run.tokens == 2 and "时间预算" in run.error


def test_recovery_skips_queued_and_marks_only_timed_out_run():
    db = queued(3)
    with db.begin() as s:
        for i, age in [(2, 21), (3, 23)]:
            run = s.get(Run, i)
            run.started_at = (datetime.now(CHINA) - timedelta(minutes=age)).isoformat()
            run.status = "running"
    sent = []
    worker.dispatch(db, sent.append)
    assert sent == [1]
    with db() as s:
        assert [r.status for r in s.query(Run).order_by(Run.id)] == ["queued", "running", "failed"]


def test_sync_and_dispatch_heartbeats_do_not_mask_stopped_review_worker(monkeypatch):
    db = queued(1)
    from app.activity import live
    monkeypatch.setattr(worker, "database", lambda: db)
    for role in ("repositories", "dispatch"):
        monkeypatch.setenv("WORKER_ROLE", role)
        worker.worker_alive()
        with db() as s:
            assert not live(s)["online"]
    monkeypatch.setenv("WORKER_ROLE", "reviews")
    worker.worker_alive()
    with db() as s:
        assert live(s)["online"]


def test_github_auth_and_pages_draw_from_same_budget_before_publishing(monkeypatch):
    import httpx
    from app import budget, github
    clock = [0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    monkeypatch.setattr(github, "_sign", lambda _: "signed")
    git = github.GitHub(1, "example/test", 1, config=dict(bot_login="app", app_id="1", private_key=""))
    git.budget = budget.Budget()
    clock[0] = budget.SOFT_LIMIT - budget.PUBLISH_RESERVE - 5
    timeouts = []

    def send(method, url, timeout, **kwargs):
        timeouts.append(timeout)
        clock[0] += 3
        if method == "POST":
            return httpx.Response(200, json={"token":"test"}, request=httpx.Request(method, url))
        return httpx.Response(200, json=[{}], request=httpx.Request(method, url),
                              headers={"Link": '<https://example.invalid/>; rel="next"'})

    monkeypatch.setattr(httpx, "request", send)
    with pytest.raises(budget.BudgetExceeded):
        list(git._pages("/test"))
    assert timeouts == [5, 2]
    git.budget.start_publish()
    assert git.budget.timeout(90) == budget.PUBLISH_RESERVE - 1
