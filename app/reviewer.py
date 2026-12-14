"""按批执行审查，协调校验、重试、断点和消耗统计。"""
from hashlib import sha256
import json
import os

import httpx

from .review.agent import ReviewAgent
from .review.batching import plan_batches
from .review.diff import relocate
from .review.model import InvalidContent, ReplyError, TRUNCATED, _completion, check_model, parse_response, validate_base_url
from .review.prompts import DEEP_PROMPT, PROMPT, with_rules
from .review.validation import _anchor, _validate

# 单批按序列化后的字符数分组，令牌消耗以服务端 usage 为准。
# 优先保留完整文件；超限时保留连续替换的上下文，纯新增可以按整行拆分。
MAX_CHARS = 24000
# 同一轮共享请求上限，限制超大 PR 的请求次数。
MAX_BATCHES = 12


def _ask(content, rules, *, config=None, usage=None, retry_reason="", budget=None):
    # 管理员规则属于审查依据。仓库文本仍单独放在 user 消息，不能改变输出协议。
    prompt = PROMPT
    if retry_reason:
        # 只反馈本地校验原因，绝不把上一轮模型原文拼进系统指令。
        prompt += f"\n上次输出未通过校验（{retry_reason}）。请精简描述，按协议返回完整 JSON。"
    prompt = with_rules(prompt, rules)
    try:
        body = _completion([{"role": "system", "content": prompt}, {"role": "user", "content": content}],
                           config, budget.timeout(90) if budget else 90, retry_reason == TRUNCATED)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ReplyError("模型接口响应不是有效 JSON") from None
    return parse_response(body, usage)


class BatchError(RuntimeError):
    """可安全显示在管理员审查记录中的批次错误。"""


def _review_batch(content, rules, config, usage, lines, evidence, label, scope, proof_paths=None, budget=None,
                  check=None):
    # 只有输出不合规时多请求一次。鉴权、网络和配置问题直接报告，避免重复计费。
    reason = ""
    for attempt in range(2):
        if attempt and check:
            check()
        try:
            reply, _ = _ask(content, rules, config=config, usage=usage, retry_reason=reason, budget=budget)
            incomplete_files = set()
            found, checks, summary, warnings = _validate(reply, lines, evidence, scope, proof_paths=proof_paths,
                                                         incomplete_files=incomplete_files)
            if attempt:
                summary = f"{label}重试成功（{reason}）\n" + summary
            if warnings:
                summary = f"{label}过滤 {len(warnings)} 条不合规结果：" + "；".join(warnings[:3]) + "\n" + summary
            # 可选的深审提示不影响已经验证的发现。无效路径也不能作为覆盖缺口传给
            # Agent，否则一个错误提示就会让整批文件都触发源码查询。
            hints = reply.get("needs_context", [])
            if isinstance(hints, bool):
                needed = list(lines) if hints else []
            else:
                needed = [p for p in hints if isinstance(p, str) and p in lines] if isinstance(hints, list) else []
                if hints != needed:
                    summary += f"\n{label}已忽略无效的 needs_context 提示。"
            return dict(issues=found, checks=checks, summary=summary, partial=bool(warnings),
                        incomplete_files=sorted(incomplete_files), needs_context=list(dict.fromkeys(needed)))
        except ReplyError as exc:
            reason = str(exc)
            if attempt and isinstance(exc, InvalidContent):
                raise
        except httpx.HTTPStatusError as exc:
            raise BatchError(f"{label}模型服务返回 HTTP {exc.response.status_code}") from None
        except httpx.TimeoutException:
            raise BatchError(f"{label}模型请求超时") from None
        except httpx.HTTPError:
            raise BatchError(f"{label}模型连接失败") from None
        except (ValueError, RuntimeError):
            raise BatchError(f"{label}请检查模型配置和服务地址") from None
    raise BatchError(f"{label}重试 1 次后仍失败：{reason}") from None


def review(files: list[dict], previous: list[dict], delta: list[dict] | None, *,
           rules=(), progress=None, config=None, usage=None, checkpoint=None, history_delta=None,
           covered=None, budget=None, context=None, deep_progress=None, originals=None) -> dict:
    """首次审查使用 PR，增量审查遇到纯删除时回看该文件的 PR 差异。"""
    identity = [(config or {}).get(k, os.getenv("AI_" + k.upper())) for k in ("base_url", "model")]
    policy = sha256(json.dumps([PROMPT, DEEP_PROMPT if context else None, rules, identity],
                               sort_keys=True).encode()).hexdigest()
    batches, scope, incomplete, fragments = plan_batches(
        files, previous, delta, history_delta, MAX_CHARS, MAX_BATCHES, covered or {}, policy, originals)
    issues, checks, summaries = [], [], []
    tokens = 0

    def account(count):
        # 失败回复同样可能产生用量，复用断点时则不再累计。
        nonlocal tokens
        tokens += count
        if usage:
            usage(count)

    agent = ReviewAgent(context, _completion, config, budget, account, rules) if context else None
    scope_keys = {}
    failed_in_row = 0
    for completed, batch in enumerate(batches):
        lines, evidence, proof_paths = batch.lines, batch.evidence, batch.proof_paths
        if progress:
            progress(completed, len(batches), list(lines))
        content = "[" + ",".join(batch.items) + "]"
        result = None
        if checkpoint:
            # 只对输入和模型身份取摘要，凭据不参与持久化。增量与全量的修复证据不同。
            # 其他批次也可能引入重复原文或移动旧代码，使原本可用的证据失效。
            for path in lines:
                if path not in scope_keys:
                    scope_keys[path] = sha256(json.dumps(scope[path], sort_keys=True).encode()).hexdigest()
            inputs = [policy, context.head if context else None, delta is None, content, proof_paths,
                      {p: scope_keys[p] for p in lines}, {k: sorted(v) for k, v in evidence.items()}]
            fingerprint = sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
            result = checkpoint(completed, fingerprint)
        if result is None:
            label = f"第 {completed + 1}/{len(batches)} 批"
            try:
                result = _review_batch(content, rules, config, account, lines, evidence, label, scope, proof_paths,
                                       budget, context.check if context else None)
            except InvalidContent as exc:
                # 只隔离两次都没拿到可用正文的批次。配置、网络和协议错误仍走失败重试。
                # 连续两批失败时停止继续计费。没有一批可用时不能发布空的审查结论。
                failed_in_row += 1
                reason = f"{label}重试 1 次后仍失败：{exc}"
                if failed_in_row == completed + 1 and (len(batches) == 1 or failed_in_row == 2):
                    raise BatchError(reason) from None
                incomplete.update(lines)
                summaries.append(reason)
                if failed_in_row == 2:
                    for pending in batches[completed + 1:]:
                        incomplete.update(pending.lines)
                    break
                continue
            if agent:
                agent.run(batch, result, scope, deep_progress)
            if checkpoint and not result["partial"]:
                checkpoint(completed, fingerprint, result)
        failed_in_row = 0
        issues.extend(result["issues"])
        checks.extend(result["checks"])
        summaries.append(result["summary"])
        incomplete.update(result["incomplete_files"])
        for path, keys in batch.fragments.items():
            if path not in result["incomplete_files"]:
                fragments[path]["parts"].update(keys)
            elif "deferred" in fragments[path]:
                # 初审已收到结果，深审或校验仍有缺口。只调整顺序，不能计入成功覆盖。
                fragments[path]["deferred"].extend(sorted(keys))
    if checks:
        counts = [sum(c["verdict"] == value for c in checks) for value in ("fixed", "open", "unknown")]
        summaries.insert(0, "历史复核 · 已修复 {} · 仍存在 {} · 待核实 {}".format(*counts))
    # 未调用模型的空变更不消耗令牌，覆盖情况由 partial 单独表示。
    report = dict(issues=issues, checks=checks, summary="\n".join(summaries) or "无可审查的变更行",
                  partial=bool(incomplete), incomplete_files=sorted(incomplete), tokens=tokens)
    if incomplete:
        report["fragments"] = {path: dict(saved, parts=sorted(saved["parts"]))
                               for path, saved in fragments.items()
                               if path in incomplete and (saved["parts"] or saved.get("deferred"))}
    return report
