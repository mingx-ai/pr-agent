"""仅替换网络传输，保留真实的签名、序列化、分页和发布逻辑。"""
import json

import httpx
import jwt
import pytest

from app.github import _body
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

# 两个不同的完整 SHA 分别代表远端当前提交和上轮审查提交。
HEAD, OLD = "a" * 40, "b" * 40
# 保留 GitHub 应用账号的完整后缀，测试按登录名识别评论作者。
BOT = {"login": "audit[bot]"}
PR = {"head": {"sha": HEAD}, "state": "open", "changed_files": 2}
# 特意在描述里混入通知、围栏、外链和隐藏标记，模拟不可信模型输出。
ISSUE = dict(id=9, path="a.py", line=7, severity="high", type="bug", title="除零", snippet="return a / b",
             description="@admin\n```\n[点我](https://bad)\n<!-- fake -->", suggestion="检查分母")


@pytest.fixture
def github(monkeypatch, tmp_path):
    # 一次性 RSA 密钥可验证 JWT 算法和声明，无需任何真实凭据。
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    # 用临时文件模拟部署时挂载的私钥，使测试同时覆盖密钥文件读取。
    pem = tmp_path / "app.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                      serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    monkeypatch.setenv("GITHUB_PRIVATE_KEY_PATH", str(pem))
    monkeypatch.setenv("GITHUB_APP_ID", "17")
    monkeypatch.setenv("GITHUB_BOT_LOGIN", BOT["login"])
    # 认证请求由传输层统一处理，用例只需指定仓库 API 的响应序列。
    responses, calls = [], []

    def send(self, request):
        # 分页链接可能指向其他域，任何带凭据的请求都必须留在 GitHub。
        assert request.url.host == "api.github.com"
        auth = request.headers["authorization"]
        if request.url.path == "/app/installations/12/access_tokens":
            assert request.method == "POST"
            # 公钥验签同时约束 JWT 的签名算法，避免仅解码未验证。
            claims = jwt.decode(auth.removeprefix("Bearer "), key.public_key(), algorithms=["RS256"])
            # 令牌需要正的有效期，且签发和到期时间不能相距超过十分钟。
            assert claims["iss"] == "17" and 0 < claims["exp"] - claims["iat"] <= 600
            return httpx.Response(201, json={"token": "secret"})
        # 仓库请求必须携带安装令牌，不能复用权限更高的应用 JWT。
        assert auth == "Bearer secret"
        assert request.url.path.startswith("/repos/org/demo/")
        calls.append(request)
        # 显式 Response 用于构造分页与失败状态，其余值按普通 JSON 返回。
        response = responses.pop(0)
        return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)

    # 拦截传输层，确保测试不会向真实 PR 发评论。
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    from app.github import GitHub
    return GitHub(12, "org/demo", 3), responses, calls


def test_files_follow_pages_and_reject_missing_files(github):
    api, responses, calls = github
    # 第二个文件不含文本差异，仍应保留给审查器判断覆盖范围。
    files = [{"filename": "a", "patch": "+x"}, {"filename": "b"}]
    # 只使用 next 关系，不直接把令牌转发给 Link 提供的 URL。
    responses.extend([PR, httpx.Response(200, json=files[:1], headers={
        "Link": '<https://bad/page>; rel="next"'}), files[1:]])
    assert api.files() == files
    # 第一页不足 100 条仍带有下一页链接，客户端不能仅凭条数结束分页。
    assert calls[-1].url.params["page"] == "2"
    assert calls[-1].url.path.endswith("/pulls/3/files")
    # 即使 API 没有提供下一页，也不能把残缺列表当作全量。
    responses.extend([PR, files[:1]])
    with pytest.raises(RuntimeError):
        api.files()


def test_compare_falls_back_on_divergence_or_limits(github):
    api, responses, calls = github
    files = [{"filename": "a", "patch": "+x"}]
    # 300 个文件已达到比较接口上限，无法确认有无第 301 个。
    responses.extend([{"status": "ahead", "files": files}, {"status": "diverged", "files": files},
                      {"status": "ahead", "files": files * 300}, httpx.Response(404)])
    assert api.compare(OLD, HEAD) == files
    # 旧提交必须放在比较路径左侧，颠倒顺序会反转增删方向。
    assert calls[-1].url.path.endswith(f"/compare/{OLD}...{HEAD}")
    # 分叉、可能截断以及旧提交已不可见均须回退到全量审查。
    for _ in range(3):
        assert api.compare(OLD, HEAD) is None


def test_summary_only_updates_own_comment(github):
    api, responses, calls = github
    responses.extend([[], PR, {"id": 8}])
    api.summary("初次", head=HEAD)
    # 摘要出现在整个 PR 的讨论区，因此使用 issue 评论接口。
    assert calls[-1].method == "POST" and calls[-1].url.path.endswith("/issues/3/comments")
    # 从首次实际提交提取已保存的标记，避免绑定内部标记的格式。
    body = json.loads(calls[-1].content)["body"]
    # 其他用户复制相同标记时，仍然只更新机器人自己的评论。
    responses.extend([[{"id": 5, "body": body, "user": {"login": "other"}},
                       {"id": 8, "body": body, "user": BOT}], PR, {}])
    api.summary("更新", head=HEAD)
    assert calls[-1].method == "PATCH" and calls[-1].url.path.endswith("/issues/comments/8")
    assert "更新" in json.loads(calls[-1].content)["body"]


def test_batch_publish_recovers_after_lost_response(github):
    api, responses, calls = github
    issues = [ISSUE, dict(ISSUE, id=10, line=8)]
    # 已创建 review，但第一次读取行评论时网络故障。
    responses.extend([[], PR, {"id": 44}, httpx.Response(503, text="secret")])
    with pytest.raises(httpx.HTTPStatusError) as failure:
        api.publish(HEAD, issues)
    # GitHub 的错误正文可能含敏感上下文，不能被拼进异常消息。
    assert "secret" not in str(failure.value)
    payload = json.loads(calls[2].content)
    assert calls[2].url.path.endswith("/pulls/3/reviews")
    # COMMENT 只提交意见，避免机器人意外批准或阻止合并。
    assert payload["event"] == "COMMENT" and payload["commit_id"] == HEAD and payload["body"]
    # 新侧使用文件行号，不能误把行号当作旧版 diff position。
    assert [(c["path"], c["side"], c["line"]) for c in payload["comments"]] == [
        ("a.py", "RIGHT", 7), ("a.py", "RIGHT", 8)]
    # 模型不能借评论通知其他用户，或注入额外的隐藏标记。
    assert all("@admin" not in c["body"] and "<!-- fake" not in c["body"] for c in payload["comments"])
    comments = [dict(c, user=BOT, id=i, node_id=f"N{i}", html_url=f"https://github.com/org/demo/pull/3#discussion_r{i}")
                for i, c in enumerate(payload["comments"])]
    # 相同标记由不同账户发出时，不能替代真实的评论 ID。
    responses.append([*comments, dict(comments[0], id=5, user={"login": "other"})])
    assert api.publish(HEAD, issues) == {9: comments[0], 10: comments[1]}
    # 即便第一次提交没有成功读回行评论，重试也不应再发第二次。
    assert sum(r.method == "POST" for r in calls) == 1


def test_stale_head_prevents_both_writes(github):
    api, responses, calls = github
    # 读取已有评论后，再检查提交，尽可能缩短检查与写入之间的窗口。
    responses.extend([[], PR, [], PR])
    with pytest.raises(RuntimeError):
        api.publish(OLD, [ISSUE])
    # 摘要走不同的 API 路径，必须单独验证其提交检查。
    with pytest.raises(RuntimeError):
        api.summary("过期", head=OLD)
    # 仅检查抛错无法排除先写后失败，还需确认请求序列中没有写操作。
    assert all(r.method == "GET" for r in calls)


def test_review_recovers_new_comments_by_marker_not_order(github):
    api, responses, calls = github

    # 真实接口创建 review 后仅返回 review ID，行评论需另外读取。
    # 在第二次读取时，用已发出的正文组成 GitHub 的返回值。
    class Comments(httpx.Response):
        def json(self):
            submitted = json.loads(calls[2].content)["comments"]
            # 刻意颠倒顺序，按下标配对会将两个问题关联到错误的讨论。
            return [dict(c, user=BOT, id=i, node_id=f"N{i}", html_url=f"https://github.com/org/demo/pull/3#discussion_r{i}")
                    for i, c in reversed(list(enumerate(submitted, start=1)))]

    responses.extend([[], PR, {"id": 44}, Comments(200)])
    result = api.publish(HEAD, [ISSUE, dict(ISSUE, id=10, line=8)])
    # 读回时限定本次 review，避免同一 PR 的历史评论干扰首次关联。
    assert calls[-1].url.path.endswith("/pulls/3/reviews/44/comments")
    assert result[9]["id"] == 1 and result[10]["id"] == 2


def test_too_many_files_stops_before_partial_review(github):
    api, responses, calls = github
    # 先检查数量，超限时无需拉取 30 页后再报错。
    responses.append(dict(PR, changed_files=3001))
    with pytest.raises(RuntimeError):
        api.files()
    assert len(calls) == 1


def test_draft_conversion_prevents_publish(github):
    api, responses, calls = github
    # 转草稿不会改变 SHA，仅比对提交不足以阻止过期发布。
    responses.extend([[], dict(PR, draft=True)])
    with pytest.raises(RuntimeError):
        api.publish(HEAD, [ISSUE])
    assert all(r.method == "GET" for r in calls)


@pytest.mark.parametrize("severity,level,kind,category", [
    ("critical", "🔴 严重", "security", "安全"),
    ("high", "🟠 高危", "bug", "缺陷"),
    ("medium", "🟡 中危", "performance", "性能"),
    ("low", "🔵 低危", "quality", "代码质量"),
])
def test_comment_format(severity, level, kind, category):
    marker = "<!-- mr-agent:head:9 -->"
    body = _body(marker, dict(ISSUE, severity=severity, type=kind, description="分母为零时抛出异常"))
    assert body == (f"{marker}\n\n### {level} · {category}｜除零\n\n"
                    "**问题描述**\n\n分母为零时抛出异常\n\n"
                    "**修复建议**\n\n检查分母\n\n"
                    "**问题代码**\n\n    return a / b")


def test_comment_keeps_untrusted_text_in_its_section():
    # 换行、自动链接和伪造标题不能突破固定模板，反引号代码也不能闭合代码块。
    body = _body("marker", dict(ISSUE, title="风险\r## 假标题", suggestion="![图](https://bad)",
                                snippet="```\r# forged"))
    assert body.startswith("marker\n\n### 🟠 高危 · 缺陷｜风险")
    assert all(x not in body for x in ("@admin", "<!-- fake", "\n## 假标题", "![图]", "https://", "\n```"))
    assert body.endswith("    ```\n    # forged")


def test_retarget_prevents_comment_and_summary(github):
    api, responses, calls = github
    api.expected_base = "dev"
    current = dict(PR, base={"ref": "main"})
    responses.extend([[], current, [], current])
    with pytest.raises(RuntimeError):
        api.publish(HEAD, [ISSUE])
    with pytest.raises(RuntimeError):
        api.summary("原目标分支的结论", head=HEAD)
    assert all(r.method == "GET" for r in calls)


def test_deep_sources_use_commit_tree_and_blob_ids(github):
    import base64
    api, responses, calls = github
    blob = "c" * 40
    entry = dict(path="lib.py", type="blob", mode="100644", size=5, sha=blob)
    responses.extend([dict(sha=HEAD, tree={"sha": OLD}), dict(sha=OLD, tree=[entry], truncated=False),
                      dict(sha=blob, encoding="base64", size=5, content=base64.b64encode(b"hello").decode())])
    assert api.code_tree(HEAD) == [entry]
    assert api.code_blob(blob) == "hello"
    assert [r.url.path.removeprefix("/repos/org/demo/git/") for r in calls] == [
        "commits/" + HEAD, "trees/" + OLD, "blobs/" + blob]
    assert calls[1].url.params["recursive"] == "1"


@pytest.mark.parametrize("bad", ["../main", "main", "f" * 39, "/refs/heads/main"])
def test_deep_sources_reject_non_object_ids(github, bad):
    api, responses, calls = github
    for get in (api.code_tree, api.code_blob):
        with pytest.raises(ValueError):
            get(bad)
    assert not calls


@pytest.mark.parametrize("bad", [
    [dict(sha=OLD, tree={"sha": OLD})], [dict(sha=HEAD, tree={"sha": "../main"})],
    [dict(sha=HEAD, tree={"sha": OLD}), dict(sha=HEAD, truncated=False, tree=[])],
    [dict(sha=HEAD, tree={"sha": OLD}), dict(sha=OLD, truncated=True, tree=[])],
])
def test_inconsistent_or_truncated_tree_is_not_complete(github, bad):
    api, responses, _ = github
    responses.extend(bad)
    with pytest.raises(ValueError):
        api.code_tree(HEAD)


@pytest.mark.parametrize("override", [dict(sha=OLD), dict(encoding="raw"), dict(size=4), dict(content="!@#$"),
                                      dict(content="YWIA"), dict(content="/v7+")])
def test_rejects_unverified_blob_or_binary(github, override):
    api, responses, _ = github
    responses.append(dict(dict(sha=HEAD, encoding="base64", size=3, content="YWJj"), **override))
    assert api.code_blob(HEAD) is None


def test_publish_uses_verified_deleted_line_side(github):
    api, responses, calls = github
    marker = f"<!-- mr-agent:{HEAD}:9 -->"
    responses.extend([[], PR, {"id": 39}, [dict(user=BOT, body=marker, id=1)]])
    api.publish(HEAD, [dict(ISSUE, side="LEFT")])
    line, = json.loads(calls[2].content)["comments"]
    assert (line["side"], line["line"]) == ("LEFT", 7)
