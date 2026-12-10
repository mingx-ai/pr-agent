"""Portal 会话在数据库中共享，重启 API 后仍可验证和撤销。"""
import hmac
import os
import secrets
from hashlib import pbkdf2_hmac, sha256
from time import time

from fastapi import HTTPException, Request, Response
from sqlalchemy import BigInteger, Column, Text, delete, select

from .db import Base

WEEK = 7 * 86400


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    digest = Column(Text, primary_key=True)
    generation = Column(Text, nullable=False)
    proof = Column(Text, nullable=False)
    expires = Column(BigInteger, nullable=False)


def password(demo):
    return "demo-only" if demo else os.getenv("ADMIN_PASSWORD")


def cookie_name(request):
    # 外部 HTTPS 可能在代理层终止。仅开发机回环地址允许明文 HTTP。
    if request.url.scheme == "http" and request.url.hostname in {"localhost", "127.0.0.1", "::1"}:
        return "portal_session"
    return "__Host-portal_session"


def set_cookie(response, name, token, age):
    response.set_cookie(name, token, max_age=age, httponly=True, secure=name.startswith("__Host-"),
                        samesite="strict", path="/")


def from_portal(request):
    # 自定义请求头要求跨域脚本先通过预检，普通跨站表单无法构造。
    return (request.headers.get("x-portal-request") == "1"
            and request.headers.get("sec-fetch-site") not in {"same-site", "cross-site"})


def require_portal(request):
    if not from_portal(request):
        raise HTTPException(403)


def proof(token, secret):
    # 每次请求都校验当前密码与随机令牌的绑定，不在数据库保存可重放的 Cookie。
    return hmac.digest(token.encode(), secret.encode(), "sha256").hex()


def generation(secret, salt):
    # 独立部署可能没有配置加密密钥，仍用随机盐和慢哈希保护口令校验值。
    key = os.getenv("SETTINGS_ENCRYPTION_KEY", "").encode()
    material = hmac.digest(key, b"portal-session:" + secret.encode(), "sha256")
    return salt + pbkdf2_hmac("sha256", material, salt.encode(), 600000).hex()


def register_sessions(app, db, demo):
    # 改密重启时也要撤销未访问过的旧会话，避免回滚密码后旧 Cookie 再次生效。
    # 每个 API 进程首次登录时共用一个随机盐，普通请求不计算慢哈希。
    current = password(demo)
    stamp = None
    with db.begin() as s:
        for previous in s.scalars(select(AdminSession.generation).distinct()).all():
            if current and hmac.compare_digest(previous, generation(current, previous[:32])):
                stamp = previous
            else:
                s.execute(delete(AdminSession).where(AdminSession.generation == previous))

    @app.post("/api/session")
    def login(request: Request, response: Response, credentials: dict):
        nonlocal stamp, current
        require_portal(request)
        secret = password(demo)
        supplied = credentials.get("password")
        if (not secret or credentials.get("username") != "admin" or not isinstance(supplied, str)
                or not hmac.compare_digest(secret.encode(), supplied.encode(errors="surrogatepass"))):
            raise HTTPException(401, "管理员账号或密码错误")
        name = cookie_name(request)
        if stamp is None or current != secret:
            stamp = generation(secret, secrets.token_hex(16))
            current = secret
        old = request.cookies.get(name, "")
        token = secrets.token_urlsafe(32)
        now = int(time())
        with db.begin() as s:
            s.execute(delete(AdminSession).where((AdminSession.expires <= now) |
                                                (AdminSession.digest == sha256(old.encode()).hexdigest())))
            s.add(AdminSession(digest=sha256(token.encode()).hexdigest(), generation=stamp, proof=proof(token, secret),
                               expires=now + WEEK))
        response.headers["Cache-Control"] = "no-store"
        set_cookie(response, name, token, WEEK)
        return {"ok": True}

    @app.delete("/api/session")
    def logout(request: Request, response: Response):
        require_portal(request)
        name = cookie_name(request)
        token = request.cookies.get(name)
        if token:
            with db.begin() as s:
                s.execute(delete(AdminSession).where(AdminSession.digest == sha256(token.encode()).hexdigest()))
        response.headers["Cache-Control"] = "no-store"
        set_cookie(response, name, "", 0)
        return {"ok": True}


def authenticated(db, request, response, demo):
    name = cookie_name(request)
    token = request.cookies.get(name)
    if not token:
        return False
    if request.method != "GET":
        require_portal(request)
    secret = password(demo)
    now = int(time())
    # 状态轮询不能让无人操作的后台标签页永久续期。
    renew = (from_portal(request) and request.url.path != "/api/agent"
             and request.headers.get("x-portal-background") != "1")
    with db.begin() as s:
        row = s.get(AdminSession, sha256(token.encode()).hexdigest(), with_for_update=renew)
        if not row:
            return False
        if row.expires <= now or not secret or not hmac.compare_digest(row.proof, proof(token, secret)):
            s.delete(row)
            return False
        if renew:
            row.expires = now + WEEK
            set_cookie(response, name, token, WEEK)
    return True
