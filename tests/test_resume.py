"""整轮重试只能复用输入未变且通过校验的批次。"""
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import main, pipeline, reviewer
from app.db import Issue, Pull, ReviewBatch, Run, connect


@pytest.mark.parametrize("bad,expected,missing", [
    ({"b"}, "abbcd", ["a.py", "b.py"]),
    ({"b", "c"}, "abbcc", ["a.py", "b.py", "c.py", "d.py"]),
    ({"a", "b"}, "aabb", None),
    ({"a"}, "aabcd", ["a.py"]),
])
def test_broken_json_isolates_batches_and_counts_every_call(monkeypatch, bad, expected, missing):
    monkeypatch.setattr(reviewer, "MAX_CHARS", 155)
    files = [dict(filename=f"{c}.py", patch="@@ -0,0 +1 @@\n+call()") for c in "abcd"]
    calls, usage, saved = [], [], []

    def complete(messages, *args):
        item, = json.loads(messages[1]["content"])
        c = item["path"][0]
        calls.append(c)
        issue = dict(path=item["path"], line=1, snippet="call()", title="检查参数", description="描述",
                     suggestion="建议", rule="input", severity="medium", type="bug")
        # 第一批的合法发现没有完整断点，其他批的坏 JSON 不应使其丢失。
        issues = [issue, dict(issue, line=False)] if c == "a" else [issue]
        content = "private-output" if c in bad else json.dumps(dict(summary="ok", issues=issues, checks=[]))
        return dict(choices=[dict(message=dict(content=content))], usage=dict(total_tokens=11))

    monkeypatch.setattr(reviewer, "_completion", complete)
    def run():
        return reviewer.review(files, [], None, usage=usage.append,
                               checkpoint=lambda *args: saved.append(args[0]) if len(args) == 3 else None)
    if missing is None:
        with pytest.raises(reviewer.BatchError, match="JSON"):
            run()
        assert not saved
    else:
        result = run()
        assert result["partial"] and result["incomplete_files"] == missing
        assert [i["path"] for i in result["issues"]] == [c+".py" for c in expected if c not in bad]
        assert saved == [i for i,c in enumerate("abcd") if c+".py" not in missing]
        assert "private-output" not in json.dumps(result) and "JSON" in result["summary"]
        assert result["tokens"] == sum(usage)
    assert "".join(calls) == expected and usage == [11]*len(expected)


@pytest.mark.parametrize("retry_code, expected_calls, expected_tokens", [
    ("return a / b", ["b.py"], 44),
    ("return c / d", ["a.py", "b.py"], 55),
])
def test_resume_after_invalid_batch(tmp_path, monkeypatch, retry_code, expected_calls, expected_tokens):
    url = "sqlite:///" + str(tmp_path / "resume.db")
    db = connect(url)
    with db.begin() as s:
        s.add(Pull(id=1, repo="org/demo", number=1, state="open", head="abc"))
        s.add(Run(id=1, pr_id=1, head="abc"))
    monkeypatch.setenv("ADMIN_PASSWORD", "test")
    api = TestClient(main.create_app(db))
    # 一个文件能完整放下，两个文件必须拆成两批。
    monkeypatch.setattr(reviewer, "MAX_CHARS", 155)
    git = Mock(bot="review[bot]", code_tree=None)
    git.pr.return_value = {"state":"open", "head":{"sha":"abc"}}
    git.files.return_value = [dict(filename=name, patch="@@ -0,0 +1 @@\n+return a / b")
                              for name in ("a.py", "b.py")]
    git.publish.side_effect = lambda head, rows: {
        row["id"]: dict(id=99, html_url="https://example.invalid/comment", body="风险") for row in rows}
    calls = []

    def completion(messages, config, timeout, truncated=False):
        item, = json.loads(next(m["content"] for m in messages if m["role"] == "user"))
        path = item["path"]
        calls.append(path)
        result = dict(summary=path, issues=[], checks=[])
        if path == "a.py":
            result["issues"].append(dict(path=path, line=1, snippet=item["patch"].split("\n+[1] ")[1],
                title="除零", description="分母可能为零", suggestion="检查分母",
                type="bug", severity="high", rule="division"))
        elif calls.count(path) <= 2:
            # 合法 JSON 但结构错误，正文中的标记不能进入面向用户的失败提示。
            result = dict(summary="private-output", issues="invalid", checks=[])
        choice = dict(finish_reason="stop", message={"content":json.dumps(result)})
        return dict(choices=[choice], usage={"total_tokens":11})

    monkeypatch.setattr(reviewer, "_completion", completion)
    pipeline.process(db, 1, git=git)
    assert calls == ["a.py", "b.py", "b.py"]
    with db() as s:
        run = s.get(Run, 1)
        assert run.status == "failed" and "2/2" in run.error and "private-output" not in run.error
        assert run.tokens == 33 and run.publish_ids is None
        assert not s.query(Issue).count()
        assert s.query(ReviewBatch).count() == 1
    git.publish.assert_not_called()
    git.summary.assert_not_called()

    # 相同提交也可能因目标分支更新而改变差异；旧行证据不能用于新补丁。
    git.files.return_value[0]["patch"] = f"@@ -0,0 +1 @@\n+{retry_code}"
    assert api.post("/api/runs/1/retry", auth=("admin", "test")).is_success
    db = connect(url)
    pipeline.process(db, 1, git=git)
    assert calls[3:] == expected_calls
    with db() as s:
        run = s.get(Run, 1)
        assert run.status == "completed", run.error
        assert run.tokens == expected_tokens
        assert not s.query(ReviewBatch).count()
        assert run.summary == "a.py\nb.py"
        issue = s.query(Issue).one()
        assert issue.snippet == retry_code
        assert issue.comment_id == 99
    git.publish.assert_called_once()
    git.summary.assert_called_once()


def test_stale_run_discards_checkpoints(tmp_path):
    # 领取重试时 PR 已关闭，本轮无法再次恢复。
    db = connect("sqlite:///" + str(tmp_path / "closed.db"))
    with db.begin() as s:
        s.add(Pull(id=1, repo="org/demo", number=1, state="closed", head="abc"))
        s.add(Run(id=1, pr_id=1, head="abc"))
        s.add(ReviewBatch(run_id=1, position=0, fingerprint="old", result={}))
    pipeline.process(db, 1)
    with db() as s:
        assert s.get(Run, 1).status == "stale"
        assert not s.query(ReviewBatch).count()
