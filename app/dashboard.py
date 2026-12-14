"""看板仅加载当前页。统计在数据库完成，抽屉单独读取一个 PR 的历史。"""
from datetime import date, timedelta
from typing import Literal

from fastapi import HTTPException, Query, Request
from sqlalchemy import String, cast, func, literal, or_, select

from .db import Comment, Event, Issue, Pull, ReviewCoverage, Run, now
from .issue_code import require_public
from .run_state import current_run_id, current_runs

PAGE_SIZE = 12
ACTIVE = Issue.status.in_(("open", "pending"))
PR_COLUMNS = (Pull.id, Pull.repo, Pull.number, Pull.title, Pull.author, Pull.state,
              Pull.url, Pull.updated_at, Pull.head)


def _overview(s, scope, today):
    # 时间戳入库时统一为北京时间。按日期前缀分组，避免数据库时区影响午夜归属。
    start = date.fromisoformat(today) - timedelta(days=29)
    run_day = func.substr(Run.created_at, 1, 10)
    runs = {day: (count, prs) for day, count, prs in s.execute(
        select(run_day, func.count(), func.count(Run.pr_id.distinct())).join(Pull)
        .where(scope, Run.created_at >= start.isoformat()).group_by(run_day))}
    issue_day = func.substr(Issue.created_at, 1, 10)
    added = dict(s.execute(select(issue_day, func.count()).select_from(Issue).join(Pull)
                           .where(scope, Issue.created_at >= start.isoformat()).group_by(issue_day)).all())
    days = []
    for i in range(30):
        day = (start + timedelta(days=i)).isoformat()
        days.append(dict(date=day, runs=runs.get(day, (0, 0))[0], issues=added.get(day, 0)))
    # 待办、已修复和安全风险是历史存量，不能限定在趋势时间窗内。
    totals = select(Issue.severity, func.count().filter(ACTIVE),
                    func.count().filter(ACTIVE, Issue.type == "security"),
                    func.count().filter(Issue.status == "fixed")).join(Pull).where(scope).group_by(Issue.severity)
    levels, risks, fixed = {}, 0, 0
    for level, count, risk, done in s.execute(totals):
        levels[level] = count
        risks += risk
        fixed += done
    count, prs = runs.get(today, (0, 0))
    daily = dict(prs=prs, runs=count, added=added.get(today, 0), risks=risks)
    return dict(days=days, levels=levels, fixed=fixed, daily=daily)


def _search(q, *columns):
    # 与页面的子串匹配一致，文件名中的 % 和 _ 不作为 SQL 通配符。
    return or_(*(column.icontains(q, autoescape=True) for column in columns)) if q else True


def _page(s, query, page):
    total = s.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    # 修改问题状态后，原来的末页可能已清空。
    page = min(page, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    rows = s.execute(query.offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE)).mappings()
    return total, page, [dict(row) for row in rows]


def _counts(s, prs):
    if not prs:
        return
    query = select(Issue.pr_id, func.count(), func.count().filter(ACTIVE),
                   func.count().filter(Issue.status == "fixed")).where(
                       Issue.pr_id.in_([p["id"] for p in prs])).group_by(Issue.pr_id)
    counts = {i: dict(total=n, open=active, fixed=fixed) for i, n, active, fixed in s.execute(query)}
    for pr in prs:
        pr["counts"] = counts.get(pr["id"], dict(total=0, open=0, fixed=0))


def _issues(readonly):
    columns = [Issue.id, Issue.pr_id, Issue.title, Issue.severity, Issue.type, Issue.status,
               Issue.thread_resolved, Issue.created_at, Issue.updated_at, Pull.repo, Pull.number]
    if not readonly:
        columns.extend([Issue.path, Issue.line, Issue.side])
    return select(*columns).join(Pull).order_by(Issue.id.desc())


def _public_path_search(db, repo, q):
    # 未确认公开前，即使不返回路径，按路径筛选得到的条数也会泄露信息。
    # 访客仅在选定仓库后查询文件名，每次只校验一个仓库，并绑定校验过的安装。
    with db() as s:
        ident = s.scalar(select(Pull.id).where(func.lower(Pull.repo) == repo.lower())
                         .order_by(Pull.updated_at.desc()).limit(1))
    if not ident:
        return False
    try:
        pr, _ = require_public(db, ident)
    except HTTPException:
        return False
    return (Pull.repo == pr.repo) & (Pull.installation == pr.installation) & _search(q, Issue.path)


def register_dashboard(api, db, demo):
    @api.get("/dashboard/view")
    def view(request: Request, tab: Literal["home", "prs", "issues", "events"] = "home",
             page: int = Query(1, ge=1), repo: str = "", q: str = "", status: str = "",
             stage: str = "", severity: str = "", type: str = "", today: bool = False):
        readonly = request.state.readonly
        day, q = now()[:10], q.strip()
        scope = func.lower(Pull.repo) == repo.lower() if repo else True
        path_search = False
        if tab == "issues" and q:
            if not readonly:
                path_search = _search(q, Issue.path)
            elif repo:
                path_search = _public_path_search(db, repo, q)
        with db() as s:
            recent = (select(Event.id, Event.event, Event.action, Event.status, Event.created_at, Event.repo)
                      .order_by(Event.created_at.desc(), Event.id.desc()).limit(300).subquery())
            names = select(Pull.repo).union(select(recent.c.repo))
            data = dict(demo=demo, readonly=readonly, authenticated=request.state.authenticated, today=day,
                        repos=sorted(name for name in s.scalars(names) if name))
            if tab == "home":
                data["overview"] = _overview(s, scope, day)
                data["active"] = sum(data["overview"]["levels"].values())
            else:
                data["active"] = s.scalar(select(func.count()).select_from(Issue).join(Pull).where(scope, ACTIVE))
            number = literal("#") + cast(Pull.number, String)
            if tab in ("home", "prs"):
                query = select(*PR_COLUMNS).where(scope).order_by(Pull.updated_at.desc(), Pull.id.desc())
                if tab == "home":
                    data["prs"] = [dict(r) for r in s.execute(query.limit(6)).mappings()]
                else:
                    query = query.where(_search(q, Pull.title, Pull.repo, Pull.author, number))
                    if status:
                        query = query.where(Pull.state == status)
                    if stage:
                        # 指定审查状态时必须先筛选，再计算页数，不能只过滤当前页。
                        candidates = query.with_only_columns(Pull.id).order_by(None) if repo or status or q else None
                        current = current_runs(candidates)
                        query = (query.join(current, current.c.pr_id == Pull.id)
                                 .join(Run, Run.id == current.c.run_id).where(Run.status == stage)
                                 .add_columns(Run.status.label("stage")))
                    data["total"], data["page"], data["prs"] = _page(s, query, page)
                if data["prs"] and (tab == "home" or not stage):
                    # 不依赖审查状态的计数和分页无需聚合所有历史轮次。
                    current = current_runs([p["id"] for p in data["prs"]])
                    stages = dict(s.execute(select(current.c.pr_id, Run.status).select_from(current)
                                            .join(Run, Run.id == current.c.run_id)).all())
                    for pr in data["prs"]:
                        pr["stage"] = stages.get(pr["id"])
                _counts(s, data["prs"])
            elif tab == "issues":
                query = _issues(readonly).where(scope, or_(_search(q, Issue.title, Pull.repo, Pull.author, number),
                                                          path_search))
                if status:
                    query = query.where(ACTIVE if status == "active" else Issue.status == status)
                if severity:
                    query = query.where(Issue.severity == severity)
                if type:
                    query = query.where(Issue.type == type)
                if today:
                    query = query.where(Issue.created_at.startswith(day))
                data["total"], data["page"], data["issues"] = _page(s, query, page)
            else:
                c = recent.c
                search = [c.event, c.action, c.repo, c.status]
                if not readonly:
                    search.append(c.id)
                query = select(recent).where(_search(q, *search)).order_by(c.created_at.desc(), c.id.desc())
                if repo:
                    query = query.where(func.lower(c.repo) == repo.lower())
                data["total"], data["page"], data["events"] = _page(s, query, page)
                if readonly:
                    for i, row in enumerate(data["events"]):
                        row["id"] = f"已隐藏-{(data['page']-1)*PAGE_SIZE+i+1}"
            return data

    @api.get("/pulls/{pr_id}")
    def pull(pr_id: int, request: Request):
        readonly = request.state.readonly
        with db() as s:
            pr = s.get(Pull, pr_id)
            if not pr:
                raise HTTPException(404)
            info = {c.key: getattr(pr, c.key) for c in PR_COLUMNS}
            info["current_run_id"] = current_run_id(s, pr)
            comments = select(func.count()).select_from(Comment).where(Comment.issue_id == Issue.id)
            issues = _issues(readonly).add_columns(comments.scalar_subquery().label("comment_count"))
            columns = [Run.id, Run.pr_id, Run.head, Run.status, Run.created_at, Run.finished_at,
                       Run.duration, Run.mode, Run.tokens]
            runs = select(*columns).where(Run.pr_id == pr_id).order_by(Run.id.desc())
            if not readonly:
                runs = runs.outerjoin(ReviewCoverage, ReviewCoverage.run_id == Run.id).add_columns(
                    Run.summary, Run.error, Run.files, ReviewCoverage.incomplete_files)
            return dict(pr=info, runs=[dict(r) for r in s.execute(runs).mappings()],
                        issues=[dict(i) for i in s.execute(issues.where(Issue.pr_id == pr_id)).mappings()])
