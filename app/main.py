"""HTTP 入口。Webhook 单独验签，可选公开只读看板，管理操作统一鉴权。"""
import hmac
import json
import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPBasic
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from . import sessions
from .dashboard import register_dashboard
from .db import Comment, Event, History, Issue, Pull, ReviewCoverage, Run, connect, fields, now
from .hooks import receive
from .issue_code import issue_code, require_public
from .repositories import lookup, permits, register_repositories, synchronize
from .settings import allowed, register_settings, stored
from .rules import register_rules
from .activity import register_activity
from .run_state import current_run_id


# 明确列出允许匿名浏览的路由。以后增加的接口默认保留管理员认证。
PUBLIC_READS = {"/api/dashboard", "/api/agent", "/api/repositories", "/api/rules",
                "/api/runs/{run_id}/rules", "/api/issues/{issue_id}", "/api/issues/{issue_id}/code",
                "/api/pulls/{pr_id}/issue-locations", "/api/dashboard/view", "/api/pulls/{pr_id}"}


def visitor_row(row, index):
    # 访客可查看 PR、问题状态及汇总。仅挑选展示字段，避免新增数据库列自动公开。
    def pick(*names):
        return {name:getattr(row, name) for name in names}

    hidden = "登录后查看"
    if isinstance(row, Pull):
        return pick("id", "repo", "number", "title", "author", "state", "url", "updated_at", "head")
    if isinstance(row, Run):
        return dict(pick("id", "pr_id", "head", "status", "created_at", "finished_at", "duration",
                         "mode", "tokens", "partial"), summary="", error="", files=[])
    if isinstance(row, Issue):
        # 模型生成的描述、修复建议和验证信息可能复述源代码。
        return dict(pick("id", "pr_id", "title", "severity", "type", "status", "thread_resolved",
                         "created_at", "updated_at"), path=hidden, line=0, description=hidden,
                    suggestion="", verification="", comment_url="")
    if isinstance(row, History):
        return dict(pick("id", "issue_id", "status", "created_at"), reason="")
    if isinstance(row, Comment):
        return dict(pick("id", "issue_id", "created_at"), author="评论", body=hidden, url="")
    if isinstance(row, Event):
        return dict(pick("event", "action", "status", "created_at", "repo"), id=f"已隐藏-{index+1}")
    raise TypeError("未定义的访客数据类型")


def request_sync(db):
    # 本地未配置队列时仍支持单进程。正式部署中，API 只发出不含仓库数据的调度信号。
    if not os.getenv("REDIS_URL"):
        return synchronize(db, automatic=True)
    from kombu.exceptions import OperationalError
    from .worker import sync_repositories

    try:
        sync_repositories.apply_async(expires=60, retry=False)
    except OperationalError:
        # 投递记录与待同步标记已提交。队列恢复后由每分钟的检查补拉。
        pass


class Decision(BaseModel):
    # 由请求模型限定后台可选状态，拼写错误会在进入数据库事务前被拒绝。
    status: Literal["open", "pending", "fixed", "accepted", "dismissed"]
    updated_at: str
    reason: str = Field(default="", max_length=500)


def create_app(db=None, *, demo=False):
    # 传入会话工厂后，演示页面和测试可以使用独立数据库。
    db = db or connect()
    # 仅指定部署启用访客模式，其他环境继续要求整站登录。
    public = not demo and os.getenv("PUBLIC_DASHBOARD") == "true"
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    # 健康检查只确认 HTTP 服务能响应，不访问数据库或 GitHub。
    @app.get("/health")
    def health():
        return {"ok": True}

    # 202 表示事件已受理，审查结果仍需等待后台任务完成。
    @app.post("/webhook", status_code=202)
    async def webhook(request: Request, background: BackgroundTasks):
        # 只在事件循环读取原始报文。同步查配置、等待 PR 锁及提交事务都放到同一工作线程。
        raw = await request.body()
        return await run_in_threadpool(handle_webhook, raw, request.headers, background)

    def handle_webhook(raw, headers, background):
        # 同一次投递使用相同版本的签名密钥和仓库范围。
        config = None if demo else stored(db)
        secret = config["webhook_secret"] if config else os.getenv("WEBHOOK_SECRET")
        # 未配置密钥时拒收事件，避免空密钥被当成可用的签名凭据。
        if not secret or demo:
            raise HTTPException(503, "未启用 GitHub 接入")
        # 签名覆盖原始字节。请求解析和入库在校验之后才执行。
        # 即使 JSON 含义相同，重新序列化也可能改变空格或字段顺序。
        expected = "sha256=" + hmac.new(secret.encode(), raw, "sha256").hexdigest()
        # 使用专用比较函数，避免普通字符串比较在首个不同字节处提前返回。
        if not hmac.compare_digest(expected.encode(), headers.get("x-hub-signature-256", "").encode()):
            raise HTTPException(401, "签名无效")
        # 投递 ID 用于识别重发，事件类型决定按哪一种消息格式解析。
        delivery = headers.get("x-github-delivery")
        event = headers.get("x-github-event")
        if not delivery or not event:
            raise HTTPException(400, "缺少投递标识")
        try:
            # 退出上下文时统一提交；字段解析失败会同时撤销投递记录和任务。
            payload = json.loads(raw)
            # 授权变更属于整个安装，没有单个仓库名。各仓库的审查仍受允许列表约束。
            if event != "installation_repositories" and not allowed(config, payload.get("repository", {}).get("full_name", "")):
                return {"status": "ignored"}
            with db.begin() as s:
                status = receive(s, delivery, event, payload)
            # 先提交投递记录并返回 202，再通知同步任务。
            if status == "sync_requested":
                background.add_task(request_sync, db)
            return {"status": status}
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            # 仅返回错误类别，避免把含私有仓库内容的原始消息回显给请求方。
            raise HTTPException(400, "事件字段无效") from exc

    sessions.register_sessions(app, db, demo)

    def admin(request: Request, response: Response, auth=Depends(HTTPBasic(auto_error=False))):
        # 使用反向代理提供 HTTPS。禁止浏览器跨站携带缓存的 Basic 凭据修改数据。
        # 看板含私有仓库信息，禁止浏览器和中间代理保存响应副本。
        response.headers["Cache-Control"] = "no-store"
        # 同站的另一个子域也可能由他人控制，因此写请求同样检查 same-site。
        if request.method != "GET" and request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
            raise HTTPException(403)
        # 演示模式允许免登录查看和修改样例数据，部署时应与真实数据隔离。
        route = request.scope["route"].path
        settings = route.startswith("/api/settings")
        request.state.readonly = False
        request.state.authenticated = sessions.authenticated(db, request, response, demo)
        if request.state.authenticated:
            return
        # 已登录的标签页不能在会话失效后静默退回访客数据或浏览器缓存的 Basic 身份。
        if request.headers.get("x-portal-session") == "required":
            raise HTTPException(401, "登录已失效，请重新登录")
        if public and request.method == "GET" and route in PUBLIC_READS and not auth:
            request.state.readonly = True
            return
        if demo and not settings:
            return
        password = sessions.password(demo)
        # 没有配置后台密码时也拒绝登录，不提供可猜测的默认密码。
        if not password or not auth or auth.username != "admin" or not hmac.compare_digest(
                password.encode(), auth.password.encode()):
            # 配置页提供独立登录表单，避免浏览器弹窗覆盖登录错误。
            if settings or public:
                raise HTTPException(401, "管理员账号或密码错误")
            # 浏览器根据认证挑战弹出登录框，后续请求会自动带上凭据。
            raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="PR Agent"'})

    # 在路由组统一挂载认证检查，使看板查询和人工操作使用同一权限边界。
    api = APIRouter(prefix="/api", dependencies=[Depends(admin)])

    @api.get("/dashboard")
    def dashboard(request: Request, compact: bool = False):
        # 返回历史轮次供前端按日期去重。内部字段与原始代码证据不下发。
        with db() as s:
            def rows(table, *exclude):
                q = select(table).order_by(table.id.desc())
                if table is Event:
                    # 投递 ID 无法反映时间先后，按接收时间选择最近的 300 条事件。
                    q = select(Event).order_by(Event.created_at.desc(), Event.id.desc()).limit(300)
                if request.state.readonly:
                    return [visitor_row(r, i) for i, r in enumerate(s.scalars(q))]
                return [fields(r, *exclude) for r in s.scalars(q)]
            # 首页只需要数量和筛选字段。旧客户端仍可按原格式读取完整快照。
            if compact:
                counts = dict(s.execute(select(Comment.issue_id, func.count()).group_by(Comment.issue_id)).all())
                columns = [Issue.id, Issue.pr_id, Issue.title, Issue.severity, Issue.type, Issue.status,
                           Issue.thread_resolved, Issue.created_at, Issue.updated_at]
                if not request.state.readonly:
                    columns.extend([Issue.path, Issue.line, Issue.side])
                defaults = {"path": "", "line": 0} if request.state.readonly else {}
                issues = [dict(r, comment_count=counts.get(r["id"], 0), **defaults)
                          for r in s.execute(select(*columns).order_by(Issue.id.desc())).mappings()]
            else:
                issues = rows(Issue, "snippet")
            return dict(demo=demo, readonly=request.state.readonly, authenticated=request.state.authenticated,
                        today=now()[:10], prs=rows(Pull, "installation", "source_time"),
                        runs=rows(Run, "publish_ids"), issues=issues,
                        comments=[] if compact else rows(Comment), history=[] if compact else rows(History),
                        events=rows(Event))

    @api.get("/pulls/{pr_id}/issue-locations")
    def locations(pr_id: int, request: Request,
                  ids: str | None = Query(None, pattern=r"^[1-9][0-9]{0,9}(,[1-9][0-9]{0,9}){0,99}$")):
        # 每个仓库只校验一次，避免按列表中的每个问题请求 GitHub。
        verified = require_public(db, pr_id) if request.state.readonly else None
        with db() as s:
            pr = verified[0] if verified else s.get(Pull, pr_id)
            if not pr:
                raise HTTPException(404)
            q = select(Issue.id, Issue.path, Issue.line, Issue.side).join(Pull).where(
                Pull.repo == pr.repo, Pull.installation == pr.installation)
            if ids is not None:
                q = q.where(Issue.id.in_([int(i) for i in ids.split(",")]))
            return {row.id: dict(path=row.path, line=row.line, **({"side": "LEFT"} if row.side == "LEFT" else {}))
                    for row in s.execute(q)}

    @api.get("/issues/{issue_id}")
    def detail(issue_id: int, request: Request):
        with db() as s:
            issue = s.get(Issue, issue_id)
            if not issue:
                raise HTTPException(404)
        if request.state.readonly:
            require_public(db, issue.pr_id)
        with db() as s:
            return dict(issue=fields(issue, "snippet", "rule"),
                        comments=[fields(c) for c in s.scalars(select(Comment).filter_by(issue_id=issue_id))],
                        history=[fields(h) for h in s.scalars(select(History).filter_by(issue_id=issue_id))])

    @api.get("/issues/{issue_id}/code")
    def code(issue_id: int, request: Request):
        return issue_code(db, issue_id, demo, request.state.readonly)

    @api.post("/issues/{issue_id}/status")
    def decide(issue_id: int, decision: Decision):
        with db.begin() as s:
            # 行锁无法识别另一个标签页提交的旧表单。校验与写入必须在同一条语句里完成。
            changed = s.execute(update(Issue).filter_by(id=issue_id, updated_at=decision.updated_at)
                                .values(status=decision.status, updated_at=now()))
            if not changed.rowcount:
                if not s.get(Issue, issue_id):
                    raise HTTPException(404)
                raise HTTPException(409, "问题已更新，请核对最新状态后重新提交")
            s.add(History(issue_id=issue_id, status=decision.status,
                          reason="人工处理 · " + (decision.reason.strip() or "后台更新")))
            return {"status": decision.status}

    @api.post("/runs/{run_id}/supplement", status_code=202)
    def supplement(run_id: int):
        config = None if demo else stored(db)
        with db.begin() as s:
            # 持有 PR 锁之后再判断当前轮次。一个请求成功后，同一按钮的并发请求即过期。
            run = s.get(Run, run_id)
            if not run:
                raise HTTPException(404)
            pr = s.get(Pull, run.pr_id, with_for_update=True)
            coverage = s.get(ReviewCoverage, run.id)
            policy = lookup(s, pr.repo)
            if (demo or run.status != "partial" or not coverage or not coverage.incomplete_files
                    or pr.state != "open" or current_run_id(s, pr) != run.id
                    or not allowed(config, pr.repo) or (policy and not permits(policy, pr.installation))):
                raise HTTPException(409, "仅可补审已启用仓库中当前开放 PR 的未覆盖文件")
            # 上轮的分析和用量已落库，不能复用失败重试的发布清单。
            s.add(Run(pr_id=pr.id, head=pr.head, mode="incremental"))
            return {"status": "queued"}

    @api.post("/runs/{run_id}/retry")
    def retry(run_id: int):
        # 只允许当前版本重试。已有行评通过原 issue ID 找回，避免再次发布。
        with db.begin() as s:
            # 先锁定任务再检查状态，防止两次点击同时将失败任务重新入队。
            run = s.get(Run, run_id, with_for_update=True)
            if not run:
                raise HTTPException(404)
            pr = s.get(Pull, run.pr_id, with_for_update=True)
            # 任务仍存在但状态已变化时返回冲突，区别于找不到任务的 404。
            if demo or run.status != "failed" or pr.state != "open" or current_run_id(s, pr) != run.id:
                raise HTTPException(409, "仅可重试当前开放 PR 的失败任务")
            # 复用原任务以保留已保存的分析结果，清空上一次执行的结束标记。
            run.status, run.error, run.finished_at = "queued", "", None
            return {"status": run.status}

    # 先注册具体的 API 路由，避免根路径的静态文件处理器拦截接口请求。
    read_settings = register_settings(api, db, demo)
    register_repositories(api, db, demo, read_settings)
    register_rules(api, db)
    register_activity(api, db, demo)
    register_dashboard(api, db, demo)
    app.include_router(api)
    # 编译后的页面与接口同源，不需要把后台凭据放进前端构建产物。
    dist = Path(__file__).resolve().parents[1] / "web" / "dist"
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True))
    return app
