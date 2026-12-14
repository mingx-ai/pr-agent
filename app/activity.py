"""实时状态独立存表。升级时只增加表，已有的审查历史保持不变。"""
from datetime import datetime, timedelta

from fastapi import HTTPException, Request
from sqlalchemy import JSON, Column, ForeignKey, Integer, Text, func, select, text, update

from .db import Base, CHINA, Pull, Run, now


class WorkerPulse(Base):
    # 当前页面关注整个服务是否有 Worker 存活，多个进程共享最后一次心跳。
    __tablename__ = "worker_pulse"
    id = Column(Integer, primary_key=True)
    seen_at = Column(Text, nullable=False)


class Activity(Base):
    __tablename__ = "review_activity"
    id = Column(ForeignKey("review_runs.id"), primary_key=True)
    # 批次数仅衡量模型分析进度，阶段另行记录，避免将网络等待折算为百分比。
    stage = Column(Text, default="preparing")
    completed = Column(Integer, default=0)
    total = Column(Integer, default=0)
    files = Column(JSON, default=list)
    updated_at = Column(Text, default=now)
    # 每轮保留实际启用的全文，改名、删除规范也不影响历史版本。
    rules = Column(JSON, nullable=False)


def heartbeat(db, when=None):
    with db.begin() as s:
        # 多台审查 Worker 首次上报也只产生一条记录。
        s.execute(text("INSERT INTO worker_pulse (id, seen_at) VALUES (1, :seen) "
                       "ON CONFLICT (id) DO UPDATE SET seen_at = excluded.seen_at"), {"seen": when or now()})


def report(db, run_id, stage, completed=0, total=0, files=()):
    # 每一步独立提交，不持有跨越模型请求的长事务。
    # 发布和核验阶段沿用上一阶段已经完成的批数。
    values = dict(stage=stage, files=list(files), updated_at=now())
    if stage == "analyzing":
        values.update(completed=completed, total=total)
    elif stage in ("validating", "publishing"):
        values.update(completed=Activity.total)
    with db.begin() as s:
        s.execute(update(Activity).where(Activity.id == run_id).values(**values))


def live(s):
    # 只查询活跃任务和简短元数据，轮询不会重新装载全部历史、评论和规范。
    pulse = s.get(WorkerPulse, 1)
    # 使用 API 服务器时间判定超时，浏览器时区不会影响在线判定。
    cutoff = (datetime.now(CHINA) - timedelta(seconds=30)).isoformat()
    jobs = []
    # 独立查询 Run 的真实终态，任务完成后即使仍有阶段快照也不会继续展示。
    query = (select(Run, Pull, Activity).join(Pull, Pull.id == Run.pr_id)
             .join(Activity, Activity.id == Run.id).where(Run.status == "running").order_by(Run.id))
    for run, pr, a in s.execute(query):
        # 进度面板只需要规则数量。全文通过有认证的单轮接口按需读取。
        jobs.append(dict(id=run.id, pr_id=pr.id, repo=pr.repo, number=pr.number, title=pr.title,
                         head=run.head, stage=a.stage, completed=a.completed, total=a.total,
                         files=a.files, started_at=run.started_at, updated_at=a.updated_at,
                         rule_count=len(a.rules)))
    # 以实际结束顺序选最近一轮，长任务可能比后来入队的任务更晚结束。
    latest = s.scalar(select(Run.id).where(Run.finished_at.is_not(None))
                      .order_by(Run.finished_at.desc(), Run.id.desc()).limit(1))
    queued = s.scalar(select(func.count()).select_from(Run).where(Run.status == "queued"))
    return dict(online=bool(pulse and pulse.seen_at >= cutoff), heartbeat=pulse.seen_at if pulse else None,
                queued=queued, jobs=jobs, latest_id=latest, demo=False)


def register_activity(api, db, demo):
    # 状态接口与后台使用相同的访问控制，不能从公开健康检查拿到仓库名。
    @api.get("/agent")
    def agent(request: Request):
        with db() as s:
            if demo:
                # 演示不启动 Celery。回放与生产逻辑隔离，不能污染统计数据。
                from .demo import replay
                return replay(s)
            status = live(s)
            # 公开进度保留批次与阶段，文件名只在管理员视图展示。
            if request.state.readonly:
                for job in status["jobs"]:
                    job["files"] = []
            return status

    # 快照和当前规则独立查询，防止用今日配置解释历史问题。
    @api.get("/runs/{run_id}/rules")
    def snapshot(run_id: int, request: Request):
        with db() as s:
            if not s.get(Run, run_id):
                raise HTTPException(404)
            row = s.get(Activity, run_id)
            # null 表示老版本没有快照，[] 才表示该次未启用自定义规范。
            if row and request.state.readonly:
                return [dict(rule, content="登录后查看规范正文") for rule in row.rules]
            return row.rules if row else None
