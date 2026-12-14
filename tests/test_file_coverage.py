"""多轮推送只替换 GitHub 和模型传输，核对实际发送的文件、补丁与历史证据。"""
import json

import pytest

from app import pipeline, reviewer
from app.db import Issue, ReviewCoverage, Run
from test_flow import FakeGitHub, client, post


def file(name, *lines, **metadata):
    return dict(filename=name, patch=f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + s for s in lines),
                **metadata)


A, B, C = (file(name, "old()") for name in ("a.py", "b.py", "c.py"))


@pytest.fixture
def push(client, monkeypatch):
    git = FakeGitHub()
    calls = []

    def completion(messages, *args):
        batch = json.loads(messages[1]["content"])
        calls.extend(batch)
        result = dict(summary="ok", issues=[dict(path=p) for p in git.invalid], checks=git.checks)
        return dict(choices=[dict(message=dict(content=json.dumps(result)))], usage=dict(total_tokens=7))

    monkeypatch.setattr(reviewer, "_completion", completion)

    def review(head, files, delta=None, invalid=(), checks=()):
        calls.clear()
        git.head, git.invalid, git.checks = head, invalid, checks
        git.files = lambda: files
        git.compare = lambda *_: delta
        assert post(client, head, "synchronize", head).json()["status"] == "queued"
        with client.db() as s:
            ident = s.query(Run).order_by(Run.id.desc()).first().id
        pipeline.process(client.db, ident, git)
        with client.db() as s:
            run = s.get(Run, ident)
            assert run.status in ("completed", "partial"), run.error
            assert len({item["path"] for item in calls}) == len(calls)
            return run, {item["path"]: item for item in calls}

    return review


def test_only_incomplete_and_new_changes_sent_then_gap_clears(push):
    first, batch = push("a", [A, B, C], invalid=["b.py"])
    assert first.status == "partial" and set(batch) == {"a.py", "b.py", "c.py"}
    new = file("c.py", "old()", "fresh()")
    delta = [dict(filename="c.py", patch="@@ -1,0 +2 @@\n+fresh()")]
    second, batch = push("b", [A, B, new], delta)
    assert second.mode == "incremental" and second.status == "completed"
    assert set(second.files) == set(batch) == {"b.py", "c.py"}
    assert batch["b.py"]["reportable"] == [1]
    assert batch["c.py"]["reportable"] == [2] and "old()" not in batch["c.py"]["patch"]
    assert "补审 1 个文件" in second.summary
    third, batch = push("c", [A, B, new], [])
    assert third.mode == "incremental" and third.tokens == 0 and not third.files and not batch


@pytest.mark.parametrize("renamed", [False, True])
def test_changed_gap_uses_whole_pr_file_but_only_real_delta_for_history(push, client, renamed):
    push("a", [A, B, C], invalid=["b.py"])
    with client.db.begin() as s:
        s.add(Issue(id=1, pr_id=1, path="b.py", snippet="old()", line=1, title="风险", description="说明"))
    path = "new.py" if renamed else "b.py"
    changed = dict(filename=path, patch="@@ -1 +1,2 @@\n+guard()\n old()")
    if renamed:
        changed.update(status="renamed", previous_filename="b.py")
    current = file(path, "guard()", "old()")
    check = dict(id=1, verdict="fixed", evidence="guard()", reason="保护条件已添加")
    run, batch = push("b", [A, current, C], [changed], checks=[check])
    assert run.mode == "incremental" and run.files == [path]
    assert batch[path]["reportable"] == [1, 2]
    assert batch[path]["previous"][0]["change"]["added"] == ["guard()"]
    with client.db() as s:
        issue = s.get(Issue, 1)
        assert (issue.path, issue.line, issue.status) == (path, 2, "fixed")


def test_multiple_gaps_follow_new_results_and_disappear_when_reverted(push):
    push("a", [A, B, C], invalid=["b.py", "c.py"])
    second, batch = push("b", [A, B, C], [], invalid=["c.py"])
    assert second.status == "partial" and set(batch) == {"b.py", "c.py"}
    reverted = dict(filename="c.py", patch="@@ -1 +0,0 @@\n-old()", status="removed")
    third, batch = push("c", [A, B], [reverted])
    assert third.mode == "incremental" and third.status == "completed" and not batch


def test_partial_files_remain_partial_without_resending_covered_files(push):
    files = [A, dict(filename="b.py"), file(".env", "placeholder")]
    push("a", files)
    second, batch = push("b", files, [])
    assert second.status == "partial" and second.mode == "incremental"
    assert not batch and second.tokens == 0 and set(second.files) == {"b.py", ".env"}
    third, batch = push("c", [A, B, files[2]], [])
    assert set(batch) == {"b.py"} and third.status == "partial"


def test_omitted_check_retries_renamed_file_without_double_relocation(push, client):
    push("a", [A, B, C])
    with client.db.begin() as s:
        s.add(Issue(id=1, pr_id=1, path="b.py", snippet="old()", line=1, title="风险", description="说明"))
    renamed = file("new.py", "guard()", "old()")
    change = dict(filename="new.py", previous_filename="b.py", status="renamed",
                  patch="@@ -1 +1,2 @@\n+guard()\n old()")
    first, batch = push("b", [A, renamed, C], [A, change])
    assert first.status == "partial" and batch["new.py"]["previous"][0]["id"] == 1
    with client.db() as s:
        assert s.get(ReviewCoverage, first.id).incomplete_files == ["new.py"]
    second, batch = push("c", [A, renamed, C], [])
    assert second.files == ["new.py"] and not batch["new.py"]["previous"]
    with client.db() as s:
        issue = s.get(Issue, 1)
        assert (issue.path, issue.line, issue.status) == ("new.py", 2, "pending")


def test_max_batches_skips_only_unfinished_files(push, monkeypatch):
    monkeypatch.setattr(reviewer, "MAX_CHARS", 150)
    monkeypatch.setattr(reviewer, "MAX_BATCHES", 1)
    for head, path, status in [("a", "a.py", "partial"), ("b", "b.py", "partial"), ("c", "c.py", "completed")]:
        run, batch = push(head, [A, B, C], [])
        assert list(batch) == [path] and run.status == status


def test_unattributable_result_only_repeats_its_batch(monkeypatch):
    monkeypatch.setattr(reviewer, "MAX_CHARS", 190)

    def completion(messages, *args):
        batch = json.loads(messages[1]["content"])
        result = dict(summary="ok", issues=[None] if batch[0]["path"] == "a.py" else [], checks=[])
        return dict(choices=[dict(message=dict(content=json.dumps(result)))])

    monkeypatch.setattr(reviewer, "_completion", completion)
    result = reviewer.review([A, B, C], [], None)
    assert result["incomplete_files"] == ["a.py", "b.py"]


@pytest.mark.parametrize("reason", ["diverged", "rule", "retarget"])
def test_file_coverage_cannot_cross_full_review_boundaries(push, client, reason):
    push("a", [A, B], invalid=["b.py"])
    if reason == "rule":
        from app.activity import Activity
        with client.db.begin() as s:
            s.get(Activity, 1).rules = [{"id": 1}]
    if reason == "retarget":
        from app.run_state import ReviewTarget
        with client.db.begin() as s:
            s.get(ReviewTarget, 1).needs_full = True
    run, batch = push("b", [A, B], None if reason == "diverged" else [])
    assert run.mode == "full" and set(batch) == {"a.py", "b.py"}
