"""在初审和发布之间按需查询源码。整批深审通过校验后才合并结论。"""
import json
import re

import httpx

from ..github import Superseded
from .context import symbols
from .model import parse_response
from .prompts import DEEP_PROMPT, with_rules
from .validation import _validate

# 多批共享上限。用量由兼容接口报告，缺失时仍有轮次、输出、工具和时间限制。
MAX_CALLS = 8
MAX_QUERIES = 12
MAX_TOKENS = 32000
RISK = re.compile(r"(?<![a-z])(?:auth(?:[nz](?![a-z])|enticat|ori[sz]|(?![a-z]))|permission|privilege|"
                  r"acl\b|rbac|login|oauth|jwt|access[ _-]?control|"
                  r"payment|refund|withdraw|transfer|balance|transaction|commit\(|rollback|migration|"
                  r"mutex|lock\b|synchronized|concurrent|idempoten|encrypt|decrypt|drop\s+table|delete\s+from)"
                  r"|鉴权|权限|支付|退款|事务|幂等|并发", re.I)


class LimitReached(Exception):
    """额外深审达到限额，不影响其他批次初审。"""


def _risky(text):
    # 拆开驼峰标识符再匹配。auth 不能把 author 之类的普通字段当作鉴权改动。
    return RISK.search(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text))


def _focus(changes, result, paths):
    focus = set(result.pop("needs_context", ())) | set(result["incomplete_files"])
    focus.update(i["path"] for i in result["issues"] if i["severity"] in ("critical", "high") or i["type"] == "security")
    focus.update(paths[c["id"]] for c in result["checks"] if c["verdict"] == "unknown")
    for item in changes:
        if (_risky(item["path"]) or any(_risky(row) for row in item.get("removed_since", []))
                or any(_risky(row) for row in item["patch"].splitlines() if row.startswith(("+", "-")))):
            focus.add(item["path"])
    return focus


def _decide(reply, seen, names, candidates, checks, batch, scope):
    # 核实工具真的返回过这行，且它与目标改动有共同标识符。模型不能引用未读行或用原行自证。
    proofs = reply["evidence"]
    if not isinstance(proofs, list) or not isinstance(reply["dismissed"], list):
        raise ValueError
    links = {p: set() for p in names}
    for proof in proofs:
        target, path, line = proof["target"], proof["path"], proof["line"]
        text = seen.get((path, line))
        symbol = proof["symbol"]
        if (type(line) is not int or not text or not isinstance(proof["quote"], str)
                or text.strip() != proof["quote"].strip() or symbol not in names[target]
                or symbol not in symbols(text) or (path == target and line in scope.get(path, {}))):
            raise ValueError
        links[target].add(symbol)
    if not all(links.values()):
        raise ValueError

    dismissed = set()
    for decision in reply["dismissed"]:
        ident, ref, reason = decision["id"], decision["evidence"], decision["reason"]
        if (type(ident) is not int or ident not in candidates or ident in dismissed
                or type(ref) is not int or not 0 <= ref < len(proofs)
                or not isinstance(reason, str) or not reason.strip()
                or proofs[ref]["target"] != candidates[ident]["path"]
                or proofs[ref]["symbol"] not in symbols(candidates[ident]["snippet"])):
            raise ValueError
        dismissed.add(ident)

    # 跨文件证据不可代替旧问题所在变更块的修复证据，也不能把评论定位到未改动的文件。
    pending = {c["id"]: batch.evidence[c["id"]] for c in checks if c["verdict"] == "unknown"}
    issues, verified, _, warnings = _validate(dict(summary="", issues=reply["issues"], checks=reply["checks"]),
        {p: batch.lines[p] for p in names}, pending, scope, proof_paths=batch.proof_paths)
    if warnings or any(not symbols(i["snippet"]) & links[i["path"]] for i in issues):
        raise ValueError
    if any(c["verdict"] == "unknown" for c in verified):
        raise ValueError
    refs = sorted({f"{p['path']}:{p['line']}" for p in proofs})
    return dismissed, issues, {c["id"]: c for c in verified}, refs


def _message(role, payload):
    return dict(role=role, content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


class ReviewAgent:
    def __init__(self, context, completion, config, budget, account, rules):
        self.context = context
        self.completion = completion
        self.config = config
        self.budget = budget
        self.account = account
        self.prompt = with_rules(DEEP_PROMPT, rules)
        self.calls = self.queries = self.tokens = 0

    def _usage(self, count):
        self.tokens += count
        self.account(count)

    def run(self, batch, result, scope, progress):
        changes = [json.loads(item) for item in batch.items]
        focus = _focus(changes, result, batch.proof_paths)
        if not focus:
            return
        if progress:
            progress(sorted(focus))
        checks = [c for c in result["checks"] if batch.proof_paths[c["id"]] in focus]
        candidates = {i: c for i, c in enumerate(result["issues"], 1) if c["path"] in focus}
        start, queries = self.calls, self.queries
        try:
            dismissed, issues, verified, refs = self._investigate(
                focus, changes, candidates, checks, batch, scope)
        except Superseded:
            raise
        except (LimitReached, httpx.HTTPError, ValueError, RuntimeError, TypeError, KeyError, RecursionError) as exc:
            # 工具不可用、证据造假、超出限额均不能静默通过，或覆盖初审已核准的发现。
            result["partial"] = True
            result["incomplete_files"] = sorted(focus.union(result["incomplete_files"]))
            for check in checks:
                if check["verdict"] == "fixed":
                    check.update(verdict="unknown", reason="深度审查未能核实修复")
            reason = "上下文或证据未通过校验"
            if isinstance(exc, LimitReached):
                reason = "达到本轮调用或用量上限"
            elif isinstance(exc, httpx.HTTPError):
                reason = "外部服务调用失败"
            result["summary"] += f"\n深度审查未完成（{reason}），已保留初审发现，相关文件待补审。"
            return
        result["issues"] = [c for i, c in enumerate(result["issues"], 1) if i not in dismissed]
        for issue in issues:
            if not any(i.get("side", "RIGHT") == issue.get("side", "RIGHT")
                       and all(i[k] == issue[k] for k in ("path", "line", "type", "rule")) for i in result["issues"]):
                result["issues"].append(issue)
        result["checks"] = [verified.get(c["id"], c) for c in result["checks"]]
        result["summary"] += (f"\n深度审查 · {self.calls-start} 轮 · {self.queries-queries} 次查询 · "
                              f"排除 {len(dismissed)} 项 · 依据 " + "、".join(refs[:6]))

    def _investigate(self, focus, changes, candidates, checks, batch, scope):
        changes = [item for item in changes if item["path"] in focus]
        names = {p: set() for p in focus}
        for item in changes:
            names[item["path"]].update(symbols(item["patch"]))
            names[item["path"]].update(symbols("\n".join(item.get("removed_since", []))))
            for old in item["previous"]:
                names[item["path"]].update(symbols(old["snippet"]))
        known = set.union(*names.values())
        if self.calls + 2 > MAX_CALLS or self.tokens >= MAX_TOKENS or self.queries >= MAX_QUERIES:
            raise LimitReached
        files = self.context.catalog(focus, known)
        if not files:
            raise ValueError
        messages = [dict(role="system", content=self.prompt),
                    _message("user", dict(changes=changes, focus=sorted(focus), files=files,
                                         candidates=candidates, checks=checks))]
        seen, requested = {}, set()
        for turn in range(3):
            if self.context.check:
                self.context.check()
            timeout = self.budget.timeout(90) if self.budget else 90
            self.calls += 1
            body = self.completion(messages, self.config, timeout, False, 4096)
            reply, _ = parse_response(body, self._usage)
            if not isinstance(reply, dict):
                raise ValueError
            if reply.get("action") == "finish":
                return _decide(reply, seen, names, candidates, checks, batch, scope)
            queries = reply.get("queries")
            if reply.get("action") != "query" or not isinstance(queries, list) or not 1 <= len(queries) <= 2:
                raise ValueError
            if (turn == 2 or self.calls >= MAX_CALLS or self.tokens >= MAX_TOKENS
                    or self.queries + len(queries) > MAX_QUERIES):
                raise LimitReached
            results = []
            for query in queries:
                key = json.dumps(query, sort_keys=True)
                if key in requested:
                    raise ValueError
                requested.add(key)
                self.queries += 1
                excerpts = self.context.query(query, files, known, focus)
                for excerpt in excerpts:
                    for n, row in excerpt["lines"]:
                        seen[excerpt["path"], n] = row
                        known.update(symbols(row))
                results.append(excerpts)
            # 只回传通过白名单的操作，不把模型的其他输出提升为系统指令。
            messages.append(_message("assistant", dict(action="query", queries=queries)))
            messages.append(_message("user", dict(results=results, remaining_rounds=2-turn)))
