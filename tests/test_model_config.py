"""模型配置的测试不连接真实 DNS 或供应商。"""
import json
import socket

import httpx
import pytest

from app import reviewer


# 使用非标准端口与末尾斜线，验证代理服务根路径的拼接。
CONFIG = dict(base_url="https://model.example:8443/v1/", model="selected", api_key="never-print")


@pytest.mark.parametrize("url", [
    # 内网地址、用户信息和可能包含密钥的查询参数均不允许持久化。
    "http://example.org", "https://user:pass@example.org", "https://example.org/?key=value",
    "https://example.org/#anchor", "https://localhost", "https://127.0.0.1",
    # 覆盖 IPv4 简写、IPv6 映射以及云端元数据地址。
    "https://127.1", "https://0x7f.0.0.1", "https://[::1]", "https://[::ffff:127.0.0.1]", "https://169.254.169.254",
    # 无效端口应在保存阶段拒绝，不推迟到任务执行。
    "https://[fe80::1]", "https://example.org:99999", "https://bad host", "https://",
])
def test_invalid_base(url):
    with pytest.raises(ValueError):
        reviewer.validate_base_url(url)


@pytest.fixture
def upstream(monkeypatch):
    # DNS 与 HTTP 分开替换，便于断言连接确实固定在已验证的地址上。
    addresses, requests = ["8.8.8.8"], []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 8443)) for addr in addresses])
    # 同一份响应同时满足连接探测和正式审查的返回协议。
    report = dict(issues=[], checks=[], summary="已完成")

    def send(self, request):
        requests.append(request)
        # 证书校验和虚拟主机仍然使用管理员输入的域名。
        assert str(request.url) == "https://8.8.8.8:8443/v1/chat/completions"
        assert request.headers["host"] == "model.example:8443"
        assert request.extensions["sni_hostname"] == "model.example"
        # 两条调用路径都必须使用页面选择的密钥和模型。
        assert request.headers["authorization"] == "Bearer never-print"
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(report)}}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return addresses, requests


def test_probe_and_review_use_config(upstream, monkeypatch):
    # 模型连接测试不带审查规则或真实仓库数据。
    monkeypatch.setenv("AI_MODEL", "wrong-model")
    _, requests = upstream
    assert "成功" in reviewer.check_model(CONFIG)
    assert len(requests[0].content) < 500
    # 只有正式审查才携带补丁。
    file = dict(filename="example.py", patch="@@ -0,0 +1 @@\n+secret_code")
    assert reviewer.review([file], [], None, config=CONFIG)["summary"] == "已完成"
    assert b"secret_code" in requests[1].content
    assert all(json.loads(r.content)["model"] == "selected" for r in requests)
    assert all("max_tokens" not in json.loads(r.content) for r in requests)


def test_mixed_dns_rejected(upstream):
    # 公网和私网地址混用时同样拒绝，不能选择任意一个地址继续连接。
    addresses, requests = upstream
    addresses.append("10.1.2.3")
    with pytest.raises(ValueError):
        reviewer.check_model(CONFIG)
    # 失败必须发生在发出带密钥的请求之前。
    assert requests == []


# 200 响应携带错误格式，同样不能被视为模型可用。
@pytest.mark.parametrize("code", [200, 302, 401, 500])
def test_probe_rejects_failed_or_malformed_reply(upstream, monkeypatch, code):
    requests = []

    def send(self, request):
        # 即使目标返回密钥，也不能在错误提示中回显，更不能跟随跳转。
        requests.append(request)
        return httpx.Response(code, headers={"Location": "https://localhost/"}, text=CONFIG["api_key"])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with pytest.raises(ValueError) as error:
        reviewer.check_model(CONFIG)
    assert CONFIG["api_key"] not in str(error.value)
    assert len(requests) == 1


def test_deepseek_review_budget(upstream):
    # 兼容网关可能使用过小的默认输出上限；完整审查要给推理和 JSON 留出空间。
    _, requests = upstream
    config = dict(CONFIG, model="deepseek/deepseek-flash")
    reviewer.review([dict(filename="a.py", patch="@@ -0,0 +1 @@\n+pass")], [], None, config=config)
    assert json.loads(requests[0].content)["max_tokens"] == 8192


def test_flash_length_retry_reserves_room_for_json(upstream, monkeypatch):
    # 兼容服务的推理和最终 JSON 可能共用预算，截断后重试应改变策略。
    _, requests = upstream
    send = httpx.HTTPTransport.handle_request
    def truncate_once(self, request):
        response = send(self, request)
        if len(requests) == 1:
            return httpx.Response(200, json={"choices":[{"finish_reason":"length"}]})
        return response
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", truncate_once)
    config = dict(CONFIG, model="deepseek/deepseek-flash")
    reviewer.review([dict(filename="a.py", patch="@@ -0,0 +1 @@\n+pass")], [], None, config=config)
    payloads = [json.loads(r.content) for r in requests]
    assert payloads[0]["reasoning_effort"] == "low"
    assert payloads[1]["thinking"] == {"type":"disabled"}
