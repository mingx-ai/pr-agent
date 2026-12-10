"""连续提交中分别验证审查范围和历史问题坐标的基线。"""
from unittest.mock import Mock

import pytest

from app import pipeline, reviewer
from app.activity import Activity
from app.db import Issue, Pull, Run, connect


@pytest.fixture
def history(tmp_path):
    db = connect("sqlite:///" + str(tmp_path / "history.db"))
    with db.begin() as s:
        s.add(Pull(id=1, repo="org/demo", number=1, state="open", head="c"))
        s.add(Run(id=1, pr_id=1, head="a", status="completed", publish_ids=[]))
        # 中间的 b 未保存分析结果，不能作为坐标基线，也不能跳过它引入的改动。
        s.add(Run(id=2, pr_id=1, head="b", status="stale"))
        s.add(Run(id=3, pr_id=1, head="c"))
        s.add(Issue(id=1, pr_id=1, path="a.py", line=8, snippet="call()", status="open"))
    git = Mock()
    git.pr.return_value = {"state":"open", "head":{"sha":"c"}}
    git.files.return_value = [dict(filename="a.py"), dict(filename="unchanged.py")]
    git.compare.return_value = [dict(filename="a.py", patch="@@ -1,0 +2 @@\n+guard()")]
    return db, git


@pytest.mark.parametrize("cause", ["stale", "failed", "partial", "retarget", "rules", "diverged"])
def test_pick_review_and_coordinate_baselines(history, monkeypatch, cause):
    db, git = history
    with db.begin() as s:
        if cause == "failed":
            s.get(Run, 2).status = "failed"
        if cause == "partial":
            row = s.get(Run, 2)
            row.status, row.partial, row.publish_ids = "partial", True, []
        if cause == "retarget":
            s.get(Run, 2).force_full = True
        if cause == "rules":
            s.add(Activity(id=1, rules=[{"id":1}]))
        if cause == "diverged":
            git.compare.return_value = None
    review = Mock(return_value=dict(issues=[], checks=[], summary="ok", tokens=0, partial=False))
    monkeypatch.setattr(reviewer, "review", review)
    pipeline.process(db, 3, git)
    git.compare.assert_called_once_with("b" if cause == "partial" else "a", "c")
    incremental = cause in ("stale", "failed")
    assert review.call_args.args[2] == (git.compare.return_value if incremental else None)
    if not incremental:
        assert review.call_args.kwargs["history_delta"] == git.compare.return_value
    with db() as s:
        run = s.get(Run, 3)
        assert run.status == "completed", run.error
        assert run.mode == ("incremental" if incremental else "full")
        assert run.files == (["a.py"] if incremental else ["a.py", "unchanged.py"])
        assert s.get(Issue, 1).line == (8 if cause == "diverged" else 9)


def test_push_stops_following_batches(history, monkeypatch):
    db, git = history
    calls = []
    def review(*args, progress, **kwargs):
        progress(0, 2, ["a.py"])
        calls.append(1)
        with db.begin() as s:
            s.get(Pull, 1).head = "d"
        progress(1, 2, ["b.py"])
        calls.append(2)
    monkeypatch.setattr(reviewer, "review", review)
    pipeline.process(db, 3, git)
    assert calls == [1]
    with db() as s:
        assert s.get(Run, 3).status == "stale"
        assert s.get(Pull, 1).head == "d"
    git.summary.assert_not_called()


def test_newer_webhook_during_remote_read_wins(history):
    db, git = history
    # 本地先收到了乱序投递，读取远端时又收到真正的新版本，旧任务无权回写。
    with db.begin() as s:
        s.get(Pull, 1).head = "b"
    def new_commit():
        with db.begin() as s:
            s.get(Pull, 1).head = "d"
        return {"state":"open", "head":{"sha":"c"}}
    git.pr.side_effect = new_commit
    pipeline.process(db, 3, git)
    git.files.assert_not_called()
    with db() as s:
        assert s.get(Pull, 1).head == "d"
        assert s.get(Run, 3).status == "stale"


def test_history_query_only_returns_latest_saved_baseline(history, monkeypatch):
    from sqlalchemy import JSON, event, null

    db, git = history
    with db.begin() as s:
        s.get(Run, 1).force_full = True  # 基线本身的改目标事件已处理。
        s.add_all(Run(id=i, pr_id=1, head="skipped", status="stale",
                      publish_ids=JSON.NULL if i % 2 else null()) for i in range(4, 100))
        s.add(Run(id=100, pr_id=1, head="c"))
    queries = []

    @event.listens_for(db.kw["bind"], "before_cursor_execute")
    def record(conn, cursor, statement, parameters, context, executemany):
        if "ORDER BY review_runs.id DESC" in statement:
            queries.append(statement)

    review = Mock(return_value=dict(issues=[], checks=[], summary="ok", tokens=0, partial=False))
    monkeypatch.setattr(reviewer, "review", review)
    pipeline.process(db, 100, git)
    git.compare.assert_called_once_with("a", "c")
    assert review.call_args.args[2] == git.compare.return_value
    assert len(queries) == 1
    assert "LIMIT" in queries[0]
    assert "publish_ids" not in queries[0].split("FROM")[0]
