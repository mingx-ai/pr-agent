"""系统配置按版本整体加密。环境变量仅用于首次初始化或兼容尚未保存的部署。"""
import base64
import json
import os
import re
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Column, Integer, Text, update
from sqlalchemy.exc import IntegrityError

from . import github, reviewer
from .db import Base


class Settings(Base):
    # 单行保存，避免轮换凭据时 Worker 读到不同版本的地址和密钥。
    __tablename__ = "system_settings"
    id = Column(Integer, primary_key=True)
    version = Column(Integer, nullable=False)
    encrypted = Column(Text, nullable=False)


class Form(BaseModel):
    # 机密输入留空代表保留旧值。公开字段必须提交，避免漏传时扩大仓库范围。
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_max_length=4096)
    version: int = Field(ge=0)
    repositories: list[str] = Field(max_length=100)
    app_id: str = Field(pattern=r"^([0-9]{1,20})?$")
    bot_login: str = Field(max_length=100)
    webhook_url: str
    base_url: str
    model: str = Field(max_length=200)
    private_key: str = Field(default="", max_length=16384)
    webhook_secret: str = ""
    api_key: str = ""


SECRETS = ("private_key", "webhook_secret", "api_key")


def cipher():
    # 主密钥由部署环境单独保管。拒绝用管理员密码或默认常量兜底。
    try:
        return Fernet(base64.urlsafe_b64encode(bytes.fromhex(os.getenv("SETTINGS_ENCRYPTION_KEY", ""))))
    except ValueError:
        raise HTTPException(503, "请配置 64 位十六进制 SETTINGS_ENCRYPTION_KEY") from None


def stored(db, demo_cipher=None):
    # 真实任务和 Webhook 每次读取最新提交，连接测试不会写入这里。
    with db() as s:
        row = s.get(Settings, 1)
        if not row:
            return None
        try:
            return json.loads((demo_cipher or cipher()).decrypt(row.encrypted.encode()))
        except InvalidToken:
            # 不回退到旧凭据，防止密钥丢失后意外开放所有仓库。
            raise HTTPException(503, "配置解密失败，请检查部署密钥") from None


def initial(demo):
    if demo:
        # 禁止将部署环境的真实地址、私钥或仓库导入演示库。
        return dict(version=0, repositories=[], app_id="12345", bot_login="demo[bot]",
                    webhook_url="https://review.example.org/webhook", base_url="https://model.example.org/v1",
                    model="demo-model", private_key="demo", api_key="demo", webhook_secret="demo")
    path = os.getenv("GITHUB_PRIVATE_KEY_PATH")
    return dict(version=0, repositories=[], app_id=os.getenv("GITHUB_APP_ID", ""),
                bot_login=os.getenv("GITHUB_BOT_LOGIN", ""), webhook_url="",
                private_key=Path(path).read_text().strip() if path and Path(path).is_file() else "",
                webhook_secret=os.getenv("WEBHOOK_SECRET", ""), base_url=os.getenv("AI_BASE_URL", ""),
                api_key=os.getenv("AI_API_KEY", ""), model=os.getenv("AI_MODEL", ""))


def public(config):
    # 所有读写响应都经过同一个出口，页面只能得知凭据是否存在。
    return {("has_"+k if k in SECRETS else k): (bool(v) if k in SECRETS else v)
            for k, v in config.items()}


def allowed(config, repo):
    return not config or not config["repositories"] or repo.lower() in {r.lower() for r in config["repositories"]}


def merged(data, current, demo):
    try:
        result = Form.model_validate(data).model_dump()
    except ValueError:
        # Pydantic 的原始异常会包含输入值，不能直传给页面。
        raise HTTPException(400, "配置格式有误，请检查 App ID、仓库列表和字段长度") from None
    repos = result["repositories"]
    if any(not re.fullmatch(r"[a-zA-Z0-9-]{1,39}/[a-zA-Z0-9_.-]{1,100}", r)
           or r.split("/")[1] in (".", "..") for r in repos):
        raise HTTPException(400, "仓库格式应为 owner/repo")
    # 连接测试与真实审查使用相同的地址限制。换地址时不能转发原有密钥。
    if (result["base_url"].rstrip("/") != current["base_url"].rstrip("/")
            and current["api_key"] and not result["api_key"]):
        raise HTTPException(400, "修改模型地址时请重新输入 API Key")
    for name in ("base_url", "webhook_url"):
        if result[name]:
            try:
                reviewer.validate_base_url(result[name])
            except ValueError:
                raise HTTPException(400, "请填写有效的公网 HTTPS 地址，不能包含账号、查询参数或片段") from None
    if result["private_key"] and not demo:
        try:
            if not isinstance(load_pem_private_key(result["private_key"].encode(), None), RSAPrivateKey):
                raise ValueError
        except (ValueError, TypeError):
            raise HTTPException(400, "请提供 GitHub App 的 RSA PEM 私钥") from None
    for key in SECRETS:
        result[key] = result[key] or current[key]
    return result


def register_settings(api: APIRouter, db, demo):
    # 演示进程持有一次性密钥，随临时数据库一同销毁。
    key = Fernet(Fernet.generate_key()) if demo else None
    conflict = "配置已更新，请重新登录配置页加载最新版本"

    def read():
        return stored(db, key) or initial(demo)

    async def body(request: Request):
        # 避免框架在 422 中回显格式错误的私钥或令牌。
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "配置格式有误") from None
        if not isinstance(data, dict):
            raise HTTPException(400, "配置格式有误")
        return data

    def candidate(data=Depends(body)):
        current = read()
        if data.get("version") != current["version"]:
            raise HTTPException(409, conflict)
        return merged(data, current, demo)

    @api.get("/settings")
    def load():
        return public(read())

    @api.put("/settings")
    def save(config=Depends(candidate)):
        # 版本条件和写入在同一语句执行，也覆盖两个标签页同时首次保存的情况。
        prior = config["version"]
        config["version"] += 1
        encrypted = (key or cipher()).encrypt(json.dumps(config).encode()).decode()
        try:
            with db.begin() as s:
                if not prior:
                    s.add(Settings(id=1, version=1, encrypted=encrypted))
                elif not s.execute(update(Settings).filter_by(id=1, version=prior)
                                   .values(version=prior+1, encrypted=encrypted)).rowcount:
                    raise HTTPException(409, conflict)
        except IntegrityError:
            raise HTTPException(409, conflict) from None
        return public(config)

    @api.post("/settings/test/{kind}")
    def check(kind: str, config=Depends(candidate)):
        # 测试仅使用当前表单，既不保存，也不会修改 GitHub 上的配置。
        if kind not in ("github", "webhook", "model"):
            raise HTTPException(404)
        if demo:
            return {"message": "模拟测试完成，演示模式未连接外部服务"}
        try:
            return {"message": {"github": github.check_github, "webhook": github.check_webhook,
                                "model": reviewer.check_model}[kind](config)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @api.post("/settings/sync")
    def sync(data=Depends(body)):
        # 只同步已经落库的版本，禁止将未保存的密钥直接推到 GitHub。
        config = read()
        if not config["version"] or data.get("version") != config["version"]:
            raise HTTPException(409, conflict)
        if demo:
            return {"message": "模拟同步完成，未修改 GitHub"}
        try:
            return {"message": github.sync_webhook(config)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    # 仓库页面与配置页使用同一演示密钥，避免模拟配置误读生产环境。
    return read
