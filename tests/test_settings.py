"""覆盖配置页的认证、凭据隔离以及实际事件入口。"""
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app import main, pipeline
from app.db import Run, connect

AUTH = ("admin", "local-admin")
URL = "/api/settings"
FORM = dict(version=0, repositories=["Team/Core"], app_id="12", bot_login="agent[bot]",
            webhook_url="https://review.example.org/webhook", webhook_secret="secret-hook",
            base_url="https://model.example.org/v1", model="test", api_key="secret-model")


@pytest.fixture()
def api(tmp_path, monkeypatch):
    # 使用独立数据库，确保第二次创建应用看到的是持久化配置。
    monkeypatch.setenv("ADMIN_PASSWORD", AUTH[1])
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "ab"*32)
    monkeypatch.delenv("GITHUB_PRIVATE_KEY_PATH", raising=False)
    db = connect("sqlite:///" + str(tmp_path / "test.db"))
    client = TestClient(main.create_app(db))
    client.db = db
    return client


@pytest.mark.parametrize("path,method", [("", "get"), ("", "put"), ("/test/model", "post"),
                                         ("/test/github", "post"), ("/test/webhook", "post"), ("/sync", "post")])
def test_login(api, path, method):
    # 请求体缺失也必须先鉴权，禁止匿名探测配置状态。
    for client in (api, TestClient(main.create_app(api.db, demo=True))):
        assert getattr(client, method)(URL+path).status_code == 401
    assert api.get(URL, auth=("admin", "demo-only")).status_code == 401


def test_persistence(api, tmp_path):
    result = api.put(URL, auth=AUTH, json=FORM)
    assert result.status_code == 200 and result.json()["has_api_key"]
    again = TestClient(main.create_app(api.db)).get(URL, auth=AUTH)
    assert again.json() == result.json() and again.headers["cache-control"] == "no-store"
    for value in ("secret-model", "secret-hook"):
        assert value not in result.text and value.encode() not in (tmp_path/"test.db").read_bytes()
    # 旧页面不可覆盖已轮换的凭据。更换模型地址也不允许携带旧 Key。
    assert api.put(URL, auth=AUTH, json=FORM).status_code == 409
    edited = dict(FORM, version=1, api_key="", webhook_secret="", model="second")
    for endpoint, method in [("", "put"), ("/test/model", "post")]:
        response = getattr(api, method)(URL+endpoint, auth=AUTH, json=dict(edited, base_url="https://other.org"))
        assert response.status_code == 400
    assert api.put(URL, auth=AUTH, json=edited).json()["has_webhook_secret"]


def test_invalid_no_echo(api):
    # 框架默认的校验异常包含原始输入，配置接口需要单独脱敏。
    for patch in (dict(repositories=["../.."]), dict(api_key=["secret-model"]), dict(webhook_url="http://test")):
        r = api.put(URL, auth=AUTH, json=dict(FORM, **patch))
        assert r.status_code == 400 and "secret-model" not in r.text
    assert api.post(URL+"/test/model", auth=AUTH, json=FORM, headers={"Sec-Fetch-Site":"same-site"}).status_code == 403


def test_live_settings(api, monkeypatch):
    assert api.put(URL, auth=AUTH, json=FORM).is_success

    def send(repo):
        # 签名使用刚才通过管理接口保存的密钥。
        raw = json.dumps(dict(action="opened", installation={"id": 4}, repository={"full_name":repo},
            pull_request=dict(number=5, state="open", user={"login":"dev"}, title="change", head={"sha":"sha"}))).encode()
        return api.post("/webhook", content=raw, headers={"x-github-event":"pull_request",
            "x-github-delivery":repo, "x-hub-signature-256":"sha256="+hmac.new(b"secret-hook", raw, "sha256").hexdigest()})

    assert send("team/ignored").json()["status"] == "ignored"
    assert send("team/core").status_code == 202
    seen = []

    # 观察实际领取任务时传给客户端的配置，不经过外部服务。
    def capture(*args, config):
        seen.append(config)
        raise RuntimeError
    monkeypatch.setattr(pipeline, "GitHub", capture)
    pipeline.process(api.db, 1)
    assert seen[0]["api_key"] == "secret-model"
    with api.db() as s:
        assert len(s.query(Run).all()) == 1


def test_probe_and_sync(api, monkeypatch):
    from app import github, reviewer
    # 探测使用未保存的表单，同步必须使用已提交的版本。
    events = []
    for module, name, kind in [(github, "check_github", "github"), (github, "check_webhook", "webhook"),
                               (reviewer, "check_model", "model")]:
        monkeypatch.setattr(module, name, lambda c: c["model"])
        result = api.post(URL+"/test/"+kind, json=FORM, auth=AUTH)
        assert result.json() == {"message":"test"}
    assert api.get(URL, auth=AUTH).json()["version"] == 0
    monkeypatch.setattr(github, "sync_webhook", lambda c: events.append(c["webhook_secret"]) or "ok")
    assert api.put(URL, json=FORM, auth=AUTH).is_success
    assert api.post(URL+"/sync", json={"version":0}, auth=AUTH).status_code == 409
    assert api.post(URL+"/sync", json={"version":1}, auth=AUTH).is_success
    assert events == ["secret-hook"]


def test_no_key_fallback(api, monkeypatch):
    # 缺少密钥时禁止写明文，错误的解密密钥也不能触发回退。
    monkeypatch.delenv("SETTINGS_ENCRYPTION_KEY")
    assert api.put(URL, auth=AUTH, json=FORM).status_code == 503
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "cc"*32)
    assert api.put(URL, auth=AUTH, json=FORM).is_success
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", "dd"*32)
    assert api.get(URL, auth=AUTH).status_code == 503
