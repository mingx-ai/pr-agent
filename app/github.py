"""绑定单个 PR 的 GitHub App 客户端。"""
import base64
import os
import re
import time
from pathlib import Path
from string import punctuation
from textwrap import indent
from urllib.parse import quote

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm

# 仓库名仅用于构造路径，不读取回调中可能包含的完整请求地址。
# 所有带安装令牌的请求都限制在 GitHub.com 官方 REST 服务。
API = "https://api.github.com"
MAX_SOURCE_BYTES = 256 * 1024
# 摘要在同一 PR 的不同提交间复用，因此标记不含 SHA。
SUMMARY = "<!-- mr-agent:summary -->"

# 与 Portal 的风险图例及类型名称一致。保留文字，避免仅靠颜色辨别等级。
LEVELS = {"critical": "🔴 严重", "high": "🟠 高危", "medium": "🟡 中危", "low": "🔵 低危"}
CATEGORIES = {"security": "安全", "bug": "缺陷", "performance": "性能", "quality": "代码质量"}


def _plain(text: str) -> str:
    # 只让固定模板产生标题和链接语法，防止模型注入图片、通知或伪造小节。
    line = " ".join(text.split()).replace("@", "＠")
    return re.sub(f"[{re.escape(punctuation)}]", lambda match: "\\" + match[0], line)


def _body(marker: str, issue: dict) -> str:
    level, category = LEVELS[issue["severity"]], CATEGORIES[issue["type"]]
    # 首行供发布重试去重。代码采用缩进块，片段中的反引号不能提前闭合它。
    code = indent("\n".join(issue["snippet"].splitlines()), "    ")
    return (f"{marker}\n\n### {level} · {category}｜{_plain(issue['title'])}\n\n"
            f"**问题描述**\n\n{_plain(issue['description'])}\n\n"
            f"**修复建议**\n\n{_plain(issue['suggestion'])}\n\n"
            f"**问题代码**\n\n{code}")


def _sign(config: dict | None) -> str:
    # 旧部署保留挂载文件入口；配置页设置的值在整轮审查中保持一致。
    if config is None:
        app_id = os.environ["GITHUB_APP_ID"]
        key = Path(os.environ["GITHUB_PRIVATE_KEY_PATH"]).read_bytes()
    else:
        app_id, key = config["app_id"], config["private_key"]
    if not app_id or not key:
        raise ValueError("请填写 GitHub App ID 和私钥")
    # 回拨一分钟容忍时钟偏差，JWT 整体有效期不超过十分钟。
    now = int(time.time())
    try:
        return jwt.encode({"iss": app_id, "iat": now - 60, "exp": now + 540}, key, algorithm="RS256")
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError, UnsupportedAlgorithm):
        # 底层可能输出 PEM 解析细节，管理页只提示可操作的修复信息。
        raise ValueError("请检查 GitHub App 的 RSA 私钥格式") from None


class Superseded(RuntimeError):
    """PR 的提交、目标分支或可审查状态已改变。"""


class GitHub:
    def __init__(self, installation_id: int, repo: str, number: int, *, config: dict | None = None):
        self.base = f"/repos/{repo}"
        # review 归属于 pull，顶部摘要则使用通用 issue 评论接口。
        self.pull = f"/pulls/{number}"
        self.thread = f"/issues/{number}/comments"
        # login 包括 [bot] 后缀，不能仅凭应用展示名判断归属。
        self.bot = config["bot_login"] if config is not None else os.environ["GITHUB_BOT_LOGIN"]
        # GitHub 客户端不需要保留模型密钥、Webhook 密钥等无关字段。
        self.credentials = None if config is None else {
            "app_id": config["app_id"], "private_key": config["private_key"]}
        self.installation = installation_id
        self.expected_base = ""
        self.refresh_at = 0
        self.budget = None

    @staticmethod
    def _send(method: str, path: str, token: str, *, budget=None, **kwargs) -> httpx.Response:
        # 固定 API 域名并禁止重定向，避免把用户令牌发送到其他主机。
        # 异常只包含状态和请求 URL，响应中可能有源码，不能直接写入日志。
        timeout = budget.timeout(20) if budget else 20
        response = httpx.request(method, API + path, timeout=timeout, follow_redirects=False,
                                 headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2026-03-10"}, **kwargs)
        return response.raise_for_status()

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        # 只在当前实例内复用安装令牌，避免不同安装共享权限。
        # 安装令牌有效期一小时，长时间审查结束后提前换新。
        if time.time() >= self.refresh_at:
            now = int(time.time())
            signed = _sign(self.credentials)
            url = f"/app/installations/{self.installation}/access_tokens"
            # App JWT 仅用于交换令牌，不直接访问仓库端点。
            self.token = self._send("POST", url, signed, budget=self.budget).json()["token"]
            self.refresh_at = now + 3000
        return self._send(method, self.base + path, self.token, budget=self.budget, **kwargs)

    def _pages(self, path: str):
        # 仅以 Link 的 next 关系判断是否继续；不请求响应指定的外部 URL。
        page = 1
        while True:
            response = self._request("GET", path, params={"page": page, "per_page": 100})
            yield from response.json()
            if "next" not in response.links:
                return
            page += 1

    def pr(self) -> dict:
        return self._request("GET", self.pull).json()

    def review_comment(self, comment_id: int) -> dict:
        return self._request("GET", f"/pulls/comments/{comment_id}").json()

    def source(self, path: str, head: str) -> str | None:
        data = self._request("GET", "/contents/" + quote(path), params={"ref": head}).json()
        # 大文件、目录和非 UTF-8 源码不跟随外部下载链接。
        if (isinstance(data, dict) and data.get("type") == "file" and data.get("path") == path
                and data.get("encoding") == "base64" and isinstance(data.get("content"), str)):
            return base64.b64decode(data["content"]).decode("utf-8")
        return None

    def code_tree(self, head: str) -> list[dict]:
        # Git Trees 需要树对象。从本轮提交解析一次，不能让分支移动改变工具读取的代码。
        if not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError
        commit = self._request("GET", f"/git/commits/{head}").json()
        tree = commit["tree"]["sha"]
        if commit["sha"] != head or not re.fullmatch("[0-9a-f]{40}", tree):
            raise ValueError
        data = self._request("GET", f"/git/trees/{tree}", params={"recursive": "1"}).json()
        if data["sha"] != tree or data["truncated"] is not False or not isinstance(data["tree"], list):
            raise ValueError
        return data["tree"]

    def code_blob(self, sha: str) -> str | None:
        # 仅读取已筛选的普通文件对象。不解析软链接、不访问下载地址。
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError
        data = self._request("GET", f"/git/blobs/{sha}").json()
        if (not isinstance(data, dict) or data.get("sha") != sha or data.get("encoding") != "base64"
                or type(data.get("size")) is not int or not 0 < data["size"] <= MAX_SOURCE_BYTES
                or not isinstance(data.get("content"), str) or len(data["content"]) > MAX_SOURCE_BYTES * 2):
            return None
        try:
            raw = base64.b64decode("".join(data["content"].split()), validate=True)
            if len(raw) == data["size"] and b"\x00" not in raw:
                return raw.decode("utf-8")
        except ValueError:
            pass
        return None

    def files(self) -> list[dict]:
        # PR 文件接口最多返回 3000 条，分页也无法获取剩余项。
        expected = self.pr()["changed_files"]
        if expected > 3000:
            raise RuntimeError("PR 超过 GitHub 的 3000 个文件限制")
        files = list(self._pages(self.pull + "/files"))
        # 分页期间若有推送，重复路径可能掩盖遗漏的文件。
        if len(files) != expected or len({f["filename"] for f in files}) != expected:
            raise RuntimeError("GitHub 返回的 PR 文件列表不完整")
        return files

    def compare(self, old: str, head: str) -> list[dict] | None:
        # 比较接口仅在第一页提供文件；限制提交明细数量以减少响应体积。
        try:
            data = self._request("GET", f"/compare/{old}...{head}", params={"per_page": 1}).json()
        except httpx.HTTPStatusError as exc:
            # 强推后旧 SHA 可能已不可访问。鉴权、限流等异常仍需上报。
            if exc.response.status_code in (404, 409, 422):
                return None
            raise
        files = data.get("files")
        # 正好 300 个时也无法排除截断，交由全量审查处理。
        if data.get("status") not in ("ahead", "identical") or files is None or len(files) >= 300:
            return None
        return files

    def _check_head(self, head: str):
        # 紧邻写入再检查一次，避免在已关闭或已更新的 PR 上发布旧审查。
        pr = self.pr()
        # 转为草稿时 SHA 和 open 状态都可能保持不变。
        if (pr["state"] != "open" or pr.get("draft") or pr["head"]["sha"] != head
                or (self.expected_base and pr.get("base", {}).get("ref") != self.expected_base)):
            raise Superseded("PR 已关闭、转为草稿、提交或目标分支已更新")

    def _own_comments(self, path: str):
        # 标记可被任何参与者复制，仅信任指定机器人自己写入的首行。
        for comment in self._pages(path):
            if (comment.get("user") or {}).get("login") == self.bot:
                yield (comment.get("body") or "").partition("\n")[0].rstrip(), comment

    def summary(self, body: str, head: str | None = None) -> None:
        # 摘要正文由调用方用可信的统计数据生成，不包含模型原文。
        existing = next((c for key, c in self._own_comments(self.thread) if key == SUMMARY), None)
        payload = {"body": SUMMARY + "\n\n" + body}
        if head is not None:
            self._check_head(head)
        if existing:
            # 更新接口使用仓库内的评论 ID，创建接口则需要 PR 编号。
            self._request("PATCH", f"/issues/comments/{existing['id']}", json=payload)
        else:
            self._request("POST", self.thread, json=payload)

    def publish(self, head: str, issues: list[dict]) -> dict[int, dict]:
        # 只有摘要时不创建空 review，避免向参与者发送多余通知。
        if not issues:
            return {}
        # 按提交和问题 ID 关联，不能依赖返回顺序或评论所在行的唯一性。
        by_marker = {f"<!-- mr-agent:{head}:{i['id']} -->": i for i in issues}
        found = {}

        # 网络重试读取整个 PR，首次创建只读刚提交的 review。
        def recover(path: str):
            for marker, comment in self._own_comments(path):
                if marker in by_marker:
                    found[by_marker[marker]["id"]] = comment

        # 写入成功后若响应丢失，下一次只补发 GitHub 中尚未出现的问题。
        recover(self.pull + "/comments")
        pending = [{"path": i["path"], "line": i["line"], "side": i.get("side", "RIGHT"), "body": _body(m, i)}
                   for m, i in by_marker.items() if i["id"] not in found]
        if pending:
            self._check_head(head)
            # 显式绑定审查时的 SHA，避免检查后又有新推送时错贴到新代码。
            payload = {"commit_id": head, "event": "COMMENT", "body": "自动代码审查", "comments": pending}
            review = self._request("POST", self.pull + "/reviews", json=payload).json()
            # 创建响应只有 review 信息，行评论的 REST ID 和节点 ID 需单独读取。
            recover(f"{self.pull}/reviews/{review['id']}/comments")
            # 不将仅有 review ID 的半完成状态误报为发布成功。
            if len(found) != len(by_marker):
                raise RuntimeError("未能读回全部 GitHub 行评论，请重试")
        return found


def _app_request(config: dict, path: str, *, payload: dict | None = None) -> dict:
    # 安装查询和 Webhook 管理只能使用 App JWT；不接收外部提供的接口域名。
    signed = _sign(config)
    try:
        if payload is None:
            response = GitHub._send("GET", path, signed)
        else:
            response = GitHub._send("PATCH", path, signed, json=payload)
        data = response.json()
    except httpx.HTTPStatusError as exc:
        # 避免透传上游请求和响应，尤其是同步时提交的明文签名密钥。
        status = exc.response.status_code
        hint = "请检查仓库名称、安装范围或 Webhook 设置" if status == 404 else "请检查应用凭据和权限"
        raise ValueError(f"GitHub 返回 HTTP {status}，{hint}") from None
    except httpx.HTTPError:
        raise ValueError("无法连接 GitHub，请检查网络后重试") from None
    except ValueError:
        raise ValueError("GitHub 响应格式异常") from None
    if not isinstance(data, dict):
        raise ValueError("GitHub 响应格式异常")
    return data


def _catalog(path: str, token: str) -> list[dict]:
    # 安装接口返回数组，仓库接口额外给出总数。任一页不完整就丢弃本次结果。
    rows, ids, total = [], set(), None
    page = 1
    while True:
        response = GitHub._send("GET", path, token, params={"page": page, "per_page": 100})
        payload = response.json()
        if path == "/installation/repositories":
            count = payload["total_count"]
            if type(count) is not int or count < 0 or (total is not None and total != count):
                raise ValueError
            total = count
            payload = payload["repositories"]
        # GitHub 的数字 ID 必须有效，跨页重复可能意味着分页期间授权已改变。
        if not isinstance(payload, list) or len(payload) > 100:
            raise ValueError
        for item in payload:
            ident = item["id"]
            if type(ident) is not int or ident <= 0 or ident in ids:
                raise ValueError
            ids.add(ident)
            rows.append(item)
        # 只读取 next 标记，绝不向响应给出的地址发送令牌。
        if "next" not in response.links:
            if total is not None and len(rows) != total:
                raise ValueError
            return rows
        if not payload or (total is not None and len(rows) >= total):
            raise ValueError
        page += 1


def list_repositories(config: dict | None) -> list[dict]:
    """完整遍历 App 的有效安装。失败时保留调用方的上次成功快照。"""
    result, ids, names = [], set(), set()
    try:
        installations = _catalog("/app/installations", _sign(config))
        for item in installations:
            # 暂停安装后 GitHub 不再签发可用令牌，相关仓库应退出授权范围。
            if item.get("suspended_at") is not None:
                continue
            installation = item["id"]
            # 每个安装重新签名，避免组织较多时复用已过期的 App JWT。
            path = f"/app/installations/{installation}/access_tokens"
            token = GitHub._send("POST", path, _sign(config),
                                 json={"permissions": {"metadata": "read"}}).json()["token"]
            if not isinstance(token, str) or not token.strip():
                raise ValueError
            for repo in _catalog("/installation/repositories", token):
                ident, name = repo["id"], repo["full_name"]
                # 转移仓库时可能从两个安装拿到同一仓库，不能猜测哪次授权有效。
                if (not re.fullmatch(r"[a-zA-Z0-9-]{1,39}/[a-zA-Z0-9_.-]{1,100}", name)
                        or name.split("/")[1] in (".", "..") or ident in ids or name.lower() in names):
                    raise ValueError
                ids.add(ident)
                names.add(name.lower())
                result.append(dict(github_id=ident, name=name, installation=installation))
    except httpx.HTTPStatusError as exc:
        # 只暴露状态码，响应正文可能含仓库信息或安装令牌。
        raise ValueError(f"GitHub 返回 HTTP {exc.response.status_code}，请检查授权及请求限额") from None
    except httpx.HTTPError:
        raise ValueError("无法连接 GitHub，请检查网络后重试") from None
    except (OSError, KeyError, TypeError, ValueError):
        raise ValueError("请检查 GitHub App 凭据或稍后重试，未能获取完整仓库列表") from None
    return result


def check_github(config: dict) -> str:
    # 登录名用于识别 Agent 自己的评论，填错会导致重复发评。
    app = _app_request(config, "/app")
    if not app.get("slug") or config["bot_login"] != f"{app['slug']}[bot]":
        raise ValueError("机器人登录名与 GitHub App 不匹配，请检查应用标识及 [bot] 后缀")
    repos = config["repositories"]
    if not repos:
        return "GitHub App 认证成功。未指定仓库，未逐一检查安装权限。"
    for repo in repos:
        # 查安装返回的实际授权，以识别应用权限升级后尚未批准的仓库。
        installation = _app_request(config, f"/repos/{repo}/installation")
        if installation.get("suspended_at"):
            raise ValueError(f"{repo} 的 GitHub App 已暂停")
        permissions = installation.get("permissions") or {}
        if (permissions.get("pull_requests") != "write"
                or permissions.get("contents") not in ("read", "write")):
            raise ValueError(f"{repo} 需要 Pull requests 读写权限和 Contents 读取权限")
    return f"GitHub App 认证成功，已检查 {len(repos)} 个仓库的安装和权限。"


def _webhook_payload(config: dict) -> dict:
    if not config["webhook_url"].startswith("https://") or not config["webhook_secret"]:
        raise ValueError("请配置 HTTPS Webhook 地址和签名密钥")
    # 强制 GitHub 校验目标站点证书，并使用接收端支持的 JSON 编码。
    return dict(url=config["webhook_url"], content_type="json", insecure_ssl="0",
                secret=config["webhook_secret"])


def check_webhook(config: dict) -> str:
    expected = _webhook_payload(config)
    remote = _app_request(config, "/app/hook/config")
    if remote.get("url") != expected["url"]:
        raise ValueError("GitHub 上的 Webhook 地址与当前配置不一致")
    if remote.get("content_type") != "json" or str(remote.get("insecure_ssl")) != "0":
        raise ValueError("请在 GitHub 启用 JSON 格式和 SSL 证书校验")
    # GitHub 只会返回掩码，无法据此判断 HMAC 密钥的实际内容。
    if not remote.get("secret"):
        raise ValueError("GitHub 上未设置 Webhook 签名密钥")
    return "Webhook 地址、格式和证书校验配置一致。密钥是否一致及实际投递请查看 Webhook 日志。"


def sync_webhook(config: dict) -> str:
    # 仅在管理员明确确认时执行。保存本地配置、测试连接都不触发远程写入。
    _app_request(config, "/app/hook/config", payload=_webhook_payload(config))
    return "已同步 GitHub App 的 Webhook 地址、签名密钥、JSON 格式和证书校验设置。"
