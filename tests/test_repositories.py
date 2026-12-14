"""用两个安装验证同步、入队、执行与仓库配置之间的边界。"""
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app import github, main, pipeline, repositories
from app.activity import Activity
from app.db import Pull, Run, connect
from app.rules import Rule

A = dict(github_id=71, name="Org/One", installation=10)
B = dict(github_id=72, name="Team/Two", installation=20)
URL = "/api/repositories"


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "test")
    monkeypatch.setenv("WEBHOOK_SECRET", "secret")
    monkeypatch.setenv("AI_MODEL", "global")
    # GitHub 返回完整清单，测试中可替换为撤销、重命名和失败响应。
    monkeypatch.setattr(github, "list_repositories", lambda config: [A, B], raising=False)
    db = connect("sqlite:///" + str(tmp_path / "repos.db"))
    with db.begin() as s:
        s.add_all([Rule(title="甲", content="规则一"), Rule(title="乙", content="规则二")])
    client = TestClient(main.create_app(db))
    client.db = db
    assert client.get(URL).status_code == 401
    client.auth = ("admin", "test")
    return client


def push(api, repo, sha="a"):
    # 两个安装使用相同的 PR 编号，必须由仓库身份隔离。
    raw = json.dumps(dict(action="opened", installation={"id":repo["installation"]},
        repository={"id":repo["github_id"],"full_name":repo["name"]}, pull_request=dict(
        number=1, state="open", title="test", user={"login":"dev"}, head={"sha":sha*40}))).encode()
    return api.post("/webhook", content=raw, headers={"x-github-event":"pull_request",
        "x-github-delivery":repo["name"]+sha, "x-hub-signature-256":"sha256="+hmac.new(
            b"secret",raw,"sha256").hexdigest()}).json()["status"]


def edit(api, row, **kwargs):
    fields = {k:row[k] for k in ("version","enabled","rule_ids")}
    return api.put(URL+"/"+str(row["id"]), json={**fields, **kwargs})


def test_repo_flow(api, monkeypatch):
    assert api.post(URL+"/sync").is_success
    one, two = api.get(URL).json()["items"]
    assert not one["enabled"] and not two["enabled"]
    assert "model" not in one and "default_model" not in api.get(URL).json()
    # 仓库接口不允许旧客户端写入独立模型。
    assert edit(api, one, model="custom").status_code == 422
    assert edit(api, one, enabled=True, rule_ids=[2]).is_success
    assert edit(api, one, enabled=True).status_code == 409
    assert edit(api, two, rule_ids=[999]).status_code == 400
    assert push(api, A) == "queued"
    assert push(api, B) != "queued"

    # 模拟升级前已存的仓库覆盖值。即使旧值还在，审查也应读取统一的系统配置。
    with api.db.begin() as s:
        s.get(repositories.Repository, one["id"]).model = "legacy"
    monkeypatch.setattr(pipeline, "stored", lambda db: {"model":"system-model","repositories":[]})
    # 在审查器入口核对全局模型与仓库规范，不发出真实网络请求。
    class Git:
        def pr(self):
            return dict(state="open", head={"sha":"a"*40})
        def files(self):
            return []
        def summary(self, *args, **kwargs):
            pass
    seen = []
    def review(*args, **kwargs):
        seen.append((kwargs["config"]["model"], [r["id"] for r in kwargs["rules"]]))
        return dict(issues=[], checks=[], partial=False, summary="ok", tokens=23)
    monkeypatch.setattr(pipeline.reviewer, "review", review)
    pipeline.process(api.db, 1, git=Git())
    assert seen == [("system-model", [2])]
    assert api.get(URL).json()["items"][0]["tokens"] == 23
    # 关闭后阻止已排队但尚未开始的审查，历史记录仍然保留。
    assert push(api, A, "b") == "queued"
    assert edit(api, api.get(URL).json()["items"][0], enabled=False).is_success
    pipeline.process(api.db, 2, git=Git())
    with api.db() as s:
        assert s.get(Run, 2).status == "stale"
        assert s.get(Activity, 1).rules[0]["id"] == 2


def test_reconcile(api, monkeypatch):
    assert api.post(URL+"/sync").is_success
    row = api.get(URL).json()["items"][0]
    assert edit(api, row, enabled=True, rule_ids=[]).is_success
    # 如果分页中途失败，保留上次完整授权清单和本地策略。
    def fail(config):
        raise ValueError("同步失败")
    monkeypatch.setattr(github, "list_repositories", fail)
    assert api.post(URL+"/sync").status_code == 502
    state = api.get(URL).json()
    assert state["error"] and state["items"][0]["enabled"]
    monkeypatch.setattr(github, "list_repositories", lambda c:[dict(A, name="Org/New")])
    assert api.post(URL+"/sync").is_success
    one, two = api.get(URL).json()["items"]
    assert one["name"] == "Org/New" and one["enabled"] and one["rule_ids"] == []
    assert not two["authorized"] and edit(api, two, enabled=True).is_error
    assert push(api, B) != "queued"


def test_unknown_before_sync(api):
    # 安装授权刚扩大时，即使首条 PR 先到也不能调用模型。
    assert push(api, A) != "queued"
    assert api.post(URL+"/sync").is_success
    assert not api.get(URL).json()["items"][0]["enabled"]


def test_migrate(api, tmp_path):
    # 在新版本创建同步状态前写入旧库数据，模拟首次升级。
    db = connect("sqlite:///" + str(tmp_path / "legacy.db"))
    with db.begin() as s:
        s.add(Pull(repo="Org/One", number=3, installation=10))
    # 旧部署已存在的仓库保留原审查行为。
    api = TestClient(main.create_app(db))
    api.auth = ("admin", "test")
    assert api.post(URL+"/sync").is_success
    one, two = api.get(URL).json()["items"]
    assert one["enabled"] and not two["enabled"]


def test_automatic_schedule(api, monkeypatch):
    # 频繁调用调度入口也只能触发一轮网络同步，手动同步不受间隔限制。
    calls = []
    monkeypatch.setattr(github, "list_repositories", lambda c: calls.append(c) or [A])
    repositories.synchronize(api.db, automatic=True)
    repositories.synchronize(api.db, automatic=True)
    assert len(calls) == 1
    assert api.post(URL+"/sync").is_success and len(calls) == 2


def test_failed_batch_and_retry(api, monkeypatch):
    api.post(URL+"/sync")
    row = api.get(URL).json()["items"][0]
    assert edit(api, row, enabled=True, rule_ids=[]).is_success
    assert push(api, A) == "queued"

    class Git:
        def pr(self):
            return dict(state="open", head={"sha":"a"*40})
        def files(self):
            # 两个较大的文件分别占用一批。
            return [dict(filename=f"{i}.py", patch="@@ -0,0 +1 @@\n+"+"a"*13000) for i in range(2)]
        def summary(self, *args, **kwargs):
            pass

    calls = []
    def reply(*args):
        calls.append(1)
        content = json.dumps(dict(issues=[], checks=[], summary="done"))
        # 第二批连续两次被截断。手动续审时仅需再请求第二批，四次计费都应保留。
        return dict(usage={"total_tokens":15}, choices=[dict(message={"content":content},
                    finish_reason="length" if len(calls) in (2, 3) else "stop")])
    monkeypatch.setattr(pipeline.reviewer, "_completion", reply)
    pipeline.process(api.db, 1, git=Git())
    item = api.get(URL).json()["items"][0]
    assert item["failed"] == 1 and item["tokens"] == 45
    assert api.post("/api/runs/1/retry").is_success
    pipeline.process(api.db, 1, git=Git())
    item = api.get(URL).json()["items"][0]
    assert item["completed"] == 1 and item["tokens"] == 60
    with api.db() as s:
        assert s.get(Activity, 1).rules == []


def test_reused_name(api, monkeypatch):
    # 新项目可能使用原来的名字和相同 PR 编号，旧报告不能归给它。
    api.post(URL+"/sync")
    row = api.get(URL).json()["items"][0]
    assert edit(api, row, enabled=True, rule_ids=[1]).is_success
    assert push(api, A) == "queued"
    monkeypatch.setattr(github, "list_repositories", lambda c:[dict(A, github_id=88)])
    assert api.post(URL+"/sync").is_success
    rows = api.get(URL).json()["items"]
    new = next(r for r in rows if r["authorized"])
    assert new["name"] == A["name"] and not new["enabled"]
    assert new["prs"] == 0 and new["rule_ids"] is None
    assert next(r for r in rows if r["id"] == row["id"])["prs"] == 1


def installation_event(api, action, delivery, secret=b"secret"):
    # 安装范围变更没有顶层 repository，仓库清单必须从 GitHub 重新获取。
    raw = json.dumps({"action":action, "installation":{"id":10}}).encode()
    return api.post("/webhook", content=raw, headers={"x-github-event":"installation_repositories",
        "x-github-delivery":delivery, "x-hub-signature-256":"sha256="+hmac.new(
            secret, raw, "sha256").hexdigest()})


def test_installation_resync(api, monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    # 即使设置了允许列表、刚完成过同步，增删授权也应立即刷新。
    monkeypatch.setattr(main, "stored", lambda db: {"repositories":[A["name"]], "webhook_secret":"secret"})
    remote, calls = [A], []
    monkeypatch.setattr(github, "list_repositories", lambda c: calls.append(1) or remote)
    assert api.post(URL+"/sync").is_success
    remote.append(B)
    assert installation_event(api, "added", "add").json()["status"] == "sync_requested"
    one, two = api.get(URL).json()["items"]
    assert two["authorized"] and not two["enabled"]
    assert edit(api, one, enabled=True).is_success
    # 重投不重复请求 GitHub，撤权会保留历史并关闭审查。
    assert installation_event(api, "added", "add").json()["status"] == "duplicate"
    remote.remove(A)
    assert installation_event(api, "removed", "remove").status_code == 202
    one = api.get(URL).json()["items"][0]
    assert not one["authorized"] and not one["enabled"]
    assert len(calls) == 3


def test_installation_event_guard(api, monkeypatch):
    # 无效签名及无关动作都不能触发网络访问。
    monkeypatch.setattr(github, "list_repositories", lambda c: pytest.fail("unexpected sync"))
    assert installation_event(api, "added", "invalid", b"wrong").status_code == 401
    assert installation_event(api, "other", "other").json()["status"] == "ignored"


def test_installation_sync_recovery(api, monkeypatch):
    # 模拟响应发出后服务重启，跳过后台任务。定时检查应立即补拉且只补一次。
    assert api.post(URL+"/sync").is_success
    monkeypatch.setattr(main.BackgroundTasks, "add_task", lambda *args, **kwargs: None)
    assert installation_event(api, "removed", "interrupted").status_code == 202
    calls = []
    monkeypatch.setattr(github, "list_repositories", lambda c: calls.append(1) or [A])
    repositories.synchronize(api.db, automatic=True)
    repositories.synchronize(api.db, automatic=True)
    assert len(calls) == 1
    assert not api.get(URL).json()["items"][1]["authorized"]


def test_inventory_metrics_only_for_current_page(api, monkeypatch):
    with api.db.begin() as s:
        for i in range(15):
            s.add(repositories.Repository(name=f"Org/API_{i:02}", enabled=i % 2 == 0))
        s.add(Pull(repo="org/api_14", number=1, id=1))
        s.add(Run(pr_id=1, status="completed", tokens=500))
    monkeypatch.setattr(repositories, "stored", lambda db: {"repositories":["Org/API_14"]})
    response = api.get(URL, params={"page": 4, "q": "org/api_"}).json()
    assert (response["page"], response["total"], response["count"], response["active"]) == (2, 15, 15, 1)
    assert len(response["items"]) == 3
    assert response["items"][-1]["tokens"] == 500
    assert api.get(URL, params={"q":"%", "page":1}).json()["items"] == []
    assert api.get(URL, params={"page":0}).status_code == 422
    assert len(api.get(URL).json()["items"]) == 15


@pytest.mark.parametrize("available", [True, False])
def test_installation_event_submits_to_isolated_worker_and_keeps_recovery_flag(api, monkeypatch, available):
    from kombu.exceptions import OperationalError
    from app import worker

    monkeypatch.setenv("REDIS_URL", "memory://")
    calls = []

    def submit(**options):
        calls.append(options)
        if not available:
            raise OperationalError("connection unavailable")

    monkeypatch.setattr(worker.sync_repositories, "apply_async", submit)
    monkeypatch.setattr(github, "list_repositories", lambda *_: pytest.fail("API must not fetch the catalog"))
    assert installation_event(api, "added", "queued").json()["status"] == "sync_requested"
    assert calls == [dict(expires=60, retry=False)]
    with api.db() as s:
        assert s.get(repositories.SyncState, 1).attempted_at == ""
