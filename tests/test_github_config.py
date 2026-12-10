"""通过真实签名和模拟 HTTP 验证管理页与 Worker 的凭据边界。"""
import json

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.github import GitHub, check_github, check_webhook, sync_webhook


@pytest.fixture
def app_config(monkeypatch):
    # 每次生成临时密钥，避免测试读取部署环境中的私钥。
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    config = dict(app_id="77", private_key=pem, bot_login="audit[bot]", repositories=["org/demo"],
                  webhook_url="https://agent.example/webhook", webhook_secret="my-secret")
    responses, calls = [], []

    def send(self, request):
        # 管理接口用应用 JWT，真正访问 PR 时只能带安装令牌。
        assert request.url.host == "api.github.com"
        token = request.headers["authorization"].removeprefix("Bearer ")
        if request.url.path.endswith("/pulls/1"):
            assert token == "scoped-token"
        else:
            assert jwt.decode(token, key.public_key(), algorithms=["RS256"])["iss"] == "77"
        calls.append((request.method, request.url.path, request.content))
        reply = responses.pop(0)
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    # 拦截全部出站请求，包括显式同步操作，绝不修改线上 App。
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return config, responses, calls


def test_runtime_and_repository_probe(app_config):
    config, responses, calls = app_config
    responses.extend([{"slug": "audit"}, {"id": 12, "permissions": {"pull_requests": "write",
                      "contents": "read"}}, {"token": "scoped-token"}, {"number": 1}])
    assert "1 个仓库" in check_github(config)
    # 仓库检查不创建访问令牌，更不会发评论。
    assert calls == [("GET", "/app", b""), ("GET", "/repos/org/demo/installation", b"")]
    api = GitHub(12, "org/demo", 1, config=config)
    assert api.bot == "audit[bot]" and api.pr()["number"] == 1


def test_webhook_read_and_explicit_sync(app_config):
    config, responses, calls = app_config
    remote = dict(url=config["webhook_url"], content_type="json", insecure_ssl="0", secret="***")
    responses.extend([remote, dict(remote, url="https://other.example/"), remote])
    # GitHub 返回的密钥是掩码，不能把配置检查当作端到端投递成功。
    assert "投递" in check_webhook(config)
    with pytest.raises(ValueError, match="地址"):
        check_webhook(config)
    assert calls == [("GET", "/app/hook/config", b"")] * 2
    assert "同步" in sync_webhook(config)
    assert calls[-1][:2] == ("PATCH", "/app/hook/config")
    assert json.loads(calls[-1][2]) == dict(remote, secret="my-secret")


def test_safe_errors(app_config):
    config, responses, calls = app_config
    responses.extend([{"slug": "audit"}, httpx.Response(404, text="my-secret")])
    with pytest.raises(ValueError, match="404") as error:
        check_github(config)
    assert "my-secret" not in str(error.value)
    # 私钥解析失败时不能把输入内容或底层错误传给浏览器。
    with pytest.raises(ValueError, match="私钥") as error:
        check_webhook(dict(config, private_key="secret-text"))
    assert "secret-text" not in str(error.value) and len(calls) == 2


def test_probe_reports_missing_permissions_and_does_not_follow_redirects(app_config):
    config, responses, calls = app_config
    # 安装已存在，但只有读取权限时无法提交代码审查。
    responses.extend([{"slug": "audit"}, {"permissions": {"pull_requests": "read"}},
                      httpx.Response(301, headers={"Location": "https://other.example/"})])
    with pytest.raises(ValueError, match="org/demo"):
        check_github(config)
    with pytest.raises(ValueError, match="301"):
        check_webhook(config)
    # 即使接收到跳转指令，也不能把 App JWT 发到第二个域名。
    assert len(calls) == 3


def test_rejects_incomplete_or_insecure_sync(app_config):
    config, _, calls = app_config
    # 空签名密钥可能清除远端的签名保护，不能作为同步请求发出。
    for invalid in [dict(webhook_secret=""), dict(webhook_url="http://agent.example/")]:
        with pytest.raises(ValueError, match="签名密钥"):
            sync_webhook(dict(config, **invalid))
    assert not calls
