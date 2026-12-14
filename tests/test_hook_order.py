"""按来源版本同步评论，重放不同 delivery 也不能使讨论倒退。"""
import asyncio
import hmac
import json
import threading

import httpx
import pytest

from app import main
from app.db import Comment, Issue, Pull
from test_flow import SECRET, client, post


@pytest.fixture
def discussion(client):
    with client.db.begin() as s:
        s.add(Pull(id=1, repo="team/repo", number=12))
        s.add(Issue(id=1, pr_id=1, comment_id=88))
    deliveries = iter(range(20))
    def send(action, second):
        ts = f"2026-01-02T10:00:{second:02d}Z"
        if action in {"resolved", "unresolved"}:
            event = "pull_request_review_thread"
            payload = dict(thread=dict(comments=[{"id":88}], updated_at=ts))
        else:
            event = "pull_request_review_comment"
            payload = dict(comment=dict(id=89, in_reply_to_id=88, user=dict(login="test"),
                                        created_at="2026-01-02T10:00:01Z", updated_at=ts,
                                        body=f"{action}-{second}"))
        return post(client, str(next(deliveries)), action, event=event, **payload).json()["status"]
    return send


def test_old_edits_and_same_second_creation_cannot_overwrite_newer_edit(client, discussion):
    assert discussion("edited", 3) == "synced"
    assert discussion("edited", 2) == "stale"
    assert discussion("created", 3) == "stale"
    with client.db() as s:
        assert s.get(Comment, 89).body == "edited-3"
    assert discussion("edited", 4) == "synced"


@pytest.mark.parametrize("initial", [False, True])
def test_delete_is_terminal_even_if_the_edit_is_delivered_later(client, discussion, initial):
    if initial:
        discussion("created", 1)
    assert discussion("deleted", 3) == "synced"
    with client.db() as s:
        changed = s.get(Issue, 1).updated_at
    assert discussion("edited", 2) == "stale"
    assert discussion("created", 1) == "stale"
    with client.db() as s:
        assert s.get(Comment, 89) is None
        assert s.get(Issue, 1).updated_at == changed


def test_thread_version_independent_of_comment_version(client, discussion):
    discussion("resolved", 4)
    assert discussion("unresolved", 2) == "stale"
    with client.db() as s:
        assert s.get(Issue, 1).thread_resolved
    assert discussion("unresolved", 5) == "synced"


def test_webhook_runs_both_database_steps_off_event_loop(client, monkeypatch):
    threads = []
    def record(fn):
        def call(*args, **kwargs):
            threads.append(threading.get_ident())
            return fn(*args, **kwargs)
        return call
    monkeypatch.setattr(main, "stored", record(main.stored))
    monkeypatch.setattr(main, "receive", record(main.receive))
    async def run():
        raw = json.dumps({"action":"ping"}).encode()
        headers = {"x-github-event":"ping", "x-github-delivery":"hook",
                   "x-hub-signature-256":"sha256="+hmac.new(SECRET.encode(), raw, "sha256").hexdigest()}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as api:
            assert (await api.post("/webhook", content=raw, headers=headers)).status_code == 202
        assert len(threads) == 2 and threading.get_ident() not in threads
    asyncio.run(run())


def test_same_second_edits_use_previous_text_and_duplicates_do_not_touch_the_issue(client, discussion):
    discussion("edited", 3)
    def edit(ident, previous, text):
        comment = dict(id=89, in_reply_to_id=88, user=dict(login="test"), body=text, updated_at="2026-01-02T10:00:03Z")
        return post(client, ident, "edited", event="pull_request_review_comment",
                    comment=comment, changes={"body":{"from":previous}}).json()["status"]
    assert edit("old", "original", "older") == "stale"
    assert edit("new", "edited-3", "new") == "synced"
    with client.db() as s:
        assert s.get(Comment, 89).body == "new"
        assert s.get(Comment, 89).created_at.startswith("2026-01-02")
        changed = s.get(Issue, 1).updated_at
    assert edit("duplicate", "edited-3", "new") == "duplicate"
    with client.db() as s:
        assert s.get(Issue, 1).updated_at == changed
