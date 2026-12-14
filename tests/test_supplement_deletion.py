"""同一提交补审时，删除触发的深审仍需使用上次推送的证据。"""
import json

import pytest

from app import pipeline
from app.db import Issue, ReviewFragments, Run
from test_deep_review import BASE, FINISH, READ, service
from test_flow import AUTH, client, post


@pytest.mark.parametrize("reverted", [False, True])
def test_supplement_retries_deleted_login_until_verified(client, service, reverted):
    git, calls, replies = service
    path = "service.py"
    git.files = lambda: [dict(filename=path, patch="@@ -0,0 +1,2 @@\n+login()\n+run()")]
    # 整文件撤回时，只有遗留问题仍需复核。
    issue = dict(path=path, line=1, snippet="login()", rule="unexpected-login", type="bug",
                 title="重复登录", description="已有登录态", suggestion="删除重复调用", severity="medium")
    post(client)
    pipeline.process(client.db, 1, git, lambda *_: dict(BASE, issues=[issue] if reverted else [],
                                                      partial=False, tokens=0))

    git.head = "b"
    git.files = lambda: [] if reverted else [dict(filename=path, patch="@@ -0,0 +1 @@\n+run()")]
    change = "@@ -1,2 +0,0 @@\n-login()\n-run()" if reverted else "@@ -1,2 +1 @@\n-login()\n run()"
    def compare(base, head):
        assert (base, head) == ("a"*40, "b"*40)
        return [dict(filename=path, patch=change, status="removed" if reverted else "modified")]

    git.compare = compare
    assert post(client, "2", "synchronize", "b").json()["status"] == "queued"

    def tree(head):
        git.trees.append(head)
        if not available:
            raise RuntimeError("源码目录暂不可读")
        return git.entries

    git.code_tree = tree
    git.text = "def login():\n    pass"
    proof = dict(target=path, path="ledger.py", line=1, quote="def login():", symbol="login")
    fixed = dict(id=1, verdict="fixed", reason="已移除调用", evidence="login()")
    for ident, available in [(2, False), (3, False), (4, True)]:
        if ident > 2:
            assert client.post(f"/api/runs/{ident-1}/supplement", auth=AUTH).json()["status"] == "queued"
        calls.clear()
        replies.append(dict(BASE, checks=[fixed] if reverted else []))
        if available:
            replies.extend([READ, dict(FINISH, evidence=[proof])])
        pipeline.process(client.db, ident, git)
        with client.db() as s:
            run = s.get(Run, ident)
            assert run.status == ("completed" if available else "partial"), run.summary
            if not available:
                assert "login()" not in json.dumps(s.get(ReviewFragments, ident).completed)
            if reverted:
                assert s.get(Issue, 1).status == ("fixed" if available else "pending")
        assert git.trees == ["b"*40] * (ident-1)
        item, = json.loads(calls[0][1]["content"])
        if reverted:
            assert item["previous"][0]["change"]["removed"]
        else:
            assert item["removed_since"] == ["login()"]
    assert not replies


def test_supplement_retries_restored_left_line_after_file_leaves_pr(client, service):
    git, calls, replies = service
    path = "service.py"
    git.files = lambda: [dict(filename=path, patch="@@ -1 +0,0 @@\n-login()")]
    issue = dict(path=path, side="LEFT", line=1, snippet="login()", rule="login", type="bug",
                 title="缺少登录检查", description="未验证登录状态", suggestion="恢复登录检查", severity="high")
    post(client)
    pipeline.process(client.db, 1, git, lambda *_: dict(BASE, issues=[issue], partial=False, tokens=0))

    # 纯新增恢复了基线原文，完整 PR 已经没有该文件，复核只能依赖两次提交的比较。
    git.head = "b"
    git.files = lambda: []
    git.compare = lambda *_: [dict(filename=path, patch="@@ -0,0 +1 @@\n+login()")]
    git.code_tree = lambda head: git.entries
    assert post(client, "2", "synchronize", "b").json()["status"] == "queued"
    fixed = dict(id=1, verdict="fixed", reason="已恢复登录检查", evidence="login()")
    for ident in (2, 3):
        if ident == 3:
            assert client.post("/api/runs/2/supplement", auth=AUTH).status_code == 202
        calls.clear()
        replies.extend([dict(BASE, checks=[fixed]), RuntimeError("深审暂不可用")])
        pipeline.process(client.db, ident, git)
        with client.db() as s:
            assert s.get(Run, ident).status == "partial"
            assert s.get(Issue, 1).status == "pending"
        assert len(calls) == 2
        item, = json.loads(calls[0][1]["content"])
        assert item["previous"][0]["change"] == dict(removed=False, added=["login()"])


def test_retry_renamed_issue_uses_original_line_without_relocating_twice(client, service):
    git, calls, replies = service
    post(client)
    git.files = lambda: [dict(filename="old.py", patch="@@ -0,0 +1 @@\n+run()")]
    pipeline.process(client.db, 1, git, lambda *_: dict(BASE, partial=False, tokens=0))
    with client.db.begin() as s:
        s.add(Issue(id=1, pr_id=1, path="old.py", line=1, snippet="run()", title="风险", description="描述"))
    git.head = "b"
    git.files = lambda: [dict(filename="new.py", patch="@@ -0,0 +1,2 @@\n+guard()\n+run()")]
    change = dict(filename="new.py", previous_filename="old.py", status="renamed",
                  patch="@@ -1 +1,2 @@\n+guard()\n run()")
    git.compare = lambda *_: [change]
    git.code_tree = lambda head: []
    post(client, "2", "synchronize", "b")
    replies.extend([BASE, dict(BASE, checks=[dict(id=1, verdict="fixed", reason="已保护", evidence="guard()")])])
    pipeline.process(client.db, 2, git)
    assert client.post("/api/runs/2/supplement", auth=AUTH).status_code == 202
    pipeline.process(client.db, 3, git)
    assert json.loads(calls[-1][1]["content"])[0]["previous"][0]["line"] == 1
    with client.db() as s:
        assert s.get(Run, 3).status == "completed"
        issue = s.get(Issue, 1)
        assert (issue.path, issue.line, issue.status) == ("new.py", 2, "fixed")
