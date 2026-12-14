"""模型服务配置校验、HTTP 请求与 Chat Completions 响应解析。"""
from ipaddress import ip_address
import json
import os
import re
import socket

import httpx


def _public(address):
    # 组播和旧式站点本地地址在部分 Python 版本也会标为 global。
    ip = ip_address(address)
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False))


def validate_base_url(url: str) -> None:
    """保存时只做静态检查，实际请求前再验证 DNS 解析结果。"""
    try:
        # 校验与发请求使用同一解析器，避免两者对特殊字符的解释不一致。
        parsed = httpx.URL(url)
        host = parsed.raw_host.decode("ascii").rstrip(".")
        if (parsed.scheme != "https" or not host or parsed.userinfo
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)
                or re.search(r"[?#\\\s@]", url) or host.endswith((".localhost", ".local"))):
            raise ValueError
        # 拒绝 IPv4 的简写、十六进制等容易产生歧义的主机名。
        parts = host.split(".")
        if ":" in host or all(re.fullmatch(r"0x[0-9a-f]+|[0-9]+", part) for part in parts):
            if not _public(host):
                raise ValueError
        elif "." not in host or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                       for part in parts):
            raise ValueError
    except (httpx.InvalidURL, ValueError):
        raise ValueError("请填写公网 HTTPS API 地址，不含认证信息、查询参数或片段") from None


def _completion(messages, config, timeout, truncated=False, max_tokens=None):
    # 只有从未保存页面配置的部署才继续使用原有环境变量。
    if config is None:
        base, key, model = (os.getenv(k, "").strip() for k in ("AI_BASE_URL", "AI_API_KEY", "AI_MODEL"))
    else:
        base, key, model = (config.get(k, "").strip() for k in ("base_url", "api_key", "model"))
    if not all((base, key, model)):
        raise RuntimeError("请配置 AI_BASE_URL、AI_API_KEY 和 AI_MODEL")
    # 探测与审查共用请求格式，避免模型列表可读但对话接口不可用的误报。
    url = base.rstrip("/") + "/chat/completions"
    headers = {"Authorization": "Bearer " + key}
    payload = {"model": model, "response_format": {"type": "json_object"}, "messages": messages}
    # 兼容网关的默认输出额度可能在模型生成完整 JSON 前耗尽。探测请求沿用默认值。
    if model.lower().split("/")[-1].startswith(("deepseek-flash", "deepseek-v4-flash")) and messages[0]["role"] == "system":
        payload["max_tokens"] = 8192
        # Flash 推理与最终答案共享额度。截断时优先让重试生成完整的结构化结果。
        if truncated:
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["reasoning_effort"] = "low"
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if config is None:
        # 保留运维在环境中设置的内网服务和代理，管理页面不能指定该分支。
        response = httpx.post(url, timeout=timeout, headers=headers, json=payload)
    else:
        validate_base_url(base)
        target = httpx.URL(url)
        host = target.raw_host.decode("ascii")
        # 固定连接到验证过的 IP，避免检查后再次解析域名引入 DNS 重绑定。
        try:
            answers = socket.getaddrinfo(host, target.port or 443, type=socket.SOCK_STREAM)
        except OSError:
            raise ValueError("模型服务域名解析失败") from None
        # 任意一个解析结果指向内网时拒绝整个地址。
        if not answers or not all(_public(addr[4][0]) for addr in answers):
            raise ValueError("模型地址必须解析到公网 IP")
        # TLS 按原域名验证证书，Host 保留非标准端口。禁用代理和重定向。
        headers["Host"] = target.netloc.decode("ascii")
        # 每次请求独享连接池，避免同一 IP 上的不同域名共用 TLS 连接。
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            response = client.post(target.copy_with(host=answers[0][4][0]), headers=headers,
                                   extensions={"sni_hostname": host}, json=payload)
    response.raise_for_status()
    return response.json()


def check_model(config: dict) -> str:
    """用一次最小对话验证模型权限及审查使用的 JSON 模式。"""
    if not all(config.get(k, "").strip() for k in ("base_url", "api_key", "model")):
        raise ValueError("请填写模型 API 地址、API Key 和模型名称")
    try:
        # 不发送仓库代码、历史问题或团队规范，也不回显供应商原始响应。
        body = _completion([{"role": "user", "content": '仅返回 JSON 对象 {"ok":true}'}], config, 15)
        choice = body["choices"][0]
        # 兼容服务可能返回截断但语法合法的 JSON，处理方式与审查一致。
        if (choice.get("finish_reason", "stop") != "stop"
                or not isinstance(json.loads(choice["message"]["content"]), dict)):
            raise ValueError
    # 状态码可用于区分鉴权失败和服务异常，响应正文可能包含密钥。
    except httpx.HTTPStatusError as error:
        raise ValueError(f"模型服务返回 HTTP {error.response.status_code}，请检查地址、密钥和模型权限") from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        raise ValueError("模型连接失败，请检查公网地址、网络及 JSON 对话接口兼容性") from None
    return "连接成功，模型已返回有效的 JSON 对话结果"


TRUNCATED = "模型输出达到长度上限，回复被截断"


class ReplyError(ValueError):
    """可重试的回复格式错误。只允许使用固定文本，不能拼接上游响应。"""


class InvalidContent(ReplyError):
    """正常结束的模型正文无法解析，重试后仍失败时可单独补审该批。"""


def parse_response(body, usage):
    if not isinstance(body, dict):
        raise ReplyError("模型接口响应不是 JSON 对象")
    # 部分兼容接口不报告用量，缺省时不编造估计值。
    stats = body.get("usage")
    if stats is not None and not isinstance(stats, dict):
        raise ReplyError("usage 格式错误")
    tokens = (stats or {}).get("total_tokens", 0)
    if type(tokens) is not int or tokens < 0:
        raise ReplyError("usage.total_tokens 格式错误")
    # 计费发生在结果校验前，截断或不合规的输出也可能产生实际用量。
    if usage and tokens:
        usage(tokens)
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ReplyError("缺少有效的 choices[0]")
    choice = choices[0]
    # 被截断的回复即使能解析成 JSON 也不能当成成功。
    if choice.get("finish_reason") == "length":
        raise ReplyError(TRUNCATED)
    if choice.get("finish_reason", "stop") != "stop":
        raise ReplyError("模型未正常结束（finish_reason）")
    message = choice.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise ReplyError("缺少有效的 message.content")
    content = message["content"].strip()
    # 部分兼容服务会为整个 JSON 添加 Markdown 围栏。只去掉完整外壳，不截取、
    # 拼补或猜测残缺的对象，解包后仍执行同一套协议、证据和坐标检查。
    if content.startswith("```"):
        start, _, rest = content.partition("\n")
        if start.strip().lower() in ("```", "```json") and rest.endswith("\n```"):
            content = rest[:-4]
    try:
        return json.loads(content), tokens
    except (ValueError, RecursionError):
        raise InvalidContent("message.content 不是有效 JSON") from None
