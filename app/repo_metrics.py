"""按仓库汇总所有已入库 PR 的审查与问题状态。"""
from sqlalchemy import func, select

from .db import Issue, Pull, Run

# 新授权但尚无 PR 的仓库也需要展示统一的零值。
EMPTY = dict(prs=0, runs=0, completed=0, partial=0, failed=0, issues=0,
             unresolved=0, fixed=0, dismissed=0, risks=0, tokens=0)


def metrics(s, names=None) -> dict[str, dict[str, int]]:
    repo = func.lower(Pull.repo)
    scope = repo.in_(names) if names is not None else True
    prs = select(Pull.id).where(scope)
    # 两组明细都先归到每个 PR 一行，避免轮次和问题相乘。
    # 失败和过期的任务也可能产生用量，因此仅对各终态计数加过滤。
    runs = select(
        Run.pr_id, func.count().label("runs"), func.sum(Run.tokens).label("tokens"),
        func.count().filter(Run.status == "completed").label("completed"),
        func.count().filter(Run.status == "partial").label("partial"),
        func.count().filter(Run.status == "failed").label("failed"),
    ).where(Run.pr_id.in_(prs) if names is not None else True).group_by(Run.pr_id).subquery()

    # GitHub 的线程关闭标志独立于处理结论，待复核问题仍计入待办。
    pending = Issue.status.in_(("open", "pending"))
    issues = select(
        Issue.pr_id, func.count().label("issues"),
        func.count().filter(pending).label("unresolved"),
        func.count().filter(Issue.status == "fixed").label("fixed"),
        func.count().filter(Issue.status == "dismissed").label("dismissed"),
        func.count().filter(pending, Issue.type == "security").label("risks"),
    ).where(Issue.pr_id.in_(prs) if names is not None else True).group_by(Issue.pr_id).subquery()

    # 左连接保留无审查记录的草稿。与 GitHub 仓库名匹配时忽略大小写。
    totals = [func.sum(col).label(col.key) for group in (runs, issues)
              for col in group.c if col.key != "pr_id"]
    query = (select(repo.label("repo"), func.count().label("prs"), *totals).select_from(Pull)
             .outerjoin(runs, runs.c.pr_id == Pull.id)
             .outerjoin(issues, issues.c.pr_id == Pull.id).where(scope).group_by(repo))
    # PostgreSQL 对 bigint 求和返回 Decimal；没有匹配明细时 SUM 返回 NULL。
    return {row["repo"]: {key: int(row[key] or 0) for key in EMPTY}
            for row in s.execute(query).mappings()}
