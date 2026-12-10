"""Celery 定期从数据库领取任务。队列只传数字 ID，不传代码、密钥或完整事件。"""
import os
from datetime import datetime, timedelta
from functools import lru_cache

from celery import Celery
from celery.signals import heartbeat_sent
from sqlalchemy import select, update

from .db import CHINA, Run, connect, now
from .pipeline import process
from .repositories import synchronize
from .activity import heartbeat

celery = Celery("mr_agent", broker=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
# 同一个部署只启动一个 Beat。过期的调度信号可以丢弃，实际任务仍在数据库里。
# 执行结果已由数据库保存，Redis 只需传递任务消息。
celery.conf.update(task_ignore_result=True, worker_prefetch_multiplier=1,
    beat_schedule={
        # 每分钟检查是否到期。首次启动与配置变化后会提前拉取，其余时间复用清单。
        "repositories": {"task": "mr.repositories", "schedule": 60, "options": {"expires": 60}},
        "dispatch": {"task": "mr.dispatch", "schedule": 5, "options": {"expires": 5}}})

# 连接池在 Worker 子进程中首次使用时创建，避免 fork 继承连接。
database = lru_cache(maxsize=1)(connect)


@heartbeat_sent.connect
def worker_alive(**kwargs):
    # 使用 Celery 主进程的心跳信号。即使子进程都在等待模型，也能报告在线。
    # 由 Worker 主动上报，API 返回健康不能充当任务进程存活的证据。
    heartbeat(database())


def dispatch(db, submit):
    # 硬超时或进程退出可能绕过异常处理。给管理员保留明确的失败记录和重试入口。
    # 执行上限为 20 分钟，额外两分钟留给进程退出和状态写回。
    cutoff = (datetime.now(CHINA) - timedelta(minutes=22)).isoformat()
    with db.begin() as s:
        # 仅回收已经开始的任务，排队时间较长不会被当成执行超时。
        s.execute(update(Run).where(Run.status == "running", Run.started_at < cutoff)
                  .values(status="failed", error="任务超时，请重试", finished_at=now()))
        # 每轮优先取最早排队的 20 条，避免一次扫描把全部积压任务送入 Redis。
        ids = list(s.scalars(select(Run.id).filter_by(status="queued").order_by(Run.id).limit(20)))
    # 先结束数据库事务再访问消息队列，避免网络延迟延长持锁时间。
    # 提交消息失败时记录仍是 queued，下一次扫描可以重新投递。
    for ident in ids:
        submit(ident)


@celery.task(name="mr.dispatch")
def scan():
    # 消息过期只会丢弃本次执行请求，真正领取任务由 process 的条件更新完成。
    dispatch(database(), lambda ident: execute.apply_async(args=[ident], expires=60))


@celery.task(name="mr.review", time_limit=1200)
def execute(ident):
    # 超时小于调度器的回收窗口，防止旧进程仍在写入时启动重试。
    process(database(), ident)


@celery.task(name="mr.repositories", time_limit=600)
def sync_repositories():
    # 网络同步由独立任务执行，避免阻塞处理 PR 的五秒调度循环。
    synchronize(database(), automatic=True)
