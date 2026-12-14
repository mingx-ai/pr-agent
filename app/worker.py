"""Celery 定期从数据库领取任务。队列只传数字 ID，不传代码、密钥或完整事件。"""
import os
from datetime import datetime, timedelta
from functools import lru_cache

from celery import Celery
from celery.signals import heartbeat_sent, worker_process_init
from sqlalchemy import delete, func, select, text, update

from .budget import HARD_LIMIT, SOFT_LIMIT
from .db import CHINA, DispatchLease, Run, connect, now
from .pipeline import process
from .repositories import synchronize
from .activity import heartbeat

celery = Celery("mr_agent", broker=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
LEASE_SECONDS = 60
WINDOW = 20
# 同一个部署只启动一个 Beat。过期的调度信号可以丢弃，实际任务仍在数据库里。
# 执行结果已由数据库保存，Redis 只需传递任务消息。
celery.conf.update(task_ignore_result=True, worker_prefetch_multiplier=1,
    task_routes={"mr.review": {"queue": "reviews"}, "mr.repositories": {"queue": "repositories"},
                 "mr.dispatch": {"queue": "dispatch"}},
    beat_schedule={
        # 每分钟检查是否到期。首次启动与配置变化后会提前拉取，其余时间复用清单。
        "repositories": {"task": "mr.repositories", "schedule": 60, "options": {"expires": 60}},
        "dispatch": {"task": "mr.dispatch", "schedule": 5, "options": {"expires": 5}}})

# 连接池在 Worker 子进程中首次使用时创建，避免 fork 继承连接。
database = lru_cache(maxsize=1)(connect)


@worker_process_init.connect
def new_process(**kwargs):
    # Worker 主进程也会因心跳打开连接，替换子进程时不可复用它的连接池。
    if database.cache_info().currsize:
        database().kw["bind"].dispose(close=False)
        database.cache_clear()


@heartbeat_sent.connect
def worker_alive(**kwargs):
    # 使用 Celery 主进程的心跳信号。即使子进程都在等待模型，也能报告在线。
    # 由 Worker 主动上报，API 返回健康不能充当任务进程存活的证据。
    if os.getenv("WORKER_ROLE", "reviews") == "reviews":
        heartbeat(database())


def dispatch(db, submit):
    # 硬超时或进程退出可能绕过异常处理。给管理员保留明确的失败记录和重试入口。
    # 执行上限为 20 分钟，额外两分钟留给进程退出和状态写回。
    clock = datetime.now(CHINA)
    cutoff = (clock - timedelta(seconds=HARD_LIMIT + 120)).isoformat()
    expires = (clock + timedelta(seconds=LEASE_SECONDS)).isoformat(timespec="microseconds")
    with db.begin() as s:
        # 多个扫描信号可能重叠。事务锁只保护领取窗口，不跨 Redis I/O。
        if s.bind.dialect.name == "postgresql":
            if not s.scalar(text("SELECT pg_try_advisory_xact_lock(2, 1)")):
                return
        # 仅回收已经开始的任务，排队时间较长不会被当成执行超时。
        s.execute(update(Run).where(Run.status == "running", Run.started_at < cutoff)
                  .values(status="failed", error="任务超时，请重试", finished_at=now()))
        s.execute(delete(DispatchLease).where(DispatchLease.expires_at <= clock.isoformat(timespec="microseconds")))
        available = WINDOW - s.scalar(select(func.count()).select_from(DispatchLease))
        if available <= 0:
            return
        # 锁定后至租约提交前不能被其他消费者领取。跳过本轮正被领取或重试的任务。
        ids = list(s.scalars(select(Run.id).where(Run.status == "queued",
            Run.id.not_in(select(DispatchLease.run_id))).order_by(Run.id).limit(available)
            .with_for_update(skip_locked=True)))
        s.add_all(DispatchLease(run_id=i, expires_at=expires) for i in ids)
    # 先结束数据库事务再访问消息队列，避免网络延迟延长持锁时间。
    # 提交消息失败时记录仍是 queued，下一次扫描可以重新投递。
    for index, ident in enumerate(ids):
        try:
            submit(ident)
        except Exception:
            # 保留已发出的租约，只释放尚未成功的部分，避免覆盖后一次扫描。
            with db.begin() as s:
                s.execute(delete(DispatchLease).where(DispatchLease.run_id.in_(ids[index:]),
                                                     DispatchLease.expires_at == expires))
            raise


@celery.task(name="mr.dispatch")
def scan():
    # 消息过期只会丢弃本次执行请求，真正领取任务由 process 的条件更新完成。
    dispatch(database(), lambda ident: execute.apply_async(args=[ident], expires=LEASE_SECONDS))


@celery.task(name="mr.review", time_limit=HARD_LIMIT, soft_time_limit=SOFT_LIMIT)
def execute(ident):
    # 超时小于调度器的回收窗口，防止旧进程仍在写入时启动重试。
    process(database(), ident)


@celery.task(name="mr.repositories", time_limit=600)
def sync_repositories():
    # 网络同步由独立任务执行，避免阻塞处理 PR 的五秒调度循环。
    synchronize(database(), automatic=True)
