"""验证仓库统计的分组边界及多轮审查下的计数口径。"""
from app.db import Issue, Pull, Run, connect
from app.repo_metrics import EMPTY, metrics


def test_metrics_do_not_multiply_runs_by_issues():
    db = connect("sqlite://")
    with db.begin() as s:
        # 同一个 PR 有多轮执行和多个问题，直接连接三张表会放大计数。
        first = Pull(repo="Team/Api", number=1)
        second = Pull(repo="team/api", number=2)
        # 另一仓库的 PR 编号相同，但历史和用量必须独立。
        other = Pull(repo="team/ui", number=1)
        s.add_all([first, second, other])
        s.flush()
        for status, tokens in [("completed", 100), ("partial", 100), ("failed", 42), ("stale", 5)]:
            # 相同 Token 数的两次请求都计费，失败或过期也可能已经使用模型。
            s.add(Run(pr_id=first.id, status=status, tokens=tokens))
        s.add(Run(pr_id=second.id, status="queued"))
        s.add(Run(pr_id=other.id, status="running", tokens=7))
        for status in ("open", "pending", "accepted", "dismissed", "fixed"):
            # 即使讨论已关闭，仍以问题处理状态决定是否计入风险。
            s.add(Issue(pr_id=first.id, status=status, type="security", thread_resolved=True))
        s.add(Issue(pr_id=second.id, status="open", type="bug"))
        assert metrics(s) == {
            "team/api": dict(prs=2, runs=5, completed=1, partial=1, failed=1, tokens=247,
                             issues=6, unresolved=3, fixed=1, dismissed=1, risks=2),
            "team/ui": dict(EMPTY, prs=1, runs=1, tokens=7),
        }


def test_pr_without_review_history():
    db = connect("sqlite://")
    with db.begin() as s:
        # 尚未接到任何 PR 的授权仓库由调用方使用 EMPTY 补零。
        assert metrics(s) == {}
        assert all(value == 0 for value in EMPTY.values())
        # 草稿尚未排队，仍要显示 PR 总数。
        s.add(Pull(repo="Org/Docs", number=1, state="draft"))
        assert metrics(s) == {"org/docs": dict(EMPTY, prs=1)}
