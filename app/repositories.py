"""GitHub 授权清单与本地审查策略。同步只覆盖远端字段，撤权保留历史。"""
from datetime import datetime, timedelta

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, BigInteger, Boolean, Column, Integer, Text, func, select, update

from . import github
from .db import Base, Pull, now
from .repo_metrics import EMPTY, metrics
from .rules import Rule
from .settings import Settings, allowed, stored


class Repository(Base):
    __tablename__ = "repositories"
    id = Column(Integer, primary_key=True)
    # 旧版只存有全名，首次同步后补齐 GitHub 的稳定 ID。
    github_id = Column(BigInteger, unique=True)
    name = Column(Text, nullable=False, unique=True)
    installation = Column(BigInteger)
    authorized = Column(Boolean, default=True, nullable=False)
    enabled = Column(Boolean, default=False, nullable=False)
    # null 跟随全部已启用规范，空数组只执行内置检查。
    rule_ids = Column(JSON)
    # 旧数据库的 model 列为非空且没有数据库默认值。保留插入占位，审查不读取旧值。
    model = Column(Text, default="", nullable=False)
    version = Column(Integer, default=1, nullable=False)


class SyncState(Base):
    __tablename__ = "repository_sync"
    id = Column(Integer, primary_key=True)
    synced_at = Column(Text, default="")
    attempted_at = Column(Text, default="")
    error = Column(Text, default="")
    # 系统配置更新后，下一次调度提前同步，不必等满十五分钟。
    settings_version = Column(Integer, default=-1)


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    version: int = Field(ge=1)
    enabled: bool
    rule_ids: list[int] | None


def lookup(s, name):
    # 仓库名大小写变化不应绕过关闭开关。
    return s.scalar(select(Repository).where(func.lower(Repository.name) == name.lower()))


def permits(row, installation):
    # 旧数据没有 installation 时，在首次成功同步前按历史设置处理。
    return row.enabled and row.authorized and (not row.installation or row.installation == installation)


def bootstrap(db, demo):
    # 只迁移已有 PR 的工程。后续重启不能把已关闭或已撤权的仓库重新开启。
    with db.begin() as s:
        if s.get(SyncState, 1):
            return
        s.add(SyncState(id=1, synced_at=now() if demo else ""))
        seen = set()
        for name, installation in s.execute(select(Pull.repo, Pull.installation).distinct()):
            if name.lower() not in seen:
                s.add(Repository(name=name, installation=installation, enabled=True))
                seen.add(name.lower())


def reconcile(s, remote):
    # 必须完整拉取全部安装及其所有分页后才执行此事务。
    rows = list(s.scalars(select(Repository).with_for_update()))
    by_id = {r.github_id:r for r in rows if r.github_id}
    # GitHub 允许复用旧名称。先为被占用的名称腾出位置，避免新仓库读到历史证据。
    # 临时名含 GitHub 名称不允许的字符；仍在清单中的旧项目随后会恢复为新名称。
    occupied = {item["name"].lower():item["github_id"] for item in remote}
    for row in rows:
        if row.github_id and occupied.get(row.name.lower(), row.github_id) != row.github_id:
            archived = f"{row.name} (#{row.github_id})"
            s.execute(update(Pull).where(func.lower(Pull.repo) == row.name.lower())
                      .values(repo=archived, url=""))
            row.name = archived
            row.version += 1
    s.flush()
    legacy = {r.name.lower():r for r in rows if not r.github_id}
    present = set()
    for item in remote:
        name, ident, installation = item["name"], item["github_id"], item["installation"]
        row = by_id.get(ident) or legacy.get(name.lower())
        if not row:
            s.add(Repository(**item))
            continue
        present.add(row.id)
        if (row.name, row.github_id, row.installation, row.authorized) == (name, ident, installation, True):
            continue
        # 转移所有权或重新安装后需重新确认开启，规则选择仍然保留。
        if row.installation and row.installation != installation:
            row.enabled = False
        if row.name != name:
            # 历史 PR 和新推送必须继续使用同一个本地 PR 主键。
            for pr in s.scalars(select(Pull).where(func.lower(Pull.repo) == row.name.lower())):
                pr.repo, pr.url = name, f"https://github.com/{name}/pull/{pr.number}"
        row.name, row.github_id, row.installation = name, ident, installation
        row.authorized = True
        row.version += 1
    for row in rows:
        if row.id not in present and row.authorized:
            row.authorized = row.enabled = False
            row.version += 1


def synchronize(db, *, automatic=False):
    # 先领取同步，再释放数据库连接。HTTP 请求期间不阻塞仓库编辑。
    started = now()
    with db.begin() as s:
        state = s.get(SyncState, 1, with_for_update=True)
        if not state:
            return
        version = s.scalar(select(Settings.version)) or 0
        if automatic and state.settings_version == version and state.attempted_at:
            if datetime.fromisoformat(started) - datetime.fromisoformat(state.attempted_at) < timedelta(minutes=15):
                return
        state.attempted_at, state.settings_version = started, version
    try:
        remote = github.list_repositories(stored(db))
    except (ValueError, OSError, KeyError, HTTPException) as exc:
        # 错误信息只保留 GitHub 客户端已脱敏的提示，不写入请求或令牌。
        message = str(exc) if isinstance(exc, ValueError) else "请检查 GitHub App 配置和私钥"
        with db.begin() as s:
            s.execute(update(SyncState).filter_by(id=1, attempted_at=started).values(error=message))
        if automatic:
            return
        raise HTTPException(502, message) from None
    with db.begin() as s:
        state = s.get(SyncState, 1, with_for_update=True)
        # 较慢的旧请求不能覆盖后发的同步或刚更换的 App。
        if state.attempted_at != started or (s.scalar(select(Settings.version)) or 0) != version:
            if automatic:
                return
            raise HTTPException(409, "配置或同步任务已更新，请刷新后重试")
        reconcile(s, remote)
        state.synced_at, state.error = now(), ""
    return {"message": f"已同步 {len(remote)} 个 GitHub 授权仓库"}


def register_repositories(api, db, demo, read):
    bootstrap(db, demo)

    @api.get("/repositories")
    def listing(page: int | None = Query(None, ge=1), q: str = ""):
        # 系统配置只用于判断允许范围，仓库列表不返回模型和凭据。
        config = read() if demo else stored(db)
        with db() as s:
            state = s.get(SyncState, 1)
            # 开启数按所有仓库计算，累计审查指标只查本页仓库。
            active = Repository.authorized & Repository.enabled
            if config and config["repositories"]:
                active &= func.lower(Repository.name).in_([r.lower() for r in config["repositories"]])
            count, enabled = s.execute(select(func.count(), func.count().filter(active))
                                       .select_from(Repository)).one()
            query = select(Repository).order_by(func.lower(Repository.name), Repository.id)
            total = count
            if q.strip():
                query = query.where(Repository.name.icontains(q.strip(), autoescape=True))
                total = s.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
            # 旧客户端不传 page 时继续返回完整清单。
            if page is not None:
                page = min(page, max(1, (total + 11) // 12))
                query = query.limit(12).offset(12*(page-1))
            rows = list(s.scalars(query))
            names = [r.name.lower() for r in rows] if page is not None or q.strip() else None
            totals = metrics(s, names) if rows else {}
            items = [dict(id=r.id, name=r.name, version=r.version, authorized=r.authorized,
                          allowed=allowed(config, r.name), enabled=r.enabled, rule_ids=r.rule_ids,
                          **totals.get(r.name.lower(), EMPTY))
                     for r in rows]
            rules = [dict(id=r.id, title=r.title, enabled=r.enabled)
                     for r in s.scalars(select(Rule).order_by(Rule.id))]
            return dict(items=items, rules=rules, synced_at=state.synced_at, error=state.error,
                        total=total, page=page or 1, count=count, active=enabled)

    @api.post("/repositories/sync")
    def sync():
        if demo:
            # 演示只刷新样例时间，不触碰真实服务。
            with db.begin() as s:
                s.get(SyncState, 1).synced_at = now()
            return {"message": "已模拟同步演示仓库，未访问 GitHub"}
        return synchronize(db)

    @api.put("/repositories/{ident}")
    def edit(ident: int, policy: Policy):
        config = read() if demo else stored(db)
        with db.begin() as s:
            row = s.get(Repository, ident, with_for_update=True)
            if not row:
                raise HTTPException(404, "未找到仓库")
            if policy.enabled and (not row.authorized or not allowed(config, row.name)):
                raise HTTPException(400, "仓库未获授权或不在系统配置的允许范围内")
            # 停用或已删除的旧选择可以保留，新增的选择必须来自启用中的规范。
            if policy.rule_ids:
                new = set(policy.rule_ids) - set(row.rule_ids or [])
                if new - set(s.scalars(select(Rule.id).where(Rule.enabled))):
                    raise HTTPException(400, "选择的规范已停用或删除，请刷新后重试")
            if not s.execute(update(Repository).filter_by(id=ident, version=policy.version).values(
                    enabled=policy.enabled, rule_ids=policy.rule_ids,
                    version=policy.version+1)).rowcount:
                raise HTTPException(409, "仓库配置已更新，请刷新后重试")
        return {"message": "已保存仓库配置"}
