"""只在验签通过后调用。一次事务同时写入投递记录和审查任务。"""
import re
from datetime import datetime

from sqlalchemy import select, text

from .repositories import SyncState, lookup, permits
from .run_state import ReviewTarget
from .db import CHINA, Comment, CommentVersion, Event, History, Issue, Pull, Run, now

# 从草稿转为待审时，即使没有新提交也需要检查是否已有审查任务。
TRIGGERS = {"opened", "synchronize", "reopened", "ready_for_review"}


def receive(s, delivery, event, body):
    repo = body.get("repository", {}).get("full_name", "")
    action = body.get("action", "")
    pr = body.get("pull_request", {})
    # 行评事件的顶层字段和 PR 事件不同，统一从 pull_request 提取编号。
    number = pr.get("number")
    # 对同一 PR 的短事务串行处理，覆盖两次并发首次投递的情况。
    if s.bind.dialect.name == "postgresql":
        # 首次投递时还没有数据库行可锁，先用仓库名与编号取得事务锁。
        # 事务提交或回滚后，PostgreSQL 会自动释放这把锁。
        s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"{repo}#{number}"})
    # 先等前一事务结束，再查投递记录，才能看到刚刚提交的去重结果。
    if s.get(Event, delivery):
        return "duplicate"
    # 保留未处理事件的投递信息，便于排查收到消息却没有启动审查的原因。
    log = Event(id=delivery, repo=repo, event=event, action=action, status="ignored")
    s.add(log)
    if event == "installation_repositories" and action in {"added", "removed"}:
        # 清除同步间隔限制。即使响应后进程退出，下一次定时检查也会补拉。
        s.get(SyncState, 1, with_for_update=True).attempted_at = ""
        log.status = "sync_requested"
        return log.status
    # 仓库名后续会拼入 API 路径，只接受所有者和仓库名两段。
    if not number or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return log.status
    # 首次同步前也不因新仓库先收到 PR 就擅自发送代码。旧格式投递沿用原处理方式。
    policy = lookup(s, repo)
    remote_id = body["repository"].get("id")
    if policy is None:
        if remote_id or s.get(SyncState, 1).synced_at:
            return log.status
    elif not policy.authorized or (remote_id and policy.github_id and remote_id != policy.github_id):
        return log.status
    else:
        repo = policy.name
    # 已存在的 PR 在更新期间加行锁，避免和后台写入审查结果同时改动。
    record = s.scalar(select(Pull).filter_by(repo=repo, number=number).with_for_update())
    if event == "pull_request":
        # 关闭自动审查仍跟踪 PR 状态与讨论，避免历史记录停留在开放状态。
        auto = not policy or permits(policy, body.get("installation", {}).get("id"))
        log.status = update_pr(s, record, repo, body, auto)
    elif record and event in {"pull_request_review_thread", "pull_request_review_comment"}:
        # 评论只能关联已入库的 PR，不用一条独立回复创建新的审查任务。
        log.status = sync_comment(s, record, event, action, body)
    return log.status


def update_pr(s, record, repo, body, auto):
    pr, action = body["pull_request"], body["action"]
    # 关闭、转草稿及编辑也要同步元数据。
    if action not in TRIGGERS | {"closed", "converted_to_draft", "edited"}:
        return "ignored"
    # 晚到的消息不能让已关闭的 PR 恢复，也不能把新 SHA 覆盖成旧值。
    source_time = pr.get("updated_at", "")
    # GitHub 时间戳使用统一的 UTC 格式，可以直接按时间字符串比较。
    if record and source_time and record.source_time > source_time:
        return "stale"
    was_open = record and record.state == "open"
    same_time = record and source_time == record.source_time
    new_head = not record or record.head != pr["head"]["sha"]
    if not record:
        record = Pull(repo=repo, number=pr["number"])
        s.add(record)
    record.source_time = source_time
    # 每个安装有独立的仓库访问范围，任务会用对应的安装 ID 申请令牌。
    record.installation = body["installation"]["id"]
    record.head = pr["head"]["sha"]
    record.title = pr["title"]
    record.author = pr["user"]["login"]
    record.url = f"https://github.com/{repo}/pull/{record.number}"
    record.updated_at = now()
    # 合并后 GitHub 也会返回 closed，优先判断 merged 才能区分两种结局。
    record.state = ("merged" if pr.get("merged") else "closed" if pr["state"] == "closed"
                    else "draft" if pr.get("draft") else "open")
    s.flush()
    base = pr.get("base", {}).get("ref", "")
    target = s.get(ReviewTarget, record.id)
    if target is None:
        # 旧库从未记录目标分支，首次取得分支名时不能把历史结果当成同一目标的基线。
        legacy = bool(base and s.scalar(select(Run.id).filter_by(pr_id=record.id).limit(1)))
        target = ReviewTarget(pr_id=record.id, base_ref="", needs_full=legacy)
        s.add(target)
    # 秒级时间戳无法判定先后，交给 Worker 用远端当前版本校准。
    target.conflicting = bool(same_time and (target.conflicting or new_head
                                              or (base and target.base_ref and base != target.base_ref)))
    if base and target.base_ref:
        target.needs_full |= base != target.base_ref
    elif action == "edited" and "base" in body.get("changes", {}):
        target.needs_full = True
    if base:
        target.base_ref = base
    # 编辑标题可能先于推送到达；若它已携带新提交，就不能等较旧的投递替它排队。
    if not auto or record.state != "open" or not (new_head or target.needs_full or action in TRIGGERS):
        return "synced"
    # delivery ID 只能去重原样重放。不同投递也可能指向同一个版本。
    prior = s.scalar(select(Run).filter_by(pr_id=record.id).order_by(Run.id.desc()))
    # 过期任务可能尚未完成审查，版本再次成为当前提交时允许重新排队。
    # 重新开放时，正在执行的任务可能已经读到了草稿或关闭状态，不能依赖它完成。
    if (not target.needs_full and prior and prior.head == record.head and prior.status != "stale"
            and (was_open or prior.status != "running")):
        return "duplicate"
    # 任务随投递记录一起提交，事务回滚时不会留下孤立的待执行任务。
    s.add(Run(pr_id=record.id, head=record.head, force_full=target.needs_full))
    target.needs_full = False
    return "queued"


def sync_comment(s, pr, event, action, body):
    thread = event == "pull_request_review_thread"
    # GitHub 的 thread 负载包含根评论和后续回复，根评论 ID 与 REST 一致。
    c = next(iter(body["thread"]["comments"]), None) if thread else body["comment"]
    if not c:
        return "ignored"
    # 直接评论用自身 ID，回复则用它所指向的根评论 ID 查找问题。
    root = c.get("in_reply_to_id") or c["id"]
    issue = s.scalar(select(Issue).filter_by(pr_id=pr.id, comment_id=root).with_for_update())
    # PR 中还有开发者自行发起的讨论，未匹配到本地问题时跳过。
    if not issue:
        return "ignored"
    if action not in ({"resolved", "unresolved"} if thread else {"created", "edited", "deleted"}):
        return "ignored"
    # 同一 PR 已持锁。删除为终态，GitHub 的删除事件可能仍携带最后一次编辑的时间。
    # 讨论只能用讨论本身的更新时间，根评论时间不能代表关闭、重新打开的先后。
    source = body["thread"] if thread else c
    stamp = source.get("updated_at") or source.get("created_at")
    version = datetime.fromisoformat(stamp).astimezone(CHINA).isoformat(timespec="microseconds") if stamp else ""
    prior = s.get(CommentVersion, (c["id"], thread))
    if prior and prior.action == "deleted":
        return "stale"
    current = None if thread else s.get(Comment, c["id"])
    if prior and action != "deleted":
        if version < prior.source_time or (action == "created" and prior.action == "edited"):
            return "stale"
        if version == prior.source_time and action == prior.action:
            if thread or (current and current.body == c.get("body")):
                return "duplicate"
            # 秒级时间戳无法区分两次编辑。有前文时只接受衔接当前版本的改动。
            previous = body.get("changes", {}).get("body", {}).get("from")
            if current and previous is not None and current.body != previous:
                return "stale"
    s.merge(CommentVersion(comment_id=c["id"], thread=thread, source_time=version, action=action))
    if thread:
        issue.thread_resolved = action == "resolved"
        label = "关闭" if issue.thread_resolved else "重新打开"
        # 此处只改讨论标志，不能变更问题本身的修复状态。
        s.add(History(issue_id=issue.id, status=issue.status, reason=f"GitHub 讨论已{label}"))
    elif action == "deleted":
        # 删除事件也可能先于本地同步到达，因此要先确认评论是否存在。
        if current:
            s.delete(current)
        # 删除普通回复不会影响原行评链接，删除根评论才清空这个入口。
        if root == c["id"]:
            issue.comment_url = ""
    else:
        # 使用评论原始创建时间，避免编辑旧回复时把它移到讨论末尾。
        timestamp = current.created_at if current else now()
        if c.get("created_at"):
            timestamp = datetime.fromisoformat(c["created_at"]).astimezone(CHINA).isoformat()
        # merge 以评论 ID 匹配记录，编辑事件会更新已有内容。
        s.merge(Comment(id=c["id"], issue_id=issue.id, author=c["user"]["login"],
                        body=c["body"], url=c.get("html_url", ""), created_at=timestamp))
    issue.updated_at = now()
    return "synced"
