"""只替换 HTTP 边界，覆盖安装隔离、分页恢复与全量快照校验。"""
import json

import httpx
import pytest

from app import github


@pytest.fixture
def calls(monkeypatch):
    # 签名算法在 GitHub 配置用例已覆盖，这里只区分应用和安装的身份。
    monkeypatch.setattr(github, "_sign", lambda config: "app-jwt")
    requests, responses = [], []

    def send(self, request):
        assert request.url.host == "api.github.com"
        auth = request.headers["Authorization"].removeprefix("Bearer ")
        requests.append((request.method, request.url.path, request.url.params.get("page"), auth))
        # 只申请仓库发现所需的只读权限，不需要 PR 写权限。
        if request.method == "POST":
            assert json.loads(request.content) == {"permissions": {"metadata": "read"}}
        else:
            assert request.url.params["per_page"] == "100"
        reply = responses.pop(0)
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return requests, responses


def page(body):
    # 即使 next 指向外域，客户端也只能在固定的官方接口递增页码。
    return httpx.Response(200, json=body, headers={"Link": '<https://evil.example/>; rel="next"'})


def test_pages_and_suspended_installations(calls):
    requests, responses = calls
    # 有效安装分属两个组织，暂停的安装不得签发令牌。
    responses.extend([page([{"id": 1}, {"id": 2, "suspended_at": "2026-01-01T00:00:00Z"}]),
                      [{"id": 3}], {"token": "org-a"},
                      page(dict(total_count=2, repositories=[dict(id=11, full_name="A/One")])),
                      dict(total_count=2, repositories=[dict(id=12, full_name="A/Two")]),
                      {"token": "org-b"}, dict(total_count=1, repositories=[dict(id=13, full_name="B/Three")])])
    assert github.list_repositories(None) == [
        dict(github_id=11, name="A/One", installation=1),
        dict(github_id=12, name="A/Two", installation=1),
        dict(github_id=13, name="B/Three", installation=3),
    ]
    # 列表和换令牌使用 App JWT；不同组织的仓库分别使用对应安装令牌。
    assert requests == [
        ("GET", "/app/installations", "1", "app-jwt"),
        ("GET", "/app/installations", "2", "app-jwt"),
        ("POST", "/app/installations/1/access_tokens", None, "app-jwt"),
        ("GET", "/installation/repositories", "1", "org-a"),
        ("GET", "/installation/repositories", "2", "org-a"),
        ("POST", "/app/installations/3/access_tokens", None, "app-jwt"),
        ("GET", "/installation/repositories", "1", "org-b"),
    ]


@pytest.mark.parametrize("replies", [
    # 只有成功获取的空列表可以触发全量移除；异常或残缺列表必须整体失败。
    [{}], [[{"id": True}]], [[{"id": 1}, {"id": 1}]],
    [[{"id": 1}], {"token": ""}],
    [[{"id": 1}], {"token": "secret"}, {"repositories": []}],
    [[{"id": 1}], {"token": "secret"}, dict(total_count=3, repositories=[])],
    [[{"id": 1}], {"token": "secret"}, dict(total_count=1, repositories=[dict(id=2, full_name="../x")])],
    [[{"id": 1}], {"token": "secret"}, dict(total_count=2, repositories=[
        dict(id=2, full_name="org/demo"), dict(id=3, full_name="Org/Demo")])],
    [[{"id": 1}], {"token": "secret"}, dict(total_count=2, repositories=[
        dict(id=2, full_name="org/a"), dict(id=2, full_name="org/b")])],
    [[{"id": 1}], {"token": "secret"}, page(dict(total_count=2, repositories=[dict(id=2, full_name="org/a")])),
     httpx.Response(403, text="secret")],
    [httpx.Response(302, headers={"Location": "https://evil.example/"})],
])
def test_incomplete_or_unsafe_snapshot(calls, replies):
    # 错误提示不能包含响应体、令牌或私钥。
    calls[1].extend(replies)
    with pytest.raises(ValueError) as error:
        github.list_repositories({})
    assert "secret" not in str(error.value)


def test_no_installations(calls):
    calls[1].append([])
    assert github.list_repositories(None) == []
