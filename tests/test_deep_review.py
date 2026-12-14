"""离线验证深审触发、工具边界、证据校验和失败降级。"""
import json

import httpx
import pytest

from app import pipeline, reviewer
from app.db import Issue, Run
from app.review.context import CodeContext
from test_flow import FakeGitHub, client, post

HEAD = "a"*40
PATH = "checkout.py"
LINE = "return refund(total)"
FILE = dict(filename=PATH, patch="@@ -0,0 +1 @@\n+" + LINE)
ISSUE = dict(path=PATH, line=1, snippet=LINE, rule="negative", title="金额可能为负",
             severity="high", type="bug", description="负数会改变结算方向", suggestion="检查金额")
BASE = dict(summary="初审完成", issues=[], checks=[])
SEARCH = dict(action="query", queries=[dict(tool="search_code", symbol="refund")])
READ = dict(action="query", queries=[dict(tool="read_file", path="ledger.py", line=2)])
PROOF = dict(target=PATH, path="ledger.py", line=1, quote="def refund(total):", symbol="refund")
FINISH = dict(action="finish", evidence=[PROOF], issues=[], dismissed=[], checks=[])


class Source(FakeGitHub):
    def __init__(self):
        self.reads = []
        self.trees = []
        self.published = []
        self.entries = [dict(type="blob", path="ledger.py", size=64, sha="b"*40, mode="100644")]
        self.text = "def refund(total):\n    check(total)\n    return post(total)\n"

    def files(self):
        return [FILE]

    def code_tree(self, head):
        assert head == HEAD
        self.trees.append(head)
        return self.entries

    def code_blob(self, sha):
        assert sha == "b"*40
        self.reads.append(sha)
        return self.text


@pytest.fixture
def service(monkeypatch):
    calls, replies = [], []

    def complete(messages, *args, **kwargs):
        calls.append(list(messages))
        reply = replies.pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, Exception):
            raise reply
        return dict(choices=[dict(message=dict(content=json.dumps(reply)))], usage=dict(total_tokens=11))

    monkeypatch.setattr(reviewer, "_completion", complete)
    return Source(), calls, replies


def review(service, files=None, **kwargs):
    git, _, _ = service
    files = [FILE] if files is None else files
    return reviewer.review(files, [], None, context=CodeContext(git, HEAD, files), **kwargs)


def test_search_then_read_then_finish_across_files(service):
    git, calls, replies = service
    replies.extend([BASE, SEARCH, READ, dict(FINISH, issues=[ISSUE])])
    usage = []
    result = review(service, usage=usage.append)
    assert result["issues"] == [ISSUE] and not result["partial"]
    assert "深度审查" in result["summary"] and "ledger.py:1" in result["summary"]
    assert "check(total)" not in json.dumps(result)
    assert git.trees == [HEAD] and len(git.reads) == 1
    assert [len(c) for c in calls] == [2, 2, 4, 6] and not replies
    assert "check(total)" in calls[-1][-1]["content"]
    assert usage == [11]*4 and result["tokens"] == 44


def test_ordinary_changes_do_not_read_repository(service):
    git, calls, replies = service
    replies.append(BASE)
    result = review(service, [dict(filename="label.py", patch="@@ -0,0 +1 @@\n+caption()")])
    assert result["summary"] == "初审完成" and not git.trees and len(calls) == 1


@pytest.mark.parametrize("hint", [None, "outside.py", {"path": "outside.py"}, ["outside.py", [], {}, 1]])
def test_invalid_context_hint_does_not_retry_or_read_other_files(service, hint):
    git, calls, replies = service
    file = dict(filename="label.py", patch="@@ -0,0 +1 @@\n+caption()")
    issue = dict(ISSUE, path="label.py", snippet="caption()", severity="medium")
    replies.extend([dict(BASE, issues=[issue], needs_context=hint)] * 2)
    result = review(service, [file])
    assert result["issues"] == [issue] and result["tokens"] == 11
    assert len(calls) == 1 and not git.trees
    assert "needs_context" in result["summary"] and "outside.py" not in json.dumps(result)


def test_mixed_context_hints_keep_only_real_batch_targets(service):
    git, calls, replies = service
    file = dict(FILE, patch=FILE["patch"].replace("refund", "render"))
    git.text = git.text.replace("refund", "render")
    proof = dict(PROOF, quote="def render(total):", symbol="render")
    replies.extend([dict(BASE, needs_context=["outside.py", PATH, {}, PATH]), READ,
                    dict(FINISH, evidence=[proof])])
    result = review(service, [file, dict(filename="label.py", patch="@@ -0,0 +1 @@\n+caption()")])
    assert len(calls) == 3 and result["tokens"] == 33 and not result["partial"]
    assert json.loads(calls[1][1]["content"])["focus"] == [PATH]
    assert "outside.py" not in json.dumps([calls, result])


def test_bad_hint_still_allows_risk_trigger_and_keeps_real_coverage_gap(service):
    _, calls, replies = service
    replies.extend([dict(BASE, issues=[ISSUE, dict(ISSUE, line=False)], needs_context=["outside.py"]),
                    READ, FINISH])
    result = review(service)
    assert len(calls) == 3 and result["issues"] == [ISSUE]
    assert result["partial"] and result["incomplete_files"] == [PATH]
    assert "ledger.py:1" in result["summary"] and "outside.py" not in result["summary"]


def test_agent_keeps_team_rules_in_the_trusted_prompt_across_turns(service):
    _, calls, replies = service
    replies.extend([BASE, SEARCH, FINISH])
    rules = [dict(id=7, title="金额规则", content="金额按分比较")]
    review(service, rules=rules)
    for messages in calls:
        assert "金额按分比较" in messages[0]["content"] and messages[0]["role"] == "system"
        assert LINE not in messages[0]["content"]


@pytest.mark.parametrize("cause", ["uncertain", "security", "critical", "high"])
def test_deep_trigger_from_first_pass_even_without_keyword(service, cause):
    git, calls, replies = service
    file = dict(FILE, patch=FILE["patch"].replace("refund", "render"))
    git.text = git.text.replace("refund", "render")
    proof = dict(PROOF, quote="def render(total):", symbol="render")
    issue = dict(ISSUE, snippet="return render(total)", severity=cause if cause != "security" else "low",
                 type="security" if cause == "security" else "bug")
    first = dict(BASE, needs_context=[PATH]) if cause == "uncertain" else dict(BASE, issues=[issue])
    replies.extend([first, READ, dict(FINISH, evidence=[proof])])
    result = review(service, [file])
    assert not result["partial"] and result["issues"] == first["issues"] and len(calls) == 3


@pytest.mark.parametrize("bad", [
    dict(FINISH, evidence=[]), dict(FINISH, evidence=[dict(PROOF, quote="def refund():")]),
    dict(FINISH, evidence=[dict(PROOF, line=True)]), dict(FINISH, evidence=[dict(PROOF, path="other.py")]),
    dict(FINISH, evidence=[dict(PROOF, symbol="def")]), dict(FINISH, evidence=[dict(PROOF, target="other.py")]),
    dict(FINISH, issues=[dict(ISSUE, path="ledger.py")]), dict(FINISH, issues=[dict(ISSUE, snippet="other()")]),
    dict(FINISH, dismissed=[dict(id=1, reason="无依据")]), dict(FINISH, dismissed=[dict(id=True, evidence=0, reason="错")]),
    httpx.ReadTimeout("private-output"), {"unexpected": "private-output"},
])
def test_bad_deep_answer_preserves_initial_finding_and_marks_only_affected_path(service, bad):
    _, calls, replies = service
    replies.extend([dict(BASE, issues=[ISSUE]), READ, bad])
    other = dict(filename="label.py", patch="@@ -0,0 +1 @@\n+caption()")
    result = review(service, [FILE, other])
    assert len(calls) == 3 and result["issues"] == [ISSUE] and result["partial"]
    assert result["incomplete_files"] == [PATH] and "private-output" not in json.dumps(result)


def test_dismissal_requires_evidence_and_explicit_decision(service):
    _, _, replies = service
    replies.extend([dict(BASE, issues=[ISSUE]), READ,
                    dict(FINISH, dismissed=[dict(id=1, evidence=0, reason="被调函数会检查")])])
    result = review(service)
    assert not result["partial"] and not result["issues"] and "排除 1" in result["summary"]


@pytest.mark.parametrize("query", [
    dict(tool="read_file", path="../ledger.py", line=1), dict(tool="read_file", path="ledger.py", line=False),
    dict(tool="read_file", path="ledger.py", line=1, ref="main"),
    dict(tool="search_code", symbol="unseen"), dict(tool="search_code", symbol=".*"),
    dict(tool="shell", command="not-allowed"),
])
def test_untrusted_tools_never_access_other_sources(service, query):
    git, _, replies = service
    replies.extend([BASE, dict(action="query", queries=[query])])
    assert review(service)["partial"] and not git.reads


def test_filters_modes_paths_renames_and_sensitive_lines_before_sending_context(service):
    git, calls, replies = service
    files = [FILE, dict(filename="renamed.py", previous_filename=".env", patch=FILE["patch"])]
    git.entries.extend(dict(git.entries[0], sha="c"*40, path=f) for f in (
        "renamed.py", "vendor/b.py", "secrets.py", ".hidden/config.py", "auth.key", "folder/../out.py",
        "test.json", "node_modules/hidden.ts", "temp\\out.py", "build/release.py"))
    for mode, size in (("120000", 5), ("160000", 5), ("100644", 900000)):
        git.entries.append(dict(git.entries[0], sha="c"*40, path=f"x{mode}.py", mode=mode, size=size))
    git.text += "    api_key = 'dummy-private-value'\n"
    replies.extend([BASE, SEARCH, FINISH])
    result = review(service, files)
    assert result["incomplete_files"] == ["renamed.py"] and len(git.reads) == 1
    assert json.loads(calls[1][1]["content"])["files"] == ["ledger.py"]
    assert "dummy-private-value" not in json.dumps(calls)


def test_stop_on_duplicate_queries_and_usage_limit(service):
    git, calls, replies = service
    replies.extend([BASE, SEARCH, SEARCH])
    assert review(service)["partial"] and len(calls) == 3 and len(git.reads) == 1
    from app.review import agent
    from unittest.mock import patch
    with patch.object(agent, "MAX_TOKENS", 10):
        replies.extend([BASE, SEARCH])
        result = review(service)
        assert result["partial"] and result["tokens"] == 22 and len(calls) == 5


def test_unknown_check_can_be_verified_only_with_local_fix_evidence(service):
    git, _, replies = service
    delta = [dict(FILE, patch="@@ -1 +1 @@\n-return old(total)\n+"+LINE)]
    old = dict(ISSUE, id=5, snippet="return old(total)")
    unknown = dict(id=5, verdict="unknown", reason="需要查看实现")
    for local, expected in [(LINE, "fixed"), (PROOF["quote"], "unknown")]:
        replies.extend([dict(BASE, checks=[unknown]), READ,
                        dict(FINISH, checks=[dict(unknown, verdict="fixed", evidence=local)])])
        result = reviewer.review([FILE], [old], delta, context=CodeContext(git, HEAD, [FILE]))
        assert result["checks"][0]["verdict"] == expected
        assert result["partial"] == (expected == "unknown")


def test_superseded_before_tool_access_is_not_downgraded_to_partial(client, service):
    git, calls, replies = service
    post(client)

    def change_head():
        assert post(client, "new", "synchronize", "b").json()["status"] == "queued"
        return SEARCH

    replies.extend([BASE, change_head])
    pipeline.process(client.db, 1, git)
    with client.db() as s:
        assert s.get(Run, 1).status == "stale" and s.get(Run, 1).tokens == 22
        assert s.query(Issue).count() == 0
    assert len(calls) == 2 and not git.reads and not git.published


def test_tool_error_never_persists_partial_checkpoint_or_leaks_response(service):
    git, _, replies = service
    saved = []

    def failure(_):
        raise httpx.ConnectError("private-output")

    git.code_blob = failure
    replies.extend([dict(BASE, issues=[ISSUE]), READ])
    result = review(service, checkpoint=lambda *args: saved.append(args) if len(args) == 3 else None)
    assert result["partial"] and result["issues"] == [ISSUE] and not saved
    assert "private-output" not in json.dumps(result)


def test_second_changed_file_can_supply_independent_evidence(service):
    _, calls, replies = service
    other = dict(filename="ledger.py", patch="@@ -0,0 +1 @@\n+def refund(total):")
    # 跨文件关系可以发生在同一 PR 的两处改动中，分别核实，不能用自己的新增行自证。
    git = service[0]
    git.entries.append(dict(git.entries[0], sha="c"*40, path=PATH))
    git.code_blob = lambda sha: LINE if sha == "c"*40 else git.text
    proof = dict(target="ledger.py", path=PATH, line=1, quote=LINE, symbol="refund")
    replies.extend([BASE, SEARCH, dict(FINISH, evidence=[PROOF, proof], issues=[ISSUE])])
    result = review(service, [FILE, other])
    assert len(calls) == 3 and not result["partial"] and result["issues"] == [ISSUE]


def test_same_added_line_cannot_be_its_own_evidence(service):
    git, _, replies = service
    git.entries[0]["path"] = PATH
    git.text = LINE
    proof = dict(PROOF, path=PATH, quote=LINE)
    replies.extend([dict(BASE, issues=[ISSUE]), SEARCH, dict(FINISH, evidence=[proof])])
    result = review(service)
    assert result["partial"] and result["issues"] == [ISSUE]


def test_deep_run_shares_limits_and_reuses_sources_across_batches(service, monkeypatch):
    from app.review import agent
    git, calls, replies = service
    monkeypatch.setattr(reviewer, "MAX_CHARS", 155)
    monkeypatch.setattr(agent, "MAX_CALLS", 4)
    files = [dict(FILE, filename=name) for name in ("first.py", "second.py", "third.py")]
    for file in files[:2]:
        replies.extend([BASE, SEARCH, dict(FINISH, evidence=[dict(PROOF, target=file["filename"])])])
    replies.append(BASE)
    result = review(service, files)
    assert result["partial"] and result["incomplete_files"] == ["third.py"]
    assert len(calls) == 7 and git.trees == [HEAD] and len(git.reads) == 1
    assert "上限" in result["summary"]


def test_disabling_active_repository_stops_read_and_publication(client, service):
    from app.repositories import Repository
    git, calls, replies = service
    with client.db.begin() as s:
        s.add(Repository(name="team/repo", enabled=True, installation=7))
    post(client)

    def disable():
        with client.db.begin() as s:
            s.query(Repository).one().enabled = False
        return SEARCH

    replies.extend([BASE, disable])
    pipeline.process(client.db, 1, git)
    with client.db() as s:
        assert s.get(Run, 1).status == "stale"
    assert len(calls) == 2 and not git.reads and not git.published


def test_no_implicit_non_source_read_or_camel_case_risk_bypass(service):
    git, _, replies = service
    file = dict(FILE, patch="@@ -0,0 +1 @@\n+processPayment(total)")
    git.text = "def processPayment(total):\n    check(total)"
    proof = dict(PROOF, quote="def processPayment(total):", symbol="processPayment")
    replies.extend([BASE, READ, dict(FINISH, evidence=[proof])])
    assert not review(service, [file])["partial"] and len(git.reads) == 1


def test_author_metadata_is_not_authentication_logic(service):
    git, calls, replies = service
    file = dict(filename="authors.py", patch="@@ -0,0 +1 @@\n+return author.displayName")
    replies.append(BASE)
    assert not review(service, [file])["partial"]
    assert len(calls) == 1 and not git.trees


def test_successful_deep_checkpoint_skips_calls_but_requires_the_same_head(service):
    git, calls, replies = service
    saved = {}
    def checkpoint(position, key, result=None):
        if result is not None:
            saved[position, key] = result
        return saved.get((position, key))

    replies.extend([BASE, SEARCH, dict(FINISH, issues=[ISSUE])])
    first = review(service, checkpoint=checkpoint)
    resumed = review(service, checkpoint=checkpoint)
    assert resumed["issues"] == first["issues"] == [ISSUE]
    assert first["tokens"] == 33 and resumed["tokens"] == 0 and len(calls) == 3
    assert git.trees == [HEAD] and len(git.reads) == 1
    assert "check(total)" not in str(saved) and "def refund(total)" not in str(saved)
    second = "e"*40
    tree = git.entries
    git.code_tree = lambda head: git.trees.append(head) or tree
    replies.extend([BASE, READ, FINISH])
    changed = reviewer.review([FILE], [], None, context=CodeContext(git, second, [FILE]), checkpoint=checkpoint)
    assert not changed["issues"] and changed["tokens"] == 33
    assert git.trees == [HEAD, second] and len(git.reads) == 2


def test_context_cursor_rejects_hidden_line_and_bounds_blob_count(service, monkeypatch):
    from app.review import context
    git, _, replies = service
    monkeypatch.setattr(context, "MAX_READS", 1)
    git.entries.append(dict(git.entries[0], path="unused.py", sha="f"*40))
    git.text += "\n"*10 + "    refund(disabled)\n"
    replies.extend([BASE, SEARCH, dict(FINISH, evidence=[dict(PROOF, line=14, quote="refund(disabled)")])])
    assert review(service)["partial"] and git.reads == ["b"*40]
