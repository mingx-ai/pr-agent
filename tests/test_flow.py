"""用真实签名和数据库贯穿入口、Worker 与后台，外部网络由测试替身隔离。"""
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app import main, pipeline
from app.db import connect

# 分别配置回调签名和后台认证，覆盖两个独立的访问入口。
SECRET = "test-webhook"
AUTH = ("admin", "local-admin")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # 每个测试独占数据库，避免旧记录令去重测试意外通过。
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("ADMIN_PASSWORD", AUTH[1])
    # 文件库让请求线程和同步执行的 Worker 能读到彼此已提交的数据。
    # 这里不验证 PostgreSQL 的行锁或多个 Worker 之间的竞争。
    db = connect("sqlite:///" + str(tmp_path / "test.db"))
    with TestClient(main.create_app(db)) as api:
        # 保留同一个会话工厂，让测试可以在两次请求之间处理已入库任务。
        api.db = db
        yield api


def post(api, delivery="1", action="opened", head="a", event="pull_request", **extra):
    # 固定仓库和 PR 编号，让不同投递始终命中同一条 PR 记录。
    # 用单个字符代表版本，构造请求和模拟远端时都扩展到四十位。
    # 评论、讨论和目标分支变更等事件的专属字段由调用方补充。
    # 先序列化再签名，防止验签使用重排后的 JSON。
    body = json.dumps(dict(action=action, installation={"id": 7},
        repository={"full_name": "team/repo"}, pull_request=dict(
            number=12, title="改进检索", user={"login": "dev"}, head={"sha": head*40},
            state="closed" if action == "closed" else "open"), **extra)).encode()
    # 投递编号放在请求头，正文相同的两次投递仍可以分别记账。
    signature = hmac.new(SECRET.encode(), body, "sha256").hexdigest()
    return api.post("/webhook", content=body, headers={"X-GitHub-Event": event,
        "X-GitHub-Delivery": delivery, "X-Hub-Signature-256": "sha256="+signature})


def data(api):
    # 从管理员实际看到的接口取值，同时检查事务提交和响应序列化。
    return api.get("/api/dashboard", auth=AUTH).json()


class FakeGitHub:
    # 在测试中明确区分平台的当前 SHA 和 Webhook 中的旧 SHA。
    head = "a"
    # 统计发布次数的用例会在实例上重置列表，以隔离其他用例的写入。
    published = []
    def pr(self):
        return {"head": {"sha": self.head*40}, "state": "open"}

    def files(self):
        # 这里只验证流水线的控制流程，真实补丁解析由集成测试覆盖。
        return [{"filename": "search.py"}]

    def compare(self, old, head):
        # 用可辨认的占位值区分比较结果和全量文件列表。
        return [{"filename": "search.py", "patch": "delta"}]

    def publish(self, head, issues):
        # 记录每次提交的问题，数据库去重成功也可能发生远端重复发布。
        self.published.extend(issues)
        # 固定根评论编号供回复事件引用，仅适用于单条问题的场景。
        return {i["id"]: dict(id=88, html_url="https://github.com/team/repo/pull/12#r88",
                               body="review") for i in issues}

    def summary(self, body, head):
        # 即使没有新增行评，摘要也必须针对远端的当前版本。
        assert head == self.head*40


def model(files, previous, delta):
    # 直接提供审查器校验后的结构，避免依赖模型的随机输出。
    # 第二次提交保留同一条问题，第三次才给出修复证据。
    item = dict(path="search.py", line=8, snippet="query(input)", rule="unsafe-query",
                type="security", title="输入未绑定", description="说明", suggestion="使用参数", severity="high")
    # 留空复核列表，验证缺少结论时旧问题不会被自动关闭。
    return dict(issues=[item], checks=[], partial=False, summary="检查完成", tokens=12)


def test_access_and_duplicates(client):
    # 未认证的读取和未签名的写入都应在接触业务数据之前被拒绝。
    assert client.get("/api/dashboard").status_code == 401
    assert client.post("/webhook", content=b"{}").status_code == 401
    assert post(client).status_code == 202
    # 先重放同一次投递，再以新的投递编号发送同一版本。
    post(client)
    post(client, "2")
    view = data(client)
    assert len(view["prs"]) == len(view["runs"]) == 1
    # 第二个编号需要留痕，重复使用第一个编号则不增加事件数。
    assert len(view["events"]) == 2


def test_lifecycle(client):
    git = FakeGitHub()
    git.published = []
    post(client)
    pipeline.process(client.db, 1, git, model)
    assert data(client)["runs"][0]["status"] == "completed"
    # 回复有自己的编号，关联问题时需要追溯到机器人发布的根评论。
    # 回复和手动关闭线程均不能替代代码验证。
    post(client, "2", "created", event="pull_request_review_comment",
         comment={"id": 89, "in_reply_to_id": 88, "body": "我看看", "user": {"login": "dev"}})
    post(client, "3", "resolved", event="pull_request_review_thread", thread={"comments": [{"id": 88}]})
    view = data(client)
    # 同时检查讨论标志和风险状态，防止把两套状态错误绑定。
    assert view["issues"][0]["thread_resolved"] and view["issues"][0]["status"] == "open"
    assert any(c["body"] == "我看看" for c in view["comments"])
    # 同一问题跨提交去重，摘要仍会刷新。
    git.head = "b"
    post(client, "4", "synchronize", "b")
    pipeline.process(client.db, 2, git, model)
    # 远端发布次数与本地问题数分开验证，任一侧重复都应失败。
    assert len(git.published) == 1
    assert len(data(client)["issues"]) == 1

    def fixed(files, previous, delta):
        # 复核必须收到上次发现的问题 ID 和本次增量，才能更新原记录。
        assert delta[0]["patch"] == "delta" and previous[0]["id"] == 1
        return dict(issues=[], checks=[dict(id=1, verdict="fixed", reason="已绑定参数")],
                    partial=False, summary="已复核", tokens=10)
    git.head = "c"
    post(client, "5", "synchronize", "c")
    pipeline.process(client.db, 3, git, fixed)
    view = data(client)
    assert view["issues"][0]["status"] == "fixed"
    # 轮次记录每次执行，问题历史至少要保留首次发现和确认修复。
    assert len(view["runs"]) == 3 and len(view["history"]) >= 2
    # 若复核有遗漏，管理员仍能手动重新打开同一问题。
    assert client.post("/api/issues/1/status", auth=AUTH,
                       json={"status": "open", "reason": "仍有遗漏",
                             "updated_at": view["issues"][0]["updated_at"]}).is_success
    assert data(client)["issues"][0]["status"] == "open"


def test_stale_and_failure(client):
    # 过期任务不发评论，模型异常不计入成功。
    post(client)
    git = FakeGitHub()
    # 模拟远端已经更新、本地还没有收到下一次推送通知的时间窗口。
    git.head = "b"
    pipeline.process(client.db, 1, git, model)
    assert data(client)["runs"][0]["status"] == "stale"
    post(client, "2", "synchronize", "b")
    def fail(*args):
        # 以易于搜索的字符串模拟上游异常中可能包含的密钥。
        raise RuntimeError("secret-value")
    pipeline.process(client.db, 2, git, fail)
    view = data(client)
    assert any(r["status"] == "failed" for r in view["runs"])
    # 整份看板都要检查，异常原文还可能通过其他字段泄漏。
    assert "secret-value" not in str(view)


def test_publication_retry(client):
    # 行评成功而总结失败，重试不得再次问模型或发布行评。
    git = FakeGitHub()
    git.published = []
    post(client)
    def crash(*args, **kwargs):
        raise TimeoutError()
    # 只在最后一步注入超时，让行评和问题关联先持久化。
    git.summary = crash
    pipeline.process(client.db, 1, git, model)
    assert data(client)["runs"][0]["status"] == "failed"
    assert client.post("/api/runs/1/retry", auth=AUTH).is_success
    # 移除实例上的故障函数，恢复类中正常的摘要接口。
    del git.summary
    # 把同一个异常函数传给模型，重试若重新分析就无法完成。
    pipeline.process(client.db, 1, git, crash)
    assert data(client)["runs"][0]["status"] == "completed"
    # 重试复用原任务，远端应始终只有第一次发出的行评。
    assert len(git.published) == 1


def test_push_during_review(client):
    git = FakeGitHub()
    post(client)
    def push(*args):
        # 模型还在生成结果时开发者已经推送新版本。
        git.head = "b"
        post(client, "2", "synchronize", "b")
        # 仍然返回有效问题，确保旧结果被丢弃是版本检查的作用。
        return model(*args)
    pipeline.process(client.db, 1, git, push)
    view = data(client)
    # 看板按任务编号倒序展示，最新一轮尚未被 Worker 领取。
    assert [r["status"] for r in view["runs"]] == ["queued", "stale"]
    # 如果先写问题再标记任务过期，后台仍会看到过时风险。
    assert not view["issues"]


def test_dispatch(client):
    # 用列表收集调度器送往队列的参数，无需启动 Redis 或 Celery。
    from app.worker import dispatch
    post(client)
    received = []
    dispatch(client.db, received.append)
    # 消息只携带任务编号，Worker 在执行时再从数据库读取内容。
    assert received == [1]


def test_partial_then_full(client):
    # B 的增量已经把行号后移。若 C 再次应用 A 到 C 的偏移，就会错位。
    git = FakeGitHub()
    post(client)
    pipeline.process(client.db, 1, git, model)
    git.head = "b"
    post(client, "2", "synchronize", "b")
    # 在原第八行之前插入一行，现有问题应随源码移动到第九行。
    git.compare = lambda *_: [{"filename": "search.py", "patch": "@@ -1 +1,2 @@\n keep\n+new"}]
    # 部分完成的轮次也会更新位置，即使模型没有重新报告这条问题。
    pipeline.process(client.db, 2, git, lambda *args: dict(model(*args), partial=True, issues=[]))
    assert data(client)["issues"][0]["line"] == 9
    git.head = "c"
    post(client, "3", "synchronize", "c")
    # B 到 C 并未再次插行；复核比较必须从已迁移的 B 开始。
    def compare(old, head):
        assert (old, head) == ("b"*40, "c"*40)
        return []
    git.compare = compare
    pipeline.process(client.db, 3, git, lambda *args: dict(model(*args), issues=[]))
    view = data(client)
    # 全量回退既要覆盖上轮遗漏，也要避免重复套用同一段行号偏移。
    assert view["runs"][0]["mode"] == "full"
    assert view["issues"][0]["line"] == 9


def test_dismissed_during_failure(client):
    # 管理员可在发布暂时不可用时排除误报，恢复后必须尊重该决定。
    git = FakeGitHub()
    post(client)
    # 在首条行评写出前失败，保留已分析但没有远端评论编号的问题。
    git.publish = lambda *_: 1/0
    pipeline.process(client.db, 1, git, model)
    assert client.post("/api/issues/1/status", auth=AUTH,
                       json={"status": "dismissed", "updated_at": data(client)["issues"][0]["updated_at"]}).is_success
    # 重试期间故障函数仍在，若沿用旧发布清单就会再次失败。
    assert client.post("/api/runs/1/retry", auth=AUTH).is_success
    pipeline.process(client.db, 1, git, model)
    assert data(client)["runs"][0]["status"] == "completed"


def test_out_of_order(client):
    # 即使回调按相反顺序送达，也必须审查 GitHub 仍然指向的版本。
    git = FakeGitHub()
    git.head = "b"
    # 回调没有可供比较的更新时间，晚到的旧版本会暂时成为本地记录。
    post(client, "1", "synchronize", "b")
    post(client, "2", "synchronize", "a")
    pipeline.process(client.db, 1, git, model)
    pipeline.process(client.db, 2, git, model)
    view = data(client)
    # 校准后的 PR 记录应继续指向远端版本，不能被第二个任务改回。
    assert view["prs"][0]["head"] == "b"*40
    # 编号更大的任务对应较旧提交，状态顺序与真实提交顺序相反。
    assert [r["status"] for r in view["runs"]] == ["stale", "completed"]


def test_retarget(client):
    # 改标题不用再花模型费用。改合并目标会改变本次 PR 的完整差异。
    git = FakeGitHub()
    post(client)
    pipeline.process(client.db, 1, git, model)
    # 两个事件都使用 edited，必须根据变更字段决定是否创建任务。
    post(client, "2", "edited", changes={"title": {"from": "旧标题"}})
    assert len(data(client)["runs"]) == 1
    # 源提交保持不变，目标分支变化后仍需绕过相同提交的去重逻辑。
    post(client, "3", "edited", changes={"base": {"ref": {"from": "dev"}}})
    assert len(data(client)["runs"]) == 2
    pipeline.process(client.db, 2, git, model)
    # 两个相同源提交之间没有增量，必须重新读取相对新目标的全部变更。
    assert data(client)["runs"][0]["mode"] == "full"
