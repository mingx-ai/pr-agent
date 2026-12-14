"""离线贯通两轮审查，只在 HTTP 传输边界替换 GitHub 和模型服务。"""
import base64
import hmac
import json

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app import main, pipeline
from app.db import connect


def test_signed_push_fixes_existing_review_without_duplicate_comment(tmp_path, monkeypatch):
    # 每次使用独立私钥和数据库，确保不会读取开发环境中的应用凭据或历史任务。
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    # 让客户端按部署时的路径读取 PEM，覆盖私钥加载和签名过程。
    pem = tmp_path / "app.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    # 分开使用管理密码、签名密钥、安装令牌和模型密钥，能发现跨服务误用。
    bot = {"login": "audit[bot]"}
    for name, value in dict(GITHUB_PRIVATE_KEY_PATH=str(pem), GITHUB_APP_ID="17",
                            GITHUB_BOT_LOGIN=bot["login"], ADMIN_PASSWORD="admin-test",
                            WEBHOOK_SECRET="hook", AI_BASE_URL="https://model.invalid/v1",
                            AI_API_KEY="model-key", AI_MODEL="test").items():
        monkeypatch.setenv(name, value)

    # 两轮 PR 文件均相对目标分支新增一行，只有 compare 接口能看到旧代码被替换。
    first, second = "a" * 40, "b" * 40
    before, after = "return total / count()", "return total / count() if count() else 0"
    tree, blob = "c"*40, "d"*40
    source = b"def count():\n    return len(items)\n"
    # 旧侧和新侧都只有第一行，证据逐字取自新侧。
    delta = f"@@ -1 +1 @@\n-{before}\n+{after}"
    # 保存真实发出的正文。读回行评和更新摘要时只返回之前实际创建的内容。
    comments, summaries = [], []
    pr = dict(number=3, state="open", user={"login": "dev"}, title="计算比例", changed_files=1)

    def send(self, request):
        # GET 请求没有 JSON 正文，写操作读取客户端实际序列化后的字节。
        auth = request.headers["authorization"]
        path = request.url.path
        payload = json.loads(request.content) if request.content else {}
        if request.url.host == "model.invalid":
            # 从真实请求提取复核 ID，验证问题从数据库回到模型时仍可关联。
            assert path == "/v1/chat/completions" and auth == "Bearer model-key"
            messages = payload["messages"]
            data = json.loads(messages[-1]["content"])
            if isinstance(data, list):
                # 初审和增量复核只发送本批的变更。
                item, = data
                assert item["reportable"] == [1]
            if isinstance(data, dict):
                # 只有初次审查的高风险发现触发工具调用。
                assert head == first and payload["max_tokens"] == 4096
                if len(messages) == 2:
                    assert data["files"] == ["helpers.py"] and data["candidates"]["1"]["rule"] == "division"
                    result = dict(action="query", queries=[dict(tool="search_code", symbol="count")])
                else:
                    assert len(messages) == 4 and data["results"][0][0]["lines"][1] == [2, "    return len(items)"]
                    proof = dict(path="helpers.py", target="ratio.py", line=1, quote="def count():", symbol="count")
                    result = dict(action="finish", evidence=[proof], dismissed=[], issues=[], checks=[])
            elif head == first:
                # 首次发现必须锚定 GitHub 补丁中的新增行。
                assert not item["previous"]
                issue = dict(path="ratio.py", line=1, snippet=before, rule="division",
                             severity="high", type="bug", title="除零", description="分母可能为零",
                             suggestion="检查分母")
                result = dict(summary="发现风险", issues=[issue], checks=[])
            else:
                # 如果误发了全量 PR，旧侧删除行不在补丁里，无法核验修复依据。
                assert item["patch"] == delta.replace("\n+", "\n+[1] ")
                # 复核时仍需提供上轮原文，不能用新代码覆盖历史证据。
                old, = item["previous"]
                assert old["snippet"] == before
                check = dict(id=old["id"], verdict="fixed", evidence=after, reason="已检查分母")
                result = dict(summary="已复核", issues=[], checks=[check])
            # 模型正文需要经过兼容接口的外层解析和审查器的 JSON 校验。
            choice = dict(finish_reason="stop", message={"content": json.dumps(result)})
            # 服务端用量应原样进入每轮统计，避免把两轮用量相加后写回。
            return httpx.Response(200, json=dict(choices=[choice], usage={"total_tokens": 31}))

        # 校验实际签发的应用 JWT，后续仓库请求只接受安装令牌。
        assert request.url.host == "api.github.com"
        # 安装编号取自事件，应用编号来自本地配置，两者不能混用。
        if path == "/app/installations/12/access_tokens":
            claims = jwt.decode(auth.removeprefix("Bearer "), key.public_key(), algorithms=["RS256"])
            assert claims["iss"] == "17"
            return httpx.Response(201, json={"token": "installation"})
        assert auth == "Bearer installation"
        # 未声明的调用直接失败，避免意外向网络发送任何请求。
        route = request.method, path.removeprefix("/repos/org/demo")
        if route == ("GET", "/pulls/3"):
            return httpx.Response(200, json=pr)
        if route == ("GET", "/git/commits/" + first):
            return httpx.Response(200, json=dict(sha=first, tree={"sha": tree}))
        if route == ("GET", "/git/trees/" + tree):
            entry = dict(type="blob", path="helpers.py", size=len(source), sha=blob, mode="100644")
            return httpx.Response(200, json=dict(sha=tree, truncated=False, tree=[entry]))
        if route == ("GET", "/git/blobs/" + blob):
            return httpx.Response(200, json=dict(sha=blob, size=len(source), encoding="base64",
                                                content=base64.b64encode(source).decode()))
        if route == ("GET", "/pulls/3/files"):
            # 当前文件中只有最新版本的代码。
            code = before if head == first else after
            return httpx.Response(200, json=[dict(filename="ratio.py", patch=f"@@ -0,0 +1 @@\n+{code}")])
        if route == ("GET", f"/compare/{first}...{second}"):
            # 仅允许从第一轮提交向第二轮比较，反向比较会把修复误判为引入。
            return httpx.Response(200, json=dict(status="ahead", files=[dict(filename="ratio.py", patch=delta)]))
        if route == ("POST", "/pulls/3/reviews"):
            # 绑定首轮 SHA，防止增量复核意外重新发布旧问题。
            assert payload["commit_id"] == first and payload["event"] == "COMMENT"
            line, = payload["comments"]
            assert (line["path"], line["line"], line["side"]) == ("ratio.py", 1, "RIGHT")
            # 行评编号与 review 编号不同，后台必须关联可以回复的行评。
            comments.append(dict(line, user=bot, id=88, html_url="https://github.com/org/demo/pull/3#r88"))
            return httpx.Response(201, json={"id": 42})
        # 创建 review 和读取评论使用不同端点，后者才有行评 ID。
        if route in (("GET", "/pulls/3/comments"), ("GET", "/pulls/3/reviews/42/comments")):
            return httpx.Response(200, json=comments)
        if route == ("GET", "/issues/3/comments"):
            # 顶部摘要属于 PR 的普通讨论，与代码行上的审查评论分开存储。
            return httpx.Response(200, json=summaries)
        if route == ("POST", "/issues/3/comments"):
            summaries.append(dict(payload, id=99, user=bot))
            return httpx.Response(201, json=summaries[-1])
        if route == ("PATCH", "/issues/comments/99"):
            # 第二轮应更新已有摘要，不能额外创建一条讨论。
            summaries[0].update(payload)
            return httpx.Response(200, json=summaries[0])
        raise AssertionError(route)

    # TestClient 走进程内 ASGI 传输，只有应用发出的外部请求经过上述拦截。
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    db = connect("sqlite:///" + str(tmp_path / "integration.db"))
    # 使用文件库，让请求线程与当前线程中的任务共享已提交数据。
    with TestClient(main.create_app(db)) as api:
        def dashboard():
            return api.get("/api/dashboard", auth=("admin", "admin-test")).json()

        for action, head in [("opened", first), ("synchronize", second)]:
            # GitHub 接口和签名事件指向同一提交，执行期间保持该版本不变。
            pr["head"] = {"sha": head}
            raw = json.dumps(dict(action=action, pull_request=pr, repository={"full_name": "org/demo"},
                                  installation={"id": 12})).encode()
            # 直接签名发送的字节，不能在签名之后重新序列化。
            headers = {"X-GitHub-Delivery": action, "X-GitHub-Event": "pull_request",
                       "X-Hub-Signature-256": "sha256=" + hmac.new(b"hook", raw, "sha256").hexdigest()}
            response = api.post("/webhook", content=raw, headers=headers)
            assert response.status_code == 202 and response.json()["status"] == "queued"
            # 通过看板取得真实任务 ID，同步执行 Worker 入口以免依赖外部消息队列。
            queued, = [run for run in dashboard()["runs"] if run["status"] == "queued"]
            pipeline.process(db, queued["id"])
            view = dashboard()
            # 任务异常由流水线记录在数据库，入口正常返回不代表审查成功。
            run = view["runs"][0]
            assert run["status"] == "completed", run["error"]
            assert run["head"] == head and run["tokens"] == (93 if head == first else 31)
            # 任意一轮多建问题、丢失行评关联或重复发布均应失败。
            issue, = view["issues"]
            assert issue["comment_id"] == 88 and len(comments) == len(summaries) == 1
            assert view["comments"][0]["issue_id"] == issue["id"]
            if head == first:
                assert run["mode"] == "full" and issue["status"] == "open"
                assert "helpers.py:1" in run["summary"] and "return len(items)" not in run["summary"]
                assert "除零" in view["comments"][0]["body"]
            else:
                # 同时验证看板、历史记录与 GitHub 摘要，避免只更新一端。
                assert run["mode"] == "incremental" and issue["status"] == "fixed"
                assert [h["status"] for h in view["history"]] == ["fixed", "open"]
                assert second[:8] in summaries[0]["body"] and "已修复 1" in summaries[0]["body"]
