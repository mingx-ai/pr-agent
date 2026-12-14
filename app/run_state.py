"""看板、重试与 Worker 共用同一条有效轮次判定。"""
from sqlalchemy import Boolean, Column, ForeignKey, Text, case, func, select

from .db import Base, Pull, Run


class ReviewTarget(Base):
    # 单独建表以兼容已部署的 PR 和审查记录。草稿期间改目标也要留到下一次审查。
    __tablename__ = "review_targets"
    pr_id = Column(ForeignKey("pull_requests.id"), primary_key=True)
    base_ref = Column(Text, nullable=False, default="")
    needs_full = Column(Boolean, nullable=False, default=False)
    conflicting = Column(Boolean, nullable=False, default=False)


def current_runs(pr_ids=None):
    # 乱序投递可能使最新入库的轮次指向旧提交。改目标后的同一 SHA 也属于不同版本。
    latest = func.max(case((Run.head == Pull.head, Run.id)))
    boundary = func.max(case((Run.force_full, Run.id), else_=0))
    query = (select(Run.pr_id, latest.label("run_id")).join(Pull, Pull.id == Run.pr_id)
             .outerjoin(ReviewTarget, ReviewTarget.pr_id == Run.pr_id)
             .where(ReviewTarget.needs_full.is_not(True))
             .group_by(Run.pr_id).having(latest >= boundary))
    if pr_ids is not None:
        query = query.where(Run.pr_id.in_(pr_ids))
    return query.subquery()


def current_run_id(s, pr):
    return s.scalar(select(current_runs([pr.id]).c.run_id))
