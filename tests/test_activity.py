"""从后台、Worker 和真实模型请求三个方向检验状态与规范。"""
from datetime import datetime, timedelta
import json

import httpx

from test_flow import AUTH, FakeGitHub, client, data, post
from app import pipeline
from app.db import CHINA


def status(api):
    return api.get("/api/agent", auth=AUTH).json()


def test_heartbeat_and_backlog(client):
    # HTTP 健康检查在线时，未收到任务进程的心跳也只能报告离线。
    assert client.get("/api/agent").status_code == 401
    assert status(client)["online"] is False
    from app.activity import heartbeat
    heartbeat(client.db)
    assert status(client)["online"] and not status(client)["jobs"]
    post(client)
    assert status(client)["queued"] == 1
    # 停止上报后不能永久显示为在线。
    heartbeat(client.db, (datetime.now(CHINA)-timedelta(minutes=2)).isoformat())
    assert not status(client)["online"]


def test_rule_snapshot_and_live_batches(client, monkeypatch):
    # 只替换 HTTP 传输，保留生成指令、处理分批和记录进度的正式流程。
    for key in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL"):
        monkeypatch.setenv(key, "https://model.invalid")
    saved = client.post("/api/rules", auth=AUTH, json=dict(
        title="租户隔离", content="每次查询必须校验组织边界", enabled=True)).json()
    client.post("/api/rules", auth=AUTH, json=dict(title="停用", content="不要出现", enabled=False))
    post(client)
    git = FakeGitHub()
    # 两个文件超过单批限制，确保进度和规范贯穿多个模型请求。
    git.files = lambda: [dict(filename=f"{n}.py", patch="@@ -0,0 +1 @@\n+"+"a"*14000) for n in range(2)]
    calls = []

    def ask(url, **kwargs):
        # 在第一批过程中编辑规范，同一轮的第二批必须继续使用旧版本。
        job, = status(client)["jobs"]
        calls.append((job, kwargs["json"]["messages"][0]["content"]))
        if len(calls) == 1:
            client.put("/api/rules/"+str(saved["id"]), auth=AUTH,
                       json=dict(title="租户隔离", content="新规定", enabled=True, version=1))
        content = json.dumps(dict(issues=[], checks=[], summary="已检查"))
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json=dict(choices=[dict(message=dict(content=content))]))

    monkeypatch.setattr(httpx, "post", ask)
    pipeline.process(client.db, 1, git)
    assert data(client)["runs"][0]["status"] == "completed"
    assert [j["completed"] for j, _ in calls] == [0, 1]
    for n, (job, prompt) in enumerate(calls):
        assert job["total"] == 2 and job["stage"] == "analyzing" and job["rule_count"] == 1
        assert job["files"] == [f"{n}.py"]
        assert "每次查询必须校验组织边界" in prompt and "不要出现" not in prompt
    # 完成后实时列表应清空。旧版规则可以在审查历史里追溯。
    assert not status(client)["jobs"] and status(client)["latest_id"] == 1
    assert client.get("/api/runs/1/rules", auth=AUTH).json()[0]["version"] == 1
    # 规范改变后，下一次推送重新覆盖整个 PR，不能只检查增量。
    post(client, "2", "synchronize", "b")
    git.head = "b"
    pipeline.process(client.db, 2, git)
    assert data(client)["runs"][0]["mode"] == "full"
    assert len(calls) == 4 and "新规定" in calls[-1][1]
    assert client.get("/api/runs/2/rules", auth=AUTH).json()[0]["version"] == 2


def test_demo_stages(client):
    # 回放应引用能从详情抽屉打开的 PR，不能插入正式运行中的任务。
    from app.demo import seed, replay
    seed(client.db)
    view = data(client)
    with client.db() as s:
        job, = replay(s, 15)["jobs"]
        assert job["stage"] == "analyzing" and job["completed"] < job["total"]
        deep, = replay(s, 28)["jobs"]
        assert deep["stage"] == "deepening" and deep["files"] and deep["completed"] == 3
        assert job["pr_id"] in [p["id"] for p in view["prs"]]
        assert not replay(s, 44)["jobs"]
        assert all(r["status"] == "completed" for r in view["runs"])
