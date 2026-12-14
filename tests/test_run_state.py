"""事件时序、审查版本与人工决定，复用真实的数据库和 API。"""
import json
from unittest.mock import Mock

from app import hooks, pipeline, reviewer
from app.db import Issue, Pull, Run
from test_flow import AUTH, FakeGitHub, client, data, model, post


def deliver(db, seq, action, head="a", time=1, base="main", draft=False):
    payload = dict(action=action, repository={"full_name": "team/repo"}, installation={"id": 7},
                   pull_request=dict(user={"login": "dev"}, title="title " + str(seq), state="open",
                                     number=12, head={"sha": head * 40}, base={"ref": base}, draft=draft,
                                     updated_at=f"2026-01-01T00:00:{time:02d}Z"))
    with db.begin() as s:
        return hooks.receive(s, str(seq), "pull_request", payload)


def test_title_arrives_before_push(client):
    deliver(client.db, 1, "opened")
    git = FakeGitHub()
    git.pr = lambda: dict(state="open", head={"sha": "a" * 40}, base={"ref": "main"})
    pipeline.process(client.db, 1, git, model)
    deliver(client.db, 2, "edited", "b", 3)
    deliver(client.db, 3, "synchronize", "b", 2)
    view = data(client)
    assert view["prs"][0]["title"] == "title 2"
    assert [(r["head"], r["status"]) for r in view["runs"]] == [
        ("b" * 40, "queued"), ("a" * 40, "completed")]


def test_retarget_in_draft_requires_full_review_when_ready(client):
    deliver(client.db, 1, "opened")
    deliver(client.db, 2, "converted_to_draft", time=2, draft=True)
    deliver(client.db, 3, "edited", time=3, base="release", draft=True)
    assert deliver(client.db, 4, "ready_for_review", time=4, base="release") == "queued"
    assert deliver(client.db, 5, "ready_for_review", time=4, base="release") == "duplicate"
    assert data(client)["runs"][0]["force_full"]


def test_retarget_during_review_does_not_shift_twice_or_overwrite_summary(client):
    post(client)
    git = FakeGitHub()
    pipeline.process(client.db, 1, git, model)
    git.head = "b"
    post(client, "2", "synchronize", "b")
    git.compare = lambda *_: [dict(filename="search.py", patch="@@ -1,0 +2 @@\n+added")]
    summaries = []
    git.summary = lambda body, head: summaries.append(body)
    result = dict(issues=[], checks=[], partial=False, summary="ok", tokens=1)

    def overlap(*args):
        post(client, "3", "edited", "b", changes={"base": {"ref": {"from": "main"}}})
        pipeline.process(client.db, 3, git, lambda *_: result)
        return result

    pipeline.process(client.db, 2, git, overlap)
    view = data(client)
    assert view["issues"][0]["line"] == 9
    assert [r["status"] for r in view["runs"]] == ["completed", "stale", "completed"]
    assert len(summaries) == 1 and "全量" in summaries[0]


def test_previous_target_cannot_be_retried(client):
    post(client)
    git = FakeGitHub()
    git.summary = Mock(side_effect=TimeoutError)
    pipeline.process(client.db, 1, git, model)
    assert data(client)["runs"][0]["status"] == "failed"
    post(client, "2", "edited", changes={"base": {"ref": {"from": "main"}}})
    assert client.post("/api/runs/1/retry", auth=AUTH).status_code == 409


def test_remote_base_changed_before_callback(client):
    deliver(client.db, 1, "opened")
    git = FakeGitHub()
    git.pr = lambda: dict(state="open", head={"sha": "a" * 40}, base={"ref": "release"})
    pipeline.process(client.db, 1, git, model)
    assert data(client)["runs"][0]["status"] == "stale"
    assert not data(client)["issues"]


def test_retarget_after_line_comments_prevents_old_summary(client):
    post(client)
    git = FakeGitHub()
    publish = git.publish

    def overlapping_publish(*args):
        comments = publish(*args)
        post(client, "2", "edited", changes={"base": {"ref": {"from": "main"}}})
        return comments

    git.publish = overlapping_publish
    git.summary = Mock()
    pipeline.process(client.db, 1, git, model)
    git.summary.assert_not_called()
    assert data(client)["runs"][1]["status"] == "stale"


def test_decision_requires_current_timestamp(client):
    post(client)
    pipeline.process(client.db, 1, FakeGitHub(), model)
    original = data(client)["issues"][0]["updated_at"]
    url = "/api/issues/1/status"
    assert client.post(url, auth=AUTH, json=dict(status="fixed", updated_at=original)).is_success
    assert client.post(url, auth=AUTH, json=dict(status="accepted", updated_at=original)).status_code == 409
    assert client.post(url, auth=AUTH, json=dict(status="accepted")).is_error
    view = data(client)
    assert view["issues"][0]["status"] == "fixed"
    assert len(view["history"]) == 2


def test_locations_only_for_requested_issues_in_repository(client):
    with client.db.begin() as s:
        s.add_all([Pull(id=i, repo=name, number=i) for i, name in enumerate(["one/a", "one/b"], 1)])
        s.add_all(Issue(id=i, pr_id=1 if i < 3 else 2, path="file", line=i) for i in (1, 2, 3))
        s.add(Issue(id=2147483647, pr_id=1, path="file", line=4, side="LEFT"))
    url = "/api/pulls/1/issue-locations"
    assert client.get(url, params={"ids": "2,3"}, auth=AUTH).json() == {"2": {"path": "file", "line": 2}}
    assert client.get(url, params={"ids": "2147483647"}, auth=AUTH).json()["2147483647"]["side"] == "LEFT"
    for invalid in ("", "a", "1,2,", ",".join(["1"] * 101)):
        assert client.get(url, params={"ids": invalid}, auth=AUTH).status_code == 422


def test_same_second_late_old_head_keeps_completed_current_run(client):
    deliver(client.db, 1, "synchronize", "b")
    git = FakeGitHub()
    git.pr = lambda: dict(state="open", head={"sha": "b" * 40}, base={"ref": "main"})
    git.head = "b"
    pipeline.process(client.db, 1, git, model)
    deliver(client.db, 2, "synchronize", "a")
    pipeline.process(client.db, 2, git, model)
    detail = client.get("/api/pulls/1", auth=AUTH).json()
    assert detail["pr"]["head"] == "b" * 40
    assert detail["pr"]["current_run_id"] == 1
    assert [r["status"] for r in detail["runs"]] == ["stale", "completed"]


def test_lagging_remote_cannot_undo_a_newer_dated_push(client):
    deliver(client.db, 1, "opened")
    deliver(client.db, 2, "synchronize", "b", 2)
    git = FakeGitHub()
    git.pr = Mock(return_value=dict(state="open", head={"sha": "a" * 40}, base={"ref": "main"}))
    pipeline.process(client.db, 1, git, model)
    git.pr.assert_not_called()
    view = data(client)
    assert view["prs"][0]["head"] == "b" * 40
    assert [r["status"] for r in view["runs"]] == ["queued", "stale"]


def test_two_workers_correcting_same_second_push_do_not_cancel_each_other(client):
    deliver(client.db, 1, "synchronize", "b")
    deliver(client.db, 2, "synchronize", "a")
    git = FakeGitHub()
    git.head = "b"
    remote = dict(state="open", head={"sha": "b" * 40}, base={"ref": "main"})

    def overlap():
        git.pr = lambda: remote
        pipeline.process(client.db, 2, git, model)
        return remote

    git.pr = overlap
    pipeline.process(client.db, 1, git, model)
    assert [r["status"] for r in data(client)["runs"]] == ["stale", "completed"]


def test_same_second_late_old_base_cannot_cancel_full_review(client):
    deliver(client.db, 1, "opened")
    deliver(client.db, 2, "edited", "b", 2, "release")
    deliver(client.db, 3, "synchronize", "b", 2, "main")
    git = FakeGitHub()
    git.head = "b"
    git.pr = lambda: dict(state="open", head={"sha": "b" * 40}, base={"ref": "release"})
    git.summary = Mock()
    for ident in (1, 2, 3, 4):
        pipeline.process(client.db, ident, git, model)
    view = data(client)
    assert view["runs"][0]["status"] == "completed"
    assert view["runs"][0]["force_full"] and git.summary.call_count == 1
    assert deliver(client.db, 4, "edited", "b", 3, "release") == "synced"


def test_legacy_baseline_is_not_reused_with_unknown_original_target(client):
    with client.db.begin() as s:
        s.add(Pull(id=1, repo="team/repo", number=12, state="open", head="a" * 40))
        s.add(Run(id=1, pr_id=1, head="a" * 40, status="completed", publish_ids=[]))
    assert deliver(client.db, 1, "edited", time=3, base="release") == "queued"
    assert data(client)["runs"][0]["force_full"]


def test_return_from_draft_while_worker_reads_old_state(client):
    deliver(client.db, 1, "opened")
    git = FakeGitHub()

    def during_read():
        deliver(client.db, 2, "converted_to_draft", time=2, draft=True)
        deliver(client.db, 3, "ready_for_review", time=3)
        return dict(state="open", draft=True, head={"sha": "a" * 40}, base={"ref": "main"})

    git.pr = during_read
    pipeline.process(client.db, 1, git, model)
    assert [r["status"] for r in data(client)["runs"]] == ["queued", "stale"]


def test_model_cannot_overwrite_manual_decision_made_while_waiting(client):
    post(client)
    git = FakeGitHub()
    pipeline.process(client.db, 1, git, model)
    git.head = "b"
    post(client, "2", "synchronize", "b")

    def review(files, previous, delta):
        saved = client.post("/api/issues/1/status", auth=AUTH,
                            json=dict(status="pending", updated_at=previous[0]["updated_at"]))
        assert saved.is_success
        return dict(issues=[], checks=[dict(id=1, verdict="fixed", reason="自动复核")],
                    summary="ok", partial=False, tokens=1)

    pipeline.process(client.db, 2, git, review)
    view = data(client)
    assert view["issues"][0]["status"] == "pending"
    assert len(view["history"]) == 2
    assert view["runs"][0]["status"] == "partial"


def test_new_finding_cannot_reopen_concurrent_manual_fix(client):
    post(client)
    git = FakeGitHub()
    pipeline.process(client.db, 1, git, model)
    url = "/api/issues/1/status"

    def decide(status):
        stamp = data(client)["issues"][0]["updated_at"]
        assert client.post(url, auth=AUTH, json=dict(status=status, updated_at=stamp)).is_success

    decide("accepted")
    git.head = "b"
    post(client, "2", "synchronize", "b")

    def review(files, previous, delta):
        assert not previous
        decide("fixed")
        return model(files, previous, delta)

    pipeline.process(client.db, 2, git, review)
    view = data(client)
    assert view["issues"][0]["status"] == "fixed"
    assert view["runs"][0]["status"] == "partial"


def test_removing_guard_reopens_original_issue_after_fix(client, monkeypatch):
    git = FakeGitHub()
    git.published = []
    ordinary = "@@ -7,0 +8 @@\n+query(input)"
    protected = "@@ -7,0 +8,2 @@\n+guard()\n+query(input)"
    git.files = lambda: [dict(filename="search.py", patch=protected if git.head == "b" else ordinary)]
    changes = {"b": "@@ -8 +8,2 @@\n+guard()\n query(input)", "c": "@@ -8,2 +8 @@\n-guard()\n query(input)"}
    git.compare = lambda *_: [dict(filename="search.py", patch=changes[git.head])]

    def completion(*args):
        reply = model([], [], None)
        if git.head == "b":
            reply.update(issues=[], checks=[dict(id=1, verdict="fixed", evidence="guard()", reason="新增保护")])
        return dict(choices=[dict(message=dict(content=json.dumps(reply)))])

    monkeypatch.setattr(reviewer, "_completion", completion)
    for ident, head in enumerate("abc", 1):
        git.head = head
        post(client, str(ident), "synchronize", head)
        pipeline.process(client.db, ident, git)
    view = data(client)
    assert [h["status"] for h in view["history"]] == ["open", "fixed", "open"]
    assert len(view["issues"]) == len(git.published) == 1
    assert view["issues"][0]["line"] == 8
