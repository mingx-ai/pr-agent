"""审查执行顺序：锁定任务 → 比较版本 → 验证证据 → 保存问题 → 发布评论。"""
import os
from datetime import datetime

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Text, cast, delete, exists, select, text, update

from . import reviewer
from .activity import Activity, report
from .budget import Budget, BudgetExceeded
from .rules import active_rules
from .db import (Comment, DispatchLease, Issue, Pull, ReviewBatch, ReviewCoverage, ReviewFragments,
                 Run, change, fields, now)
from .github import GitHub, Superseded
from .review.context import CodeContext
from .run_state import ReviewTarget, current_run_id
from .settings import allowed, stored
from .repositories import lookup, permits


def require_current(s, run, *, lock=False):
    pr = s.get(Pull, run.pr_id, with_for_update=lock)
    if pr.state != "open" or current_run_id(s, pr) != run.id:
        raise Superseded
    policy = lookup(s, pr.repo)
    if policy and not permits(policy, pr.installation):
        raise Superseded


def current(git, head, pr=None):
    # 拉取变更与请求模型期间可能有人又推送了一次，写入前必须重新核对。
    pr = pr or git.pr()
    base = pr.get("base", {}).get("ref", "")
    if not git.expected_base:
        git.expected_base = base
    return (pr["state"] == "open" and not pr.get("draft") and pr["head"]["sha"] == head
            and git.expected_base == base)


def correct_conflict(db, observed, run, remote):
    """同秒反序的旧事件也可能在正确任务已经完成后才到达。"""
    if remote["state"] != "open" or remote.get("draft"):
        return
    with db.begin() as s:
        pr = s.get(Pull, observed.id, with_for_update=True)
        if pr.updated_at != observed.updated_at or current_run_id(s, pr) != run.id:
            return
        target = s.get(ReviewTarget, pr.id)
        target.conflicting = False
        pr.head, pr.updated_at = remote["head"]["sha"], now()
        base = remote.get("base", {}).get("ref", "")
        # 只有目标相同时，才能复用先到达的有效任务。否则需要重读整个 PR。
        if base == target.base_ref:
            ident = current_run_id(s, pr)
            if ident and s.get(Run, ident).status != "stale":
                return
        target.base_ref = base
        s.add(Run(pr_id=pr.id, head=pr.head, force_full=True))


def finish(s, run, status, error=""):
    # 过期轮次不能再重试，不保留含代码证据的临时批次。
    if status == "stale":
        s.execute(delete(ReviewBatch).filter_by(run_id=run.id))
    run.status, run.error, run.finished_at = status, error, now()
    # 从 Worker 成功领取任务开始计时，排队等待不计入执行耗时。
    run.duration = round((datetime.fromisoformat(run.finished_at) -
                          datetime.fromisoformat(run.started_at)).total_seconds(), 2)


def reconcile(s, run, result, delta, versions):
    """同一问题跨轮次沿用 ID。未返回旧问题并不表示它已经修复。"""
    # 模型执行期间可能有管理员修改状态，以下操作只使用加锁后再读取的结果。
    existing = list(s.scalars(select(Issue).filter_by(pr_id=run.pr_id).with_for_update()))
    # 用本地问题 ID 关联复核结果，不按模型输出顺序配对。
    checks = {c["id"]: c for c in result["checks"]}
    changed = {i.id for i in existing if i.updated_at != versions.get(i.id)}
    conflicts = changed.intersection(checks)
    # 同一文件的历史问题共用一次解析，缓存不跨提交。
    parsed = {}
    for issue in existing:
        # 复核使用旧坐标。完成后才将位置迁移至新版本，供下轮查询。
        if delta:
            issue.path, issue.line = reviewer.relocate(delta, fields(issue), parsed)
        # 人工忽略或接受的风险不被模型覆盖。
        check = checks.get(issue.id)
        if not check or issue.id in changed or issue.status not in {"open", "pending"}:
            continue
        # 缺少可靠证据时交给人工复核，不能把模型没有再提及当成修复。
        issue.verification = check["reason"]
        status = {"fixed": "fixed", "open": "open", "unknown": "pending"}[check["verdict"]]
        change(s, issue, status, "模型复核 · " + issue.verification)

    publish = []
    for item in result["issues"]:
        # 路径、规则、代码证据相同才考虑复用。重复代码在不同位置仍是独立的问题。
        match = next((i for i in existing if i.path == item["path"] and i.line == item["line"]
                      and i.side == item.get("side", "RIGHT")
                      and i.snippet.strip() == item["snippet"].strip() and i.type == item["type"]
                      and (i.rule == item["rule"] or i.title == item["title"])), None)
        if match:
            if match.id in changed:
                conflicts.add(match.id)
                continue
            # 同样的缺陷再次出现时重新打开原记录，保留原有讨论和时间线。
            if match.status == "fixed":
                change(s, match, "open", "同一风险再次出现")
            if match.comment_id or match.status not in {"open", "pending"}:
                continue
        else:
            match = Issue(pr_id=run.pr_id, **item)
            s.add(match)
            # 在提交前获取稳定的本地主键，同时用作远端评论的重试标识。
            s.flush()
            change(s, match, "open", "首次发现 · " + run.head[:8])
            existing.append(match)
        # 模型可能在同一批里重复给出同一发现，仅安排一次发布。
        if match.id not in publish:
            publish.append(match.id)
    # 空数组表示分析已完成但无需行评。None 代表尚未完成分析。
    run.publish_ids = publish
    run.summary, run.partial = result["summary"], result["partial"]
    if conflicts:
        run.partial = True
        run.summary = f"审查期间有 {len(conflicts)} 条历史问题发生更新，保留最新处理结果。\n" + run.summary
    if run.partial and "incomplete_files" in result:
        # 与问题、坐标和发布清单一起提交。没有可靠的文件记录时，下一轮不能猜测覆盖范围。
        missing = set(result["incomplete_files"])
        changed_paths = {i.path for i in existing if i.id in conflicts}
        missing.update(changed_paths)
        if missing:
            s.add(ReviewCoverage(run_id=run.id, incomplete_files=sorted(missing)))
            parts = {k: v for k, v in result.get("fragments", {}).items() if k not in changed_paths}
            if parts:
                s.add(ReviewFragments(run_id=run.id, completed=parts))
            run.summary = f"本轮有 {len(missing)} 个文件未完整覆盖。\n" + run.summary


def _supplement(files, changes, missing):
    # 先处理本次推送。上轮未覆盖的文件即使再次修改，也要用完整 PR 补丁替换增量，
    # 否则上轮漏掉、这次没改的行仍会被跳过。完全撤回的文件只保留真实增量供复核。
    targets = {f["filename"]: f for f in changes}
    count = 0
    for file in files:
        path = file["filename"]
        before = targets.get(path, {}).get("previous_filename", path)
        if path in missing or before in missing:
            targets[path] = file
            count += 1
    return list(targets.values()), count


def _restore_comparisons(git, covered, delta, check):
    # 上次推送撤回的代码可能已不在 PR 中。只对本次没有再修改的缺口取回原比较，
    # 同一对提交共用一次请求。历史比较仅给审查器使用，不能再次迁移问题坐标。
    targets = {f["filename"] for f in delta}
    comparisons = {}
    for path, saved in covered.items():
        if "comparison" not in saved:
            continue
        source = saved["comparison"]
        pair = source["base"], source["head"]
        if pair not in comparisons:
            check()
            comparisons[pair] = {f["filename"]: f for f in git.compare(*pair) or []}
        if path not in targets:
            # 整个文件已撤回时仍需复核历史问题，但不允许新增行评。
            delta.append(comparisons[pair].get(path, dict(filename=path)))
    return comparisons


def analyze(db, run, git, model, config=None):
    report(db, run.id, "fetching")
    with db() as s:
        rules = s.get(Activity, run.id).rules
        history = (Run.pr_id == run.pr_id, Run.id < run.id)
        # PostgreSQL 的 JSON 不支持直接比较。转文本后同时排除 SQL NULL 和 JSON null，保留空数组。
        previous = s.execute(select(Run.id, Run.head, Run.status).where(
            *history, cast(Run.publish_ids, Text) != "null").order_by(Run.id.desc()).limit(1)).first()
        force_full = run.force_full
        if previous and not force_full:
            # 基线之后未落库的任务仍可能改变过目标分支。
            force_full = s.scalar(select(exists().where(
                *history, Run.id > previous.id, Run.force_full.is_(True))))
        # 规则变化时重新覆盖整个 PR。旧版任务没有快照，按仅使用内置规范处理。
        prior = s.get(Activity, previous.id) if previous else None
        changed = rules != (prior.rules if prior else [])
        coverage = s.get(ReviewCoverage, previous.id) if previous and previous.status == "partial" else None
        fragments = s.get(ReviewFragments, previous.id) if coverage else None
        # 已处理问题不送入模型，但新发现也可能匹配它们，需保留版本以防重开刚确认的修复。
        versions = dict(s.execute(select(Issue.id, Issue.updated_at).filter_by(pr_id=run.pr_id)).all())
        pending = [fields(i) for i in s.scalars(select(Issue).filter_by(pr_id=run.pr_id)
                                               .where(Issue.status.in_(["open", "pending"])))]
    # 完整 PR 用来校验行评坐标，即使增量审查也需要读取。
    # 增量差异中撤销的改动不一定还能在 PR 页面定位。
    files = git.files()
    # 单独保留真实增量用于复核和行号迁移，补审不能把 PR 基线的偏移再次套用到历史问题上。
    history_delta = delta = None
    supplementary = 0
    if previous:
        history_delta = git.compare(previous.head, run.head) if previous.head != run.head else []
        if not (force_full or changed) and history_delta is not None:
            if previous.status == "completed":
                delta = history_delta
            elif coverage and coverage.incomplete_files:
                delta, supplementary = _supplement(files, history_delta, set(coverage.incomplete_files))

    def check():
        # Webhook 可在上一批等待模型时到达，不再为过期提交发起下一次请求。
        with db() as s:
            require_current(s, run)

    def batch(completed, total, paths):
        check()
        report(db, run.id, "analyzing", completed, total, paths)

    def usage(tokens):
        # 分批立即落库，后续失败、过期或进程退出也不丢失已报告的用量。
        with db.begin() as s:
            s.execute(update(Run).filter_by(id=run.id).values(tokens=Run.tokens + tokens))

    def checkpoint(position, fingerprint, result=None):
        # 同一提交的基线、待复核问题和模型也可能变化，不能仅按批号复用。
        with db.begin() as s:
            if result is None:
                row = s.get(ReviewBatch, (run.id, position))
                return row.result if row and row.fingerprint == fingerprint else None
            s.merge(ReviewBatch(run_id=run.id, position=position, fingerprint=fingerprint, result=result))

    # 正式审查器在发起每批请求前报告当前文件；测试替身只需提供审查结果。
    if model is None:
        covered, originals = {}, {}
        if fragments and delta is not None:
            touched = {p for f in history_delta for p in (f["filename"], f.get("previous_filename"))}
            covered = {p: saved for p, saved in fragments.completed.items() if p not in touched}
            originals = _restore_comparisons(git, covered, delta, check)
        context = None
        if callable(getattr(git, "code_tree", None)):
            # 同时核对本轮推送前的路径，避免敏感文件改名后被当成普通源码。
            prior_files = [dict(filename=p, previous_filename=s["comparison"]["before"])
                           for p, s in covered.items() if "comparison" in s]
            context = CodeContext(git, run.head, files + (history_delta or []) + prior_files, check)
        result = reviewer.review(files, pending, delta, rules=rules, progress=batch, config=config,
                                 usage=usage, checkpoint=checkpoint, history_delta=history_delta,
                                 covered=covered, originals=originals,
                                 budget=git.budget, context=context,
                                 deep_progress=lambda paths: report(db, run.id, "deepening", files=paths))
        if result["partial"]:
            missing = set(result["incomplete_files"])
            for path in missing.intersection(covered):
                if "comparison" in covered[path]:
                    result["fragments"].setdefault(path, {})["comparison"] = covered[path]["comparison"]
            for file in history_delta or []:
                path = file["filename"]
                if path not in missing:
                    continue
                before = file.get("previous_filename", path)
                lines = {str(i["id"]): i["line"] for i in pending if i["path"] == before}
                if lines or path != before or "\n-" in (file.get("patch") or ""):
                    result["fragments"].setdefault(path, {})["comparison"] = dict(
                        base=previous.head, head=run.head, before=before, lines=lines)
    else:
        result = model(files, pending, delta)
    report(db, run.id, "validating")
    if not current(git, run.head):
        return False
    # 不在远程请求期间锁住数据库。提交时再次确认 webhook 没有指向新版本。
    with db.begin() as s:
        require_current(s, run, lock=True)
        row = s.get(Run, run.id)
        if row.status != "running":
            return False
        row.mode = "full" if delta is None else "incremental"
        # 记录审查输入的文件列表，不把完整补丁复制到后台。
        row.files = [f["filename"] for f in (files if delta is None else delta)]
        # 领取时的历史消耗加本次总量。覆盖批次累加值，避免成功路径重复计数。
        row.tokens = run.tokens + result["tokens"]
        reconcile(s, row, result, history_delta, versions)
        if supplementary:
            row.summary = f"根据上轮覆盖记录，本轮计划补审 {supplementary} 个文件。\n" + row.summary
        # 完整结果与断点清理同事务提交，发布失败时沿用原有发布重试逻辑。
        # 新版本已落库，旧失败轮次不能再重试，及时清除其含代码片段的临时断点。
        obsolete = select(Run.id).where(*history, Run.status == "failed")
        s.execute(delete(ReviewBatch).where((ReviewBatch.run_id == run.id) | ReviewBatch.run_id.in_(obsolete)))
    return True


def publish(db, run_id, git):
    with db() as s:
        run = s.get(Run, run_id)
        require_current(s, run)
        issues = list(s.scalars(select(Issue).filter_by(pr_id=run.pr_id)))
        # 发布失败后可能有人已处理问题，重试只发仍待处理的行评。
        planned = [i for i in issues if i.id in run.publish_ids
                   and (i.comment_id or i.status in {"open", "pending"})]
        targets = [fields(i) for i in planned if not i.comment_id]
    # GitHub 端也使用稳定标记，处理发出评论后、保存响应前中断的情况。
    # 先完成行评再更新总览。没有新问题时仍需更新历史修复数量。
    if targets:
        # 网络调用在数据库事务之外完成，避免等待 GitHub 时阻塞人工处理。
        comments = git.publish(run.head, targets)
        with db.begin() as s:
            for i in targets:
                c = comments[i["id"]]
                issue = s.get(Issue, i["id"])
                issue.comment_id, issue.comment_url = c["id"], c["html_url"]
                # 根评论与 webhook 同步的回复使用相同主键空间。
                # 机器人自己的 webhook 若先到，merge 也不会插入第二份。
                s.merge(Comment(id=c["id"], issue_id=issue.id, author=getattr(git, "bot", os.getenv("GITHUB_BOT_LOGIN", "pr-agent[bot]")),
                                body=c["body"], url=c["html_url"]))
        # 行评与汇总之间也可能收到同 SHA 的改目标事件。
        with db() as s:
            require_current(s, run)
    # 待复核仍计入风险，误报和已接受的风险不计入待处理。
    active = [i for i in issues if i.status in {"open", "pending"}]
    risks = sum(i.type == "security" for i in active)
    # 这里统计的是当前修复存量，不是历史修复事件总次数。
    fixed = sum(i.status == "fixed" for i in issues)
    # 汇总只拼接受控字段，不允许模型输出触发 GitHub 提及或植入外链。
    coverage = "部分完成，存在未覆盖的变更" if run.partial else "已完成"
    counts = " · ".join(f"{label} {sum(i.severity == key for i in active)}"
                        for key, label in zip(("critical", "high", "medium", "low"), ("严重", "高", "中", "低")))
    scope = "增量审查" if run.mode == "incremental" else "全量审查"
    git.summary(f"### PR Agent · {scope} · {coverage}\n\n提交 `{run.head[:8]}` · 本轮行评 {len(planned)} 条"
                f"\n\n待处理 **{len(active)}**（含疑似安全风险 {risks}） · 已修复 {fixed}\n\n{counts}",
                head=run.head)
    return "partial" if run.partial else "completed"


def process(db, run_id, git=None, model=None):
    budget = Budget()
    # Redis 可能重复投递。数据库的条件更新保证同一轮只有一个执行者。
    with db.begin() as s:
        claimed = s.execute(update(Run).filter_by(id=run_id, status="queued")
                            .values(status="running", started_at=now()))
        # 没有抢到任务就直接退出，不能改写另一个执行者的状态。
        if not claimed.rowcount:
            return
        s.execute(delete(DispatchLease).filter_by(run_id=run_id))
        run = s.get(Run, run_id)
        pr = s.get(Pull, run.pr_id)
        target = s.get(ReviewTarget, run.pr_id)
        policy = lookup(s, pr.repo)
        # 在 Webhook 与领取之间可能已经撤权或关闭。此时禁止调用任何外部服务。
        # 同秒投递或旧库无时间戳时才允许远端校准。已知旧轮不能用滞后的响应回滚新提交。
        uncertain = pr.head != run.head and (target.conflicting if target else not pr.source_time)
        if (pr.state != "open" or (policy and not permits(policy, pr.installation))
                or (not uncertain and current_run_id(s, pr) != run.id)):
            finish(s, run, "stale")
            return
        # 领取任务和冻结规范同一事务完成。失败重试复用快照，避免发布时版本变化。
        activity = s.get(Activity, run_id)
        if activity is None:
            rules = active_rules(s)
            if policy and policy.rule_ids is not None:
                rules = [rule for rule in rules if rule["id"] in policy.rule_ids]
            s.add(Activity(id=run_id, rules=rules))
        else:
            activity.stage, activity.files, activity.updated_at = "preparing", [], now()
            if run.publish_ids is None:
                activity.completed = activity.total = 0
    error = ""
    # 按故障发生的步骤提示管理员排查，原始异常不返回前端。
    stage = "GitHub 授权或读取 PR"
    try:
        # 入队后可能收窄仓库范围。开始外部请求前再次检查，并固定整轮使用的凭据。
        config = stored(db)
        if not allowed(config, pr.repo):
            with db.begin() as s:
                finish(s, s.get(Run, run_id), "stale")
            return
        git = git or GitHub(pr.installation, pr.repo, pr.number, config=config)
        git.budget = budget
        git.expected_base = target.base_ref if target else ""
        # 仅当提交仍然有效且成功发布后，才能给出完成或部分完成状态。
        status = "stale"
        # 同一秒内的多次推送可能逆序送达。用远端当前提交纠正本地指针。
        # 只在本地没有收到更新事件时回写，避免覆盖并发投递的较新提交。
        remote = git.pr()
        if current(git, run.head, remote):
            if pr.head != run.head:
                with db.begin() as s:
                    s.execute(update(Pull).filter_by(id=pr.id, head=pr.head, updated_at=pr.updated_at,
                                                     state="open").values(head=run.head))
                    # 另一名 Worker 可能刚刚校准到了同一版本，以事务中的最终指向为准。
                    require_current(s, run)
                    if target:
                        s.get(ReviewTarget, pr.id).conflicting = False
            stage = "获取变更或模型审查"
            # 上次已保存模型响应时从发布步骤继续，不重复消耗 Token。
            if run.publish_ids is not None or analyze(db, run, git, model, config):
                stage = "发布 GitHub 评论"
                budget.start_publish()
                budget.timeout(20)
                report(db, run_id, "publishing")
                # 同一 PR 的远程写入必须串行，否则慢请求可能覆盖后发的汇总。
                # 两参数咨询锁与 Webhook 的单参数锁独立，不阻塞入队和人工处理。
                with db.begin() as guard:
                    if guard.bind.dialect.name == "postgresql":
                        guard.execute(text("SELECT set_config('lock_timeout', :ms, true)"),
                                      {"ms": str(int(1000 * budget.timeout(60)))})
                        guard.execute(text("SELECT pg_advisory_xact_lock(1, :id)"), {"id": run.pr_id})
                    budget.timeout(20)
                    status = publish(db, run_id, git)
        elif target and target.conflicting:
            correct_conflict(db, pr, run, remote)
    except Superseded:
        status = "stale"
    except (BudgetExceeded, SoftTimeLimitExceeded):
        status, error = "failed", f"{stage}时间预算耗尽，可重试继续本轮"
    except reviewer.BatchError as exc:
        # 仅展示由审查器从固定原因构造的提示，不透传第三方异常正文。
        status, error = "failed", str(exc)
    except Exception as exc:
        # 第三方异常可能含凭据和源码，只对外公开步骤和异常类型。
        status, error = "failed", f"{stage}失败（{type(exc).__name__}）"
    # 无论何种失败，都让后台能查到这一轮的终态与耗时。
    with db.begin() as s:
        finish(s, s.get(Run, run_id), status, error)
