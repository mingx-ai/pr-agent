"""详情按需读取 GitHub 行评的历史差异，不在看板快照中批量传输源码。"""
import httpx
from fastapi import HTTPException

from .db import Issue, Pull
from .github import GitHub
from .repositories import lookup, permits
from .reviewer import HUNK, SKIP
from .settings import allowed, stored


def context(comment, snippet):
    # GitHub 行评的 diff_hunk 可能在评论行截断，不能要求完整块长度或套用当前 PR 坐标。
    hunk, path = comment.get("diff_hunk"), comment.get("path")
    if not isinstance(hunk, str) or not isinstance(path, str) or not path or SKIP.search(path):
        return None
    header, _, body = hunk.partition("\n")
    match = HUNK.fullmatch(header)
    line = comment.get("original_line") or comment.get("line")
    if not match or comment.get("side") != "RIGHT" or type(line) is not int or line < 1:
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
        if sign != "-" and new == line:
            if sign != "+" or text.strip() != snippet.strip():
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


def issue_code(db, issue_id, demo):
    with db() as s:
        issue = s.get(Issue, issue_id)
        if not issue:
            raise HTTPException(404)
        local = dict(path=issue.path, line=issue.line, snippet=issue.snippet or "", rows=[])
        if demo:
            from .demo import code_rows
            local["rows"] = code_rows(issue.path, issue.line)
            return local
        if not local["snippet"].strip() or not issue.path or SKIP.search(issue.path):
            return local
        pr = s.get(Pull, issue.pr_id)
        policy = lookup(s, pr.repo)
        if not pr.installation or not policy or not permits(policy, pr.installation):
            return local

    # 先释放数据库连接。历史行评可能已删除、失去授权或暂时不可用，原始证据仍可阅读。
    try:
        config = stored(db)
        if not allowed(config, pr.repo):
            return local
        git = GitHub(pr.installation, pr.repo, pr.number, config=config)
        if not issue.comment_id:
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
            return context(comment, issue.snippet) or local
    except (httpx.HTTPError, HTTPException, OSError, ValueError, KeyError, TypeError):
        return local
    return local
