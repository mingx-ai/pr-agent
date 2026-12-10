"""管理全局审查规则，为每轮审查提供可独立保存的规则快照。"""
from contextlib import contextmanager

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, Column, Integer, Text, select, text

from .db import Base, fields, now


class Rule(Base):
    __tablename__ = "review_rules"
    # SQLite 默认可能复用已删除的最大主键，旧页面将误操作同编号的新规则。
    __table_args__ = {"sqlite_autoincrement": True}
    id = Column(Integer, primary_key=True)
    # 停用时保留标题，重新启用无需解决重名冲突。
    title = Column(Text, nullable=False, unique=True)
    content = Column(Text, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    # 时间用于展示，版本号用于识别管理员打开页面后的修改。
    version = Column(Integer, nullable=False, default=1)
    updated_at = Column(Text, nullable=False, default=now, onupdate=now)


class RuleInput(BaseModel):
    # 在校验长度和检查重名前统一去除两端空白，保留正文内部换行。
    model_config = ConfigDict(str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=2000)
    # 接口要求管理端明确选择是否启用，防止草稿意外进入审查。
    enabled: bool


class RuleEdit(RuleInput):
    # 编辑需要调用方上次读取的版本，缺失时不能默认覆盖。
    version: int = Field(ge=1)


def active_rules(s) -> list[dict]:
    # 固定顺序使同一组规则的快照可直接比较，忽略无关的展示时间。
    rows = s.scalars(select(Rule).where(Rule.enabled).order_by(Rule.id))
    # 返回纯数据，离开会话或后续编辑时不会对已启动的任务产生影响。
    return [fields(row, "enabled", "updated_at") for row in rows]


@contextmanager
def writing(db):
    # 字数上限跨越所有行，即使编辑不同规则也必须依次检查和写入。
    # 在读取前取得写锁，覆盖规则表为空、两个管理员同时新增的情况。
    with db.begin() as s:
        if s.get_bind().dialect.name == "sqlite":
            # SQLite 的行锁查询不会阻止并发写入，需提前开启写事务。
            s.execute(text("BEGIN IMMEDIATE"))
        else:
            # PostgreSQL 允许审查任务继续读取最近一次提交的规则。
            s.execute(text("LOCK TABLE review_rules IN SHARE ROW EXCLUSIVE MODE"))
        yield s


def current(s, rule_id, version):
    # 编辑和删除使用同一套冲突检查，写锁持续到事务提交。
    row = s.get(Rule, rule_id)
    if row is None:
        raise HTTPException(404, "规则已删除，请刷新列表")
    # 区分记录不存在与版本过期，管理端可据此保留待合并的编辑内容。
    if row.version != version:
        raise HTTPException(409, "规则已被修改，请刷新后重试")
    return row


def save(s, row, data):
    # 此时新增规则尚无编号，编辑时只排除自身。
    if s.scalar(select(Rule.id).where(Rule.title == data.title, Rule.id != row.id)):
        raise HTTPException(409, "规则标题已存在")
    # 草稿可以保存到容量已满的规则库，启用时再按当前余量校验。
    if data.enabled:
        # 标题和正文都会传给模型。用字符数计算，使中文与英文遵守相同上限。
        # 仅查询已启用规则，避免加载任意数量的停用草稿。
        # 更新时先扣除旧版占用，防止相同内容在预算里计算两次。
        used = sum(len(r["title"]) + len(r["content"]) for r in active_rules(s) if r["id"] != row.id)
        if used + len(data.title) + len(data.content) > 12000:
            raise HTTPException(422, "已启用规则的标题和正文合计不能超过 12000 字符")
    row.title, row.content, row.enabled = data.title, data.content, data.enabled
    # 即便本次只切换启用状态，旧页面也必须重新读取版本。
    if row.id is not None:
        row.version += 1
    s.add(row)
    # 先获取自增编号和更新时间，再生成本次写入的响应。
    s.flush()
    return fields(row)


def register_rules(api, db):
    # 复用管理路由的身份认证、跨站写入检查和禁止缓存响应头。
    @api.get("/rules")
    def rules(request: Request):
        # 管理列表包含停用规则，按创建顺序展示，编辑后位置保持不变。
        with db() as s:
            rows = [fields(row) for row in s.scalars(select(Rule).order_by(Rule.id))]
            # 访客可核对规则名称和启用状态，内部团队约定仅向管理员开放。
            if request.state.readonly:
                for rule in rows:
                    rule["content"] = "登录后查看规范正文"
            return rows

    @api.post("/rules", status_code=201)
    def create_rule(data: RuleInput):
        with writing(db) as s:
            return save(s, Rule(), data)

    @api.put("/rules/{rule_id}")
    def update_rule(rule_id: int, data: RuleEdit):
        with writing(db) as s:
            return save(s, current(s, rule_id, data.version), data)

    @api.delete("/rules/{rule_id}")
    def delete_rule(rule_id: int, version: int = Query(ge=1)):
        # 仅移除当前定义，已经保存的审查快照独立于这条记录。
        with writing(db) as s:
            s.delete(current(s, rule_id, version))
            return {"ok": True}
