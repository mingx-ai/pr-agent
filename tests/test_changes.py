"""以真实补丁形状验证新增行坐标与跨提交修复证据。"""
import json

import pytest

from app import pipeline, reviewer
from app.review import diff
from app.db import Issue, Pull, Run, connect

OLD = dict(id=4, path="calc.py", line=8, snippet="divide()", title="除零", description="分母为零")
FIX = dict(id=4, verdict="fixed", evidence="guard()", reason="新增保护")
FILE = dict(filename="calc.py", patch="@@ -0,0 +8,2 @@\n+guard()\n+divide()")


@pytest.fixture
def sent(monkeypatch):
    items = []
    def reply(messages, *args):
        batch = json.loads(messages[1]["content"])
        items.extend(batch)
        checks = [FIX] if any(i["previous"] for i in batch) else []
        content = json.dumps(dict(issues=[], checks=checks, summary="ok"))
        return dict(choices=[dict(message=dict(content=content))])
    monkeypatch.setattr(reviewer, "_completion", reply)
    return items


def test_numbering_uses_current_pr_intersection(sent):
    delta = dict(FILE, patch="@@ -1 +1 @@\n-base\n+restored\n@@ -7 +7,2 @@\n keep\n+guard()")
    reviewer.review([FILE], [], [delta])
    assert sent[0]["reportable"] == [8]
    assert "+[8] guard()" in sent[0]["patch"] and "+restored" in sent[0]["patch"]


def test_full_review_can_verify_fix_against_last_head(sent):
    delta = dict(FILE, patch="@@ -8 +8,2 @@\n+guard()\n divide()")
    result = reviewer.review([FILE], [OLD], None, history_delta=[delta])
    assert result["checks"][0]["verdict"] == "fixed"
    assert sent[0]["previous"][0]["id"] == 4
    assert sent[0]["reportable"] == [8, 9]


def test_full_review_reverted_file_has_no_comment_target(sent):
    delta = dict(FILE, patch="@@ -8 +8 @@\n-divide()\n+guard()")
    result = reviewer.review([], [OLD], None, history_delta=[delta])
    assert result["checks"][0]["verdict"] == "fixed"
    assert not sent[0]["reportable"] and "+[8]" not in sent[0]["patch"]


def test_unrelated_edit_keeps_prior_status(sent):
    delta = dict(FILE, patch="@@ -20 +20 @@\n-x\n+y")
    result = reviewer.review([delta], [OLD], [delta])
    assert sent[0]["previous"] == [] and not result["checks"]


def test_wrong_edit_in_same_hunk_cannot_close_issue(sent):
    delta = dict(FILE, patch="@@ -8,3 +8,3 @@\n-divide()\n+still_risky()\n keep\n-old\n+guard()")
    result = reviewer.review([delta], [OLD], [delta])
    assert result["checks"][0]["verdict"] == "unknown"


def test_move_relocates_line_without_marking_fixed(sent):
    delta = dict(FILE, patch="@@ -8 +7,0 @@\n-divide()\n@@ -15,0 +15 @@\n+divide()")
    assert reviewer.relocate([delta], OLD) == ("calc.py", 15)
    assert reviewer.review([delta], [OLD], [delta])["checks"][0]["verdict"] == "unknown"


def test_reconcile_parses_renamed_file_once_for_all_issues(monkeypatch):
    db = connect("sqlite://")
    calls = []
    parse = diff._parse

    def counted(file):
        calls.append(file["filename"])
        return parse(file)

    monkeypatch.setattr(diff, "_parse", counted)
    renamed = dict(filename="new.py", previous_filename="calc.py", status="renamed",
                   patch="@@ -8 +8,2 @@\n+guard()\n divide()")
    with db.begin() as s:
        run = Run(id=1, pr_id=1, head="b")
        s.add_all([Pull(id=1, repo="org/demo", number=1), run])
        issues = [Issue(pr_id=1, path="calc.py", line=n, snippet="divide()", status=status)
                  for n, status in [(3, "fixed"), (8, "open"), (20, "pending")]]
        s.add_all(issues)
        result = dict(issues=[], checks=[], summary="ok", partial=False)
        s.flush()
        pipeline.reconcile(s, run, result, [renamed, dict(FILE, status="added")],
                           {i.id: i.updated_at for i in issues})
        assert [(i.path, i.line) for i in issues] == [("new.py", 3), ("new.py", 9), ("new.py", 21)]
        assert calls == ["new.py"]


def test_oversized_file_preserves_complete_hunks(sent, monkeypatch):
    # 带行号后超过单批预算时，两段独立变更仍应各自保留正确的新侧位置。
    monkeypatch.setattr(reviewer, "MAX_CHARS", 180)
    patch = "@@ -1 +1 @@\n-a\n+" + "x"*68 + "\n@@ -99 +99 @@\n-b\n+" + "y"*68
    result = reviewer.review([dict(FILE, patch=patch)], [], None)
    assert not result["partial"]
    assert [item["reportable"] for item in sent] == [[1], [99]]


def test_move_to_another_file_cannot_be_verified_as_deletion(sent, monkeypatch):
    monkeypatch.setitem(FIX, "evidence", "divide()")
    delta = [dict(FILE, patch="@@ -8 +7,0 @@\n-divide()"),
             dict(filename="moved.py", patch="@@ -0,0 +1 @@\n+divide()")]
    result = reviewer.review(delta, [OLD], delta)
    assert result["checks"][0]["verdict"] == "unknown"


def test_duplicate_text_in_separate_batches_never_guesses_line(monkeypatch):
    monkeypatch.setattr(reviewer, "MAX_CHARS", 180)
    text = "x"*60
    def answer(*args):
        issue = dict(path="a.py", line=5, snippet=text, title="风险", description="描述",
                     suggestion="建议", rule="example", severity="high", type="bug")
        result = dict(issues=[issue], checks=[], summary="ok")
        return dict(choices=[dict(message=dict(content=json.dumps(result)))])
    monkeypatch.setattr(reviewer, "_completion", answer)
    patch = f"@@ -1 +1 @@\n-a\n+{text}\n@@ -99 +99 @@\n-b\n+{text}"
    result = reviewer.review([dict(filename="a.py", patch=patch)], [], None)
    assert result["partial"] and not result["issues"]


def test_large_added_file_preserves_every_new_line(sent, monkeypatch):
    monkeypatch.setattr(reviewer, "MAX_CHARS", 200)
    patch = "@@ -0,0 +1,12 @@\n" + "\n".join(f"+print({i})" for i in range(12))
    result = reviewer.review([dict(FILE, patch=patch)], [], None)
    assert not result["partial"]
    assert [n for item in sent for n in item["reportable"]] == list(range(1, 13))


def test_resume_revalidates_cross_file_evidence(sent, monkeypatch):
    # 断点所属批次本身未变，但另一个文件的新增行使纯删除证据失效。
    monkeypatch.setitem(FIX, "evidence", "divide()")
    cache = {}
    def checkpoint(position, fingerprint, result=None):
        if result is None:
            return cache.get(fingerprint)
        cache[fingerprint] = result
    delta = [dict(FILE, patch="@@ -8 +7,0 @@\n-divide()")]
    assert reviewer.review([], [OLD], delta, checkpoint=checkpoint)["checks"][0]["verdict"] == "fixed"
    delta.append(dict(filename="b.py", patch="@@ -0,0 +1 @@\n+divide()"))
    assert reviewer.review([], [OLD], delta, checkpoint=checkpoint)["checks"][0]["verdict"] == "unknown"


def test_large_mixed_hunk_splits_between_edits(sent, monkeypatch):
    monkeypatch.setattr(reviewer, "MAX_CHARS", 210)
    patch = "@@ -5,3 +5,3 @@\n-a\n+" + "x"*75 + "\n keep\n-b\n+" + "y"*75
    result = reviewer.review([dict(FILE, patch=patch)], [], None)
    assert not result["partial"]
    assert [item["reportable"] for item in sent] == [[5], [7]]
    assert [item["deleted"] for item in sent] == [[5], [7]]
    assert "-[5] a" in sent[0]["patch"] and "-[7] b" in sent[1]["patch"]


def test_correction_visible_without_copying_code_into_summary(monkeypatch):
    def answer(*args):
        issue = dict(path="calc.py", line=100, snippet="guard()", title="边界", description="风险",
                     suggestion="建议", rule="guard", severity="high", type="bug")
        return dict(choices=[dict(message=dict(content=json.dumps(dict(issues=[issue], checks=[], summary="ok"))))])
    monkeypatch.setattr(reviewer, "_completion", answer)
    result = reviewer.review([FILE], [], None)
    assert result["issues"][0]["line"] == 8 and not result["partial"]
    assert "纠正 1 条" in result["summary"] and "guard()" not in result["summary"]


@pytest.mark.parametrize("middle_size, expected", [(60, [1, 2, 3]), (500, [1, 3])])
def test_large_history_keeps_each_reviewable_issue(monkeypatch, middle_size, expected):
    monkeypatch.setattr(reviewer, "MAX_CHARS", 300)
    previous = [dict(OLD, id=i, description="x" * size) for i, size in enumerate([60, middle_size, 60], 1)]
    delta = dict(FILE, patch="@@ -8 +8 @@\n-divide()\n+guard()")

    def reply(messages, *args):
        body = messages[1]["content"]
        assert len(body) <= reviewer.MAX_CHARS
        checks = [dict(FIX, id=p["id"]) for item in json.loads(body) for p in item["previous"]]
        content = json.dumps(dict(issues=[], checks=checks, summary="ok"))
        return dict(choices=[dict(message=dict(content=content))])

    monkeypatch.setattr(reviewer, "_completion", reply)
    result = reviewer.review([delta], previous, [delta])
    assert [(c["id"], c["verdict"]) for c in result["checks"]] == [(i, "fixed") for i in expected]
    assert result["partial"] == (len(expected) < len(previous))


@pytest.mark.parametrize("limit, expected", [(3, ["a.py", "b.py", "c.py"]), (1, ["a.py", "c.py"])])
def test_batch_limit_keeps_later_files_that_fit(monkeypatch, limit, expected):
    # a 和 c 可同批，b 单独能放下，但无法与其他文件同批。
    monkeypatch.setattr(reviewer, "MAX_CHARS", 230)
    monkeypatch.setattr(reviewer, "MAX_BATCHES", limit)
    files = [dict(filename=name, patch="@@ -0,0 +1 @@\n+" + "x" * size)
             for name, size in [("a.py", 10), ("b.py", 100), ("c.py", 10)]]
    batches = []

    def reply(messages, *args):
        body = messages[1]["content"]
        assert len(body) <= reviewer.MAX_CHARS
        batches.append([item["path"] for item in json.loads(body)])
        content = json.dumps(dict(issues=[], checks=[], summary="ok"))
        return dict(choices=[dict(message=dict(content=content))])

    monkeypatch.setattr(reviewer, "_completion", reply)
    result = reviewer.review(files, [], None)
    assert [path for batch in batches for path in batch] == expected
    assert len(batches) == limit
    assert result["partial"] == (len(expected) < len(files))
