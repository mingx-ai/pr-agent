"""同一模型批次内只补审校验不完整的文件。"""
import json

import pytest

from app import reviewer

LINES = {"z.py": {8: "run()"}, "a.py": {1: "call()"}, "m.py": {}}
ISSUE = dict(path="z.py", line=8, snippet="run()", title="异常", description="异常未处理",
             suggestion="处理异常", rule="error", severity="high", type="bug")
CHECK = dict(id=1, verdict="fixed", reason="已修复", evidence="safe()")


def batch(monkeypatch, *, issues=(), checks=(), proofs=None, retry=False, **kwargs):
    replies = [dict(summary="完成", issues=issues, checks=checks)]
    if retry:
        replies.insert(0, {})

    def answer(*args):
        content = json.dumps(replies.pop(0))
        return dict(choices=[dict(message=dict(content=content))], usage={"total_tokens": 7})

    monkeypatch.setattr(reviewer, "_completion", answer)
    usage = []
    result = reviewer._review_batch("[]", [], None, usage.append, LINES, proofs or {}, "第 1/1 批", LINES, **kwargs)
    assert usage == ([7, 7] if retry else [7])
    return result


def test_invalid_items_only_mark_their_own_paths(monkeypatch):
    result = batch(monkeypatch, issues=[ISSUE, dict(ISSUE, snippet="wrong"), dict(ISSUE, line=False),
                                        dict(ISSUE, path="a.py", severity="bad")])
    assert result["partial"] and result["issues"] == [ISSUE]
    assert result["incomplete_files"] == ["a.py", "z.py"]
    assert "过滤 3 条" in result["summary"] and "wrong" not in result["summary"]


@pytest.mark.parametrize("bad", [None, {}, {"path": []}, {"path": "outside.py"}])
def test_unknown_issue_path_marks_entire_batch(monkeypatch, bad):
    result = batch(monkeypatch, issues=[bad, ISSUE])
    assert result["partial"] and result["issues"] == [ISSUE]
    assert result["incomplete_files"] == ["a.py", "m.py", "z.py"]


@pytest.mark.parametrize("bad", [False, True])
def test_retry_only_uses_successfully_parsed_response(monkeypatch, bad):
    item = dict(ISSUE, snippet="wrong") if bad else ISSUE
    result = batch(monkeypatch, issues=[item], retry=True)
    assert "重试成功" in result["summary"] and result["partial"] == bad
    assert result["incomplete_files"] == (["z.py"] if bad else [])


@pytest.mark.parametrize("checks,expected", [
    ([], "unknown"), ([dict(CHECK, reason="")], "unknown"), ([dict(CHECK, verdict="bad")], "unknown"),
    ([dict(CHECK, evidence="wrong")], "unknown"), ([CHECK, CHECK], "fixed"),
])
def test_bad_or_missing_check_uses_current_target_path(monkeypatch, checks, expected):
    # m.py 仅有历史复核，没有可评论行。其他文件中的有效结论仍保留。
    result = batch(monkeypatch, proofs={1: {"safe()"}, 2: {"safe()"}}, proof_paths={1: "m.py", 2: "a.py"},
                   checks=[dict(CHECK, id=2), *checks])
    assert result["partial"] and result["incomplete_files"] == ["m.py"]
    assert {c["id"]: c["verdict"] for c in result["checks"]} == {1: expected, 2: "fixed"}


@pytest.mark.parametrize("bad", [None, {}, dict(CHECK, id=True), dict(CHECK, id=3), dict(CHECK, id=[])])
def test_unknown_check_id_marks_entire_batch(monkeypatch, bad):
    result = batch(monkeypatch, proofs={1: {"safe()"}}, proof_paths={1: "a.py"}, checks=[CHECK, bad])
    assert result["partial"] and result["incomplete_files"] == ["a.py", "m.py", "z.py"]


@pytest.mark.parametrize("paths", [None, {}, {1: "outside.py"}])
def test_missing_or_unusable_proof_path_marks_entire_batch(monkeypatch, paths):
    result = batch(monkeypatch, proofs={1: {"safe()"}}, proof_paths=paths)
    assert result["partial"] and result["incomplete_files"] == ["a.py", "m.py", "z.py"]
