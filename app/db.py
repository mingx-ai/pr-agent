"""持久化模型。PR、每次执行和跨提交的问题各有独立生命周期。"""
from datetime import datetime, timedelta, timezone
from os import getenv

from dotenv import load_dotenv
from sqlalchemy import (JSON, BigInteger, Boolean, Column, Float, ForeignKey, Index, Integer, Text,
                        UniqueConstraint, create_engine, func, inspect)
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.schema import CreateIndex

# 入口服务和后台任务都导入本模块，因而能读取同一份本地环境配置。
load_dotenv()
# 所有表继承同一个 Base，建表时可一起解析跨表的外键。
Base = declarative_base()
CHINA = timezone(timedelta(hours=8))


def now():
    # 统一时间偏移，SQLite 与 PostgreSQL 均能按 ISO 字符串排序。
    return datetime.now(CHINA).isoformat(timespec="microseconds")


def connect(url=None):
    # 测试可传入独立数据库地址，避免写入日常使用的数据库。
    # 连接池借出连接前做存活检查，以便替换长时间空闲后断开的连接。
    engine = create_engine(url or getenv("DATABASE_URL", "sqlite:///mr-agent.db"), pool_pre_ping=True)
    with engine.begin() as conn:
        # API 和多个 Worker 可能同时启动。已有表不会被 create_all 补建索引。
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql("SELECT pg_advisory_xact_lock(2, 0)")
        Base.metadata.create_all(conn)
        # 旧记录全部来自新增行。使用常量默认值原地升级，不重建问题表或改写历史坐标。
        if "side" not in {c["name"] for c in inspect(conn).get_columns("issues")}:
            conn.exec_driver_sql("ALTER TABLE issues ADD COLUMN side TEXT NOT NULL DEFAULT 'RIGHT'")
        for index in READ_INDEXES:
            conn.execute(CreateIndex(index, if_not_exists=True))
    # 任务领取后会先提交事务，再访问 GitHub。保留已加载字段，
    # 使任务离开会话后仍能读取仓库名和提交号。
    return sessionmaker(engine, expire_on_commit=False)


class Pull(Base):
    """安装令牌短期有效，只存 installation ID，执行时换取令牌。"""
    __tablename__ = "pull_requests"
    # PR 编号只在仓库内唯一，两个仓库都可以有第 1 号 PR。
    __table_args__ = (UniqueConstraint("repo", "number"),)
    id = Column(Integer, primary_key=True)
    repo = Column(Text, nullable=False)
    number = Column(Integer, nullable=False)
    installation = Column(BigInteger)
    title = Column(Text)
    author = Column(Text)
    state = Column(Text)
    # 这里记录最近收到的提交。旧审查仍保留各自启动时的提交号。
    head = Column(Text)
    url = Column(Text)
    updated_at = Column(Text, default=now)
    # GitHub 的更新时间用于识别乱序投递，本地 updated_at 记录同步时间。
    source_time = Column(Text, default="")


class Run(Base):
    """每次执行保留快照。已写库的审查结果可重复发布，无需再调用模型。"""
    __tablename__ = "review_runs"
    id = Column(Integer, primary_key=True)
    # 一个 PR 可以审查多轮，通过外键查找上一次完整审查。
    pr_id = Column(ForeignKey("pull_requests.id"), index=True)
    head = Column(Text)
    # 调度器按状态查找排队任务，索引可减少对历史任务的扫描。
    status = Column(Text, default="queued", index=True)
    # 目标分支改变时，源提交可能没变，增量基线仍需失效。
    force_full = Column(Boolean, default=False)
    mode = Column(Text, default="full")
    # 把入队和开工时间分开，便于区分排队等待与实际执行耗时。
    created_at = Column(Text, default=now)
    started_at = Column(Text)
    finished_at = Column(Text)
    summary = Column(Text, default="")
    error = Column(Text, default="")
    duration = Column(Float, default=0)
    tokens = Column(Integer, default=0)
    # 只存本轮涉及的路径，避免把整份代码差异写入任务记录。
    # 传入 list 工厂，插入每条新记录时都会生成独立的空列表。
    files = Column(JSON, default=list)
    # 分析和发布相隔一次事务提交。重试时复用同一组 issue ID。
    # 空值表示尚未保存分析结果，空列表表示分析完成且无需新增行评。
    publish_ids = Column(JSON, nullable=True)
    # 部分完成的轮次还需要文件级记录，才能作为下一轮增量审查的基线。
    partial = Column(Boolean, default=False)


class DispatchLease(Base):
    """提交队列后、任务正式领取前的短期占位。进程退出或消息丢失后可重新投递。"""
    __tablename__ = "dispatch_leases"
    run_id = Column(ForeignKey("review_runs.id"), primary_key=True)
    expires_at = Column(Text, nullable=False)


class ReviewCoverage(Base):
    """仅在部分完成时保存未覆盖路径。独立建表，旧轮次无记录时仍回退全量。"""
    __tablename__ = "review_coverage"
    run_id = Column(ForeignKey("review_runs.id"), primary_key=True)
    incomplete_files = Column(JSON, nullable=False)


class ReviewFragments(Base):
    """保存分片指纹、补审进度和重取删除证据的版本与坐标，不保存代码或模型回复。"""
    __tablename__ = "review_fragments"
    run_id = Column(ForeignKey("review_runs.id"), primary_key=True)
    completed = Column(JSON, nullable=False)


class ReviewBatch(Base):
    """仅存同一轮已校验的结果，不保存补丁、请求或原始响应。"""
    __tablename__ = "review_batches"
    run_id = Column(ForeignKey("review_runs.id"), primary_key=True)
    position = Column(Integer, primary_key=True)
    fingerprint = Column(Text, nullable=False)
    result = Column(JSON, nullable=False)


class Issue(Base):
    """讨论是否关闭、模型的证据和最终处理决定分开存储。"""
    __tablename__ = "issues"
    id = Column(Integer, primary_key=True)
    # 问题直接归属 PR，因此新一轮审查可以沿用原有讨论和处理记录。
    pr_id = Column(ForeignKey("pull_requests.id"), index=True)
    # 重命名和插入代码都可能改变定位信息，问题本身的 ID 保持不变。
    path = Column(Text)
    line = Column(Integer)
    side = Column(Text, nullable=False, server_default="RIGHT")
    # 两处代码可能命中相同规则，复核时还要结合行号和代码片段区分。
    snippet = Column(Text)
    rule = Column(Text)
    title = Column(Text)
    description = Column(Text)
    suggestion = Column(Text)
    severity = Column(Text)
    type = Column(Text)
    status = Column(Text, default="open")
    # 保留模型给出的判断依据，便于对照后续的人工处理决定。
    verification = Column(Text, default="")
    # 作者可以在未修改代码时关闭讨论，因此讨论状态需要单独记录。
    thread_resolved = Column(Boolean, default=False)
    # 发布前允许没有评论 ID；发布后，每条根评论只能关联一个本地问题。
    comment_id = Column(BigInteger, unique=True)
    comment_url = Column(Text, default="")
    created_at = Column(Text, default=now)
    updated_at = Column(Text, default=now, onupdate=now)


class Comment(Base):
    # GitHub 的数值 ID 可跨 webhook 去重，回复关联到最初的行评。
    __tablename__ = "review_comments"
    # 沿用 GitHub 的大整数 ID，避免本地自增编号与外部编号混用。
    id = Column(BigInteger, primary_key=True, autoincrement=False)
    # 根评论和所有回复共享同一问题 ID，查询讨论时无需递归查找回复。
    issue_id = Column(ForeignKey("issues.id"), index=True)
    author = Column(Text)
    body = Column(Text)
    url = Column(Text)
    created_at = Column(Text, default=now)


class CommentVersion(Base):
    # 评论删除后只保留版本，避免晚到的编辑重建正文。根评论与讨论状态各自排序。
    __tablename__ = "comment_versions"
    comment_id = Column(BigInteger, primary_key=True, autoincrement=False)
    thread = Column(Boolean, primary_key=True)
    source_time = Column(Text, nullable=False)
    action = Column(Text, nullable=False)


class History(Base):
    # 人工决定和自动验证保留时间线，即使问题重新打开也不覆盖历史。
    __tablename__ = "issue_history"
    id = Column(Integer, primary_key=True)
    issue_id = Column(ForeignKey("issues.id"), index=True)
    # 记录当时的状态，后续改判不会改变早期事件的含义。
    status = Column(Text)
    reason = Column(Text)
    created_at = Column(Text, default=now)


class Event(Base):
    # 只保存最小投递元数据，避免保留整个私有仓库事件。
    __tablename__ = "webhook_events"
    # GitHub 重投同一条消息时沿用投递 ID，可直接按主键识别。
    id = Column(Text, primary_key=True)
    repo = Column(Text)
    event = Column(Text)
    action = Column(Text)
    status = Column(Text)
    created_at = Column(Text, default=now)


# 查询的第二排序键用于并列时间戳下的稳定分页。状态轮询只关心已结束轮次。
READ_INDEXES = (
    Index("ix_review_runs_latest", Run.finished_at.desc(), Run.id.desc(),
          postgresql_where=Run.finished_at.is_not(None), sqlite_where=Run.finished_at.is_not(None)),
    Index("ix_pulls_recent", Pull.updated_at.desc(), Pull.id.desc()),
    Index("ix_pulls_repo_recent", func.lower(Pull.repo), Pull.updated_at.desc(), Pull.id.desc()),
    Index("ix_events_recent", Event.created_at.desc(), Event.id.desc()),
)


def change(s, issue, status, reason):
    """所有状态变更在同一事务中追加历史，避免有状态无依据。"""
    issue.status = status
    issue.updated_at = now()
    # 事务由调用方提交，写入历史失败时也会回滚本次状态修改。
    s.add(History(issue_id=issue.id, status=status, reason=reason))


def fields(row, *exclude):
    # 只遍历表字段，避免将 SQLAlchemy 的会话状态放入接口响应。
    return {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name not in exclude}
