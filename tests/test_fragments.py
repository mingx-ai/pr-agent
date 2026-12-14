"""核对真正发送的代码，避免文件名出现一次就被算作整文件已审。"""
import json

import pytest

from app import pipeline, reviewer
from app.db import Run
from test_flow import FakeGitHub, client, post


@pytest.fixture
def sent(monkeypatch):
    batches = []

    def reply(messages, *args):
        content = messages[1]["content"]
        assert len(content) <= reviewer.MAX_CHARS
        batches.append(json.loads(content))
        answer = dict(summary="ok", issues=[], checks=[])
        return dict(choices=[dict(message=dict(content=json.dumps(answer)))], usage=dict(total_tokens=2))

    monkeypatch.setattr(reviewer, "_completion", reply)
    return batches


@pytest.mark.parametrize("at_end", [False, True])
def test_split_preserves_deletion_with_eligible_code(sent, at_end):
    delete = "@@ -4 +3,0 @@\n-guard()"
    additions = "@@ -20,0 +20,2000 @@\n" + "\n".join(f"+line({i})" for i in range(2000))
    patch = (additions + "\n@@ -30 +2029,0 @@\n-guard()") if at_end else (delete + "\n" + additions)
    result = reviewer.review([dict(filename="sample.py", patch=patch)], [], None)
    assert len(sent) > 1
    assert any(any("] guard()" in f["patch"] and f["deleted"] for f in batch) and any(f["reportable"] for f in batch)
               for batch in sent)
    assert not result["partial"]


def test_oversize_deletion_is_incomplete(sent):
    patch = "@@ -4 +3,0 @@\n-" + "x"*25000 + "\n@@ -20,0 +20 @@\n+call()"
    result = reviewer.review([dict(filename="sample.py", patch=patch)], [], None)
    assert sent and result["partial"] and result["incomplete_files"] == ["sample.py"]


def added(count, prefix="call"):
    patch = f"@@ -0,0 +1,{count} @@\n" + "\n".join(f"+{prefix}({i})" for i in range(count))
    return dict(filename="sample.py", patch=patch)


@pytest.fixture
def push(client, sent):
    git = FakeGitHub()
    def execute(head, large, extra=()):
        sent.clear()
        git.head = head
        git.files = lambda: [large, *extra]
        git.compare = lambda *_: list(extra)
        assert post(client, head, "synchronize", head).json()["status"] == "queued"
        with client.db() as s:
            ident = s.query(Run).order_by(Run.id.desc()).first().id
        pipeline.process(client.db, ident, git)
        with client.db() as s:
            run = s.get(Run, ident)
            assert run.status in ("completed", "partial"), run.error
            assert len(sent) <= reviewer.MAX_BATCHES and run.tokens == 2 * len(sent)
        lines = [n for batch in sent for item in batch if item["path"] == "sample.py" for n in item["reportable"]]
        assert len(lines) == len(set(lines))
        return run.status, set(lines)
    return execute


@pytest.mark.parametrize("count", [18000, 26000])
def test_unrelated_push_makes_progress_without_repeating_prefix(push, count):
    large = added(count)
    seen = set()
    for head in "abcdefghi":
        extra = [] if head == "a" else [dict(filename=head+".py", patch="@@ -0,0 +1 @@\n+pass")]
        status, lines = push(head, large, extra)
        assert lines and not lines & seen
        seen.update(lines)
        if status == "completed":
            break
    assert status == "completed" and seen == set(range(1, count+1))


def test_fragment_coverage_is_bound_to_entire_patch(push):
    status, lines = push("a", added(18000))
    assert status == "partial" and 1 in lines
    # 仅末行发生改变，前面分片的输入也需要重新审查。
    large = added(18000)
    large["patch"] = large["patch"].replace("call(17999)", "diff(17999)")
    assert 1 in push("b", large)[1]


def test_large_removed_file_preserves_left_coordinates(sent):
    patch = "@@ -12,2400 +11,0 @@\n" + "\n".join(f"-cleanup({i})" for i in range(2400))
    result = reviewer.review([dict(filename="sample.py", patch=patch)], [], None)
    assert not result["partial"] and len(sent) > 1
    assert [line for batch in sent for item in batch for line in item["deleted"]] == list(range(12, 2412))
    assert all(not item["reportable"] for batch in sent for item in batch)


@pytest.mark.parametrize("removed,added", [(1800, 1800), (1, 2400), (2400, 1)])
def test_contiguous_replacement_keeps_both_sides_with_real_coordinates(sent, removed, added):
    rows = [f"-before({n})" for n in range(removed)] + [f"+after({n})" for n in range(added)]
    patch = f"@@ -10,{removed} +10,{added} @@\n" + "\n".join(rows)
    result = reviewer.review([dict(filename="core.py", patch=patch)], [], None)
    assert not result["partial"] and len(sent) > 1
    items = [item for batch in sent for item in batch]
    assert [n for item in items for n in item.get("deleted", [])] == list(range(10, 10+removed))
    assert [n for item in items for n in item["reportable"]] == list(range(10, 10+added))
    for item in items:
        for n in item.get("deleted", []):
            assert f"-[{n}] before({n-10})" in item["patch"]
        for n in item["reportable"]:
            assert f"+[{n}] after({n-10})" in item["patch"]
        if removed == added:
            assert item["deleted"] == item["reportable"]


def test_same_head_supplement_only_missing_fragments_once(client, sent, push):
    from test_flow import AUTH
    large = added(18000)
    status, seen = push("a", large)
    assert status == "partial"
    git = FakeGitHub()
    git.files = lambda: [large]
    git.compare = lambda *args: pytest.fail("identical head does not need compare")
    url = "/api/runs/1/supplement"
    assert client.post(url).status_code == 401
    assert client.post(url, auth=AUTH).json()["status"] == "queued"
    assert client.post(url, auth=AUTH).status_code == 409
    sent.clear()
    pipeline.process(client.db, 2, git)
    with client.db() as s:
        assert s.get(Run, 1).status == "partial"
        assert s.get(Run, 2).status == "completed"
        assert s.get(Run, 2).mode == "incremental"
        assert s.get(Run, 2).tokens == len(sent)*2
    rest = {n for batch in sent for item in batch for n in item["reportable"]}
    assert not rest & seen and seen | rest == set(range(1, 18001))
    assert client.post("/api/runs/2/supplement", auth=AUTH).status_code == 409


def test_unavailable_deep_review_does_not_starve_unseen_lines(client, sent, monkeypatch):
    from test_flow import AUTH
    monkeypatch.setattr(reviewer, "MAX_BATCHES", 1)
    paths, count = ("auth.py", "payment.py"), 2100
    files = [dict(added(count), filename=path) for path in paths]
    git = FakeGitHub()
    git.files = lambda: files
    git.code_tree = lambda head: []  # 两个文件均触发深审，但无法取得跨文件证据。
    assert post(client).json()["status"] == "queued"
    expected = {(path, n) for path in paths for n in range(1, count+1)}
    seen = set()
    for ident in range(1, 9):
        if ident > 1:
            assert client.post(f"/api/runs/{ident-1}/supplement", auth=AUTH).status_code == 202
        sent.clear()
        pipeline.process(client.db, ident, git)
        with client.db() as s:
            assert s.get(Run, ident).status == "partial"
        batch, = sent
        lines = {(item["path"], n) for item in batch for n in item["reportable"]}
        assert lines - seen, f"第 {ident} 轮未覆盖任何新行"
        seen.update(lines)
        if seen == expected:
            break
    assert seen == expected


def test_changed_head_or_revoked_access_prevents_supplement(push, client):
    from app.repositories import Repository
    from test_flow import AUTH
    assert push("a", added(18000))[0] == "partial"
    url = "/api/runs/1/supplement"
    with client.db.begin() as s:
        s.add(Repository(name="team/repo", installation=7, enabled=False))
    assert client.post(url, auth=AUTH).status_code == 409
    with client.db.begin() as s:
        s.query(Repository).one().enabled = True
    post(client, "new", "synchronize", "b")
    assert client.post(url, auth=AUTH).status_code == 409


@pytest.mark.parametrize("deleted,count", [(False, 1800), (True, 1800), (True, 963)])
def test_incremental_guard_context_is_reviewed_before_remaining_large_file_slices(sent, monkeypatch, deleted, count):
    monkeypatch.setattr(reviewer, "MAX_BATCHES", 1)
    full = added(count)
    guard = "guard(" + "x"*300 + ")"
    change = dict(filename="sample.py", patch=f"@@ -1,2 +1 @@\n-{guard}\n call(0)")
    if deleted:
        rows = "\n".join(f"-cleanup({i})" for i in range(count))
        full = dict(filename="sample.py", patch=f"@@ -1,{count} +0,0 @@\n{rows}")
        change["patch"] = f"@@ -1 +0,0 @@\n-{guard}"
    previous = {}
    seen = set()
    for step in range(5):
        sent.clear()
        result = reviewer.review([full], [], [change] if not step else [full],
                                 history_delta=[change] if not step else [], covered=previous)
        items, = sent
        context = [i for i in items if i.get("removed_since")]
        if not step:
            assert context and context[0]["removed_since"] == [guard]
            assert 1 in context[0]["deleted" if deleted else "reportable"]
        else:
            assert not context
        lines = {n for item in items for n in item["deleted" if deleted else "reportable"]}
        assert not lines & seen
        seen.update(lines)
        if not result["partial"]:
            break
        previous = result["fragments"]
    assert seen == set(range(1, count+1)) and not result["partial"]


def test_large_removed_context_fits_with_first_slice(sent):
    removed = [f"login({i})" for i in range(1200)]
    patch = "@@ -1,1201 +1 @@\n" + "\n".join("-" + row for row in removed) + "\n call(0)"
    change = dict(filename="sample.py", patch=patch)
    result = reviewer.review([added(2000)], [], [change])
    items = [item for batch in sent for item in batch]
    assert items[0].get("removed_since") == removed
    assert [n for item in items for n in item["reportable"]] == list(range(1, 2001))
    assert not result["partial"]


def test_unverified_history_does_not_starve_next_file(monkeypatch):
    from app.review.context import CodeContext
    monkeypatch.setattr(reviewer, "MAX_BATCHES", 1)
    files = [added(800), dict(added(800), filename="other.py")]
    change = dict(filename="sample.py", patch="@@ -1,2 +1 @@\n-login()\n call(0)")
    old = dict(id=1, path="sample.py", line=1, snippet="login()", title="登录", description="重复调用")
    git = FakeGitHub()
    git.code_tree = lambda head: []
    sent = []

    def answer(content, *args, **kwargs):
        item, = json.loads(content)
        sent.append(item["path"])
        checks = [dict(id=1, verdict="open", reason="待核实")] if item["previous"] else []
        return dict(issues=[], checks=checks, summary="ok"), 0

    monkeypatch.setattr(reviewer, "_ask", answer)
    covered = {}
    for _ in range(2):
        result = reviewer.review(files, [old], files, history_delta=[change], covered=covered,
                                 context=CodeContext(git, "head", files))
        assert result["partial"]
        covered = result["fragments"]
    assert sent == ["sample.py", "other.py"]
