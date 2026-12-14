"""详情按需读取 GitHub 行评的历史差异，不在看板快照中批量传输源码。"""
import httpx
from fastapi import HTTPException

from .db import Issue, Pull
from .github import GitHub
from .repositories import lookup, permits
from .review.diff import HUNK, SKIP
from .settings import allowed, stored


def context(comment, snippet, side="RIGHT"):
    # GitHub 行评的 diff_hunk 可能在评论行截断，不能要求完整块长度或套用当前 PR 坐标。
    hunk, path = comment.get("diff_hunk"), comment.get("path")
    if not isinstance(hunk, str) or not isinstance(path, str) or not path or SKIP.search(path):
        return None
    header, _, body = hunk.partition("\n")
    match = HUNK.fullmatch(header)
    line = comment.get("original_line") or comment.get("line")
    if not match or comment.get("side") != side or type(line) is not int or line < 1:
        return None
    old, new = int(match[1]), int(match[3])
    rows = []
    target = None
    for row in body.splitlines():
        if row == r"\ No newline at end of file":
            continue
        if not row or row[0] not in " +-":
            return None
        sign, text = row[0], row[1:]
        if (side == "RIGHT" and sign != "-" and new == line) or (side == "LEFT" and sign != "+" and old == line):
            if sign != ("-" if side == "LEFT" else "+") or text.strip() != snippet.strip():
                return None
            target = len(rows)
        rows.append(dict(old=None if sign == "+" else old, new=None if sign == "-" else new,
                         kind={"+":"add", "-":"delete", " ":"context"}[sign], text=text))
        if target is not None and len(rows) == target + 3:
            break
        old += sign != "+"
        new += sign != "-"
    if target is not None:
        return dict(path=path, line=line, snippet=snippet, rows=rows[max(0, target-4):])


def _repository(db, pr_id, *, public):
    with db() as s:
        pr = s.get(Pull, pr_id)
        policy = lookup(s, pr.repo) if pr else None
        if not policy or not pr.installation or not permits(policy, pr.installation):
            raise HTTPException(401)
        if public and not policy.github_id:
            raise HTTPException(401)

    config = stored(db)
    if not allowed(config, pr.repo):
        raise HTTPException(401)
    git = GitHub(pr.installation, pr.repo, pr.number, config=config)
    if public:
        # 安装令牌本身也能读取私有仓库。必须核对实时可见性和不可复用的仓库 ID。
        repo = git._request("GET", "").json()
        if (not isinstance(repo, dict) or repo.get("private") is not False or repo.get("visibility") != "public"
                or type(repo.get("id")) is not int or repo["id"] != policy.github_id
                or not isinstance(repo.get("full_name"), str) or repo["full_name"].lower() != pr.repo.lower()):
            raise HTTPException(401)
    return pr, git


def require_public(db, pr_id):
    try:
        return _repository(db, pr_id, public=True)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403, 404):
            raise HTTPException(401) from None
    except HTTPException as exc:
        if exc.status_code == 401:
            raise
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
        pass
    raise HTTPException(503, "暂时无法确认仓库公开状态") from None


def issue_code(db, issue_id, demo, readonly=False):
    with db() as s:
        issue = s.get(Issue, issue_id)
        if not issue:
            raise HTTPException(404)
        local = dict(path=issue.path, line=issue.line, snippet=issue.snippet or "", rows=[])
        if demo:
            from .demo import code_rows
            local["rows"] = code_rows(issue.path, issue.line)
            return local

    # 访客校验须先于任何原文回退。验证后复用该客户端，避免再次申请安装令牌。
    if readonly:
        pr, git = require_public(db, issue.pr_id)
    if not local["snippet"].strip() or not issue.path or SKIP.search(issue.path):
        return local
    try:
        if not readonly:
            pr, git = _repository(db, issue.pr_id, public=False)
        if not issue.comment_id:
            if issue.side == "LEFT":
                return local
            # 未发布的记录没有行评差异。只展示提交中同路径、同行号且原文一致的源码。
            line = issue.line
            if not pr.head or not line or line < 1 or ".." in issue.path.split("/"):
                return local
            source = git.source(issue.path, pr.head)
            lines = source.splitlines() if source and "\x00" not in source else []
            if line <= len(lines) and lines[line-1].strip() == issue.snippet.strip():
                local["head"] = pr.head
                local["rows"] = [dict(old=None, new=n, kind="context", text=lines[n-1])
                                 for n in range(max(1, line-4), min(len(lines), line+2)+1)]
            return local
        comment = git.review_comment(issue.comment_id)
        if isinstance(comment, dict) and comment.get("id") == issue.comment_id:
            return context(comment, issue.snippet, issue.side) or local
    except (httpx.HTTPError, HTTPException, OSError, ValueError, KeyError, TypeError):
        return local
    return local
