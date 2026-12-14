"""校验模型的反馈与原始补丁，只有本批真实可评论的行才允许发布。"""
import re

from .model import ReplyError


def _storable(text):
    # PostgreSQL 不接受 NUL 或孤立代理码，不能让单条异常文本拖垮整批写入。
    return isinstance(text, str) and not re.search(r"[\x00\ud800-\udfff]", text)


def _anchor(added, line, snippet, side="RIGHT"):
    # 先按字面匹配，避免把源代码本身的一元加号剥掉。只处理明确的补丁前缀。
    text = snippet.strip()
    if added.get(line) == text:
        return line
    prefix = re.match((r"^-" if side == "LEFT" else r"^\+") + r"(?:\[([0-9]+)\])?[ \t]+", text)
    if prefix and text[prefix.end():] in added.values():
        # 带前缀和去前缀的原文都存在时，不能把评论挪到另一行。
        if text in added.values():
            return None
        text = text[prefix.end():]
        if prefix[1]:
            return line if prefix[1] == str(line) and added.get(line) == text else None
        if added.get(line) == text:
            return line
    # 模型数错行时只接受同文件唯一的整行原文，重复语句不能靠距离猜测。
    matches = [n for n, code in added.items() if code == text]
    if len(matches) == 1:
        return matches[0]


def _issue_error(issue, lines):
    # 原因只引用协议定义的字段，避免将模型提供的路径或源码带入日志。
    if not isinstance(issue, dict):
        return "不是 JSON 对象"
    fields = ("path", "snippet", "title", "description", "suggestion", "rule")
    for key in fields:
        if not _storable(issue.get(key)) or not issue[key].strip():
            return f"{key} 缺失或文本无效"
    if issue["path"] not in lines:
        return "path 不属于本批"
    # Python 的 bool 也是 int 的子类，不能让 true 命中第一行。
    line = issue.get("line")
    if type(line) is not int or line < 1:
        return "line 必须为正整数"
    if issue.get("severity") not in ("critical", "high", "medium", "low"):
        return "severity 无效"
    if issue.get("type") not in ("security", "bug", "performance", "quality"):
        return "type 无效"
    # 禁止外部回复设置数据库主键或处理状态。
    if issue.get("side", "RIGHT") not in ("LEFT", "RIGHT"):
        return "side 无效"
    if set(issue) - {*fields, "line", "severity", "type", "side"}:
        return "包含未允许的字段"


def _validate(reply, lines, proofs, scope=None, *, proof_paths=None, incomplete_files=None):
    """整批结构错误需重新请求，单项错误只过滤该项并标记覆盖不完整。"""
    if not isinstance(reply, dict):
        raise ReplyError("审查结果不是 JSON 对象")
    for key, kind in (("issues", list), ("checks", list), ("summary", str)):
        if not isinstance(reply.get(key), kind):
            raise ReplyError(f"{key} 缺失或类型错误")
    if not _storable(reply["summary"]):
        raise ReplyError("summary 包含无效字符")
    issues, verified, warnings = [], [], []

    def warn(message, path=None):
        warnings.append(message)
        if incomplete_files is not None:
            # 无法把不合规结果归到本批中的具体文件时，整批都需补审。
            if _storable(path) and path.strip() and path in lines:
                incomplete_files.add(path)
            else:
                incomplete_files.update(lines)

    corrected = 0
    sides = {}
    for pos, issue in enumerate(reply["issues"], 1):
        error = _issue_error(issue, lines)
        if error:
            warn(f"问题 #{pos}：{error}", issue.get("path") if isinstance(issue, dict) else None)
            continue
        added = lines[issue["path"]]
        side = issue.get("side", "RIGHT")
        # 唯一性按同文件所有可评论行判定，最终坐标仍须属于模型看到的批次。
        # 旧侧暂用负数区分同号的新旧行，协议和存储始终使用正行号与明确的 side。
        location = issue["path"], side
        if location not in sides:
            eligible = added if scope is None else scope.get(issue["path"], {})
            sides[location] = {abs(n): text for n, text in eligible.items() if (n < 0) == (side == "LEFT")}
        candidates = sides[location]
        line = _anchor(candidates, issue["line"], issue["snippet"], side)
        key = -line if side == "LEFT" and line else line
        if key not in added or candidates[line] != added[key]:
            warn(f"问题 #{pos}：snippet 无法唯一对应本文件指定侧的可评论行", issue["path"])
            continue
        corrected += line != issue["line"]
        issues.append(dict(issue, line=line, snippet=added[key]))

    # 只有有效复核才占用 ID，防止前一条格式错误阻断后续合法结论。
    pending = proofs.copy()
    missing = set(proofs)
    proof_paths = proof_paths or {}
    for pos, check in enumerate(reply["checks"], 1):
        prefix = f"复核 #{pos}："
        if not isinstance(check, dict):
            warn(prefix + "不是 JSON 对象")
            continue
        ident, verdict, reason = check.get("id"), check.get("verdict"), check.get("reason")
        # 复核只信任本批 ID 对应的目标路径，改名时旧路径可能已属于别的文件。
        path = proof_paths.get(ident) if type(ident) is int and ident in proofs else None
        if type(ident) is not int or ident not in pending:
            warn(prefix + "id 重复或不属于本批", path)
            continue
        missing.discard(ident)
        if verdict not in ("fixed", "open", "unknown"):
            warn(prefix + "verdict 无效", path)
            continue
        if not _storable(reason) or not reason.strip():
            warn(prefix + "reason 缺失或文本无效", path)
            continue
        allowed = pending.pop(ident)
        evidence = check.get("evidence")
        if verdict == "fixed" and (not isinstance(evidence, str) or evidence.strip() not in allowed):
            verdict, reason = "unknown", "未能在原问题所在变更块核实修复证据"
            warn(prefix + "evidence 未通过校验", path)
        # 原始证据仅用于比对，不允许模型附带字段覆盖处理状态。
        verified.append(dict(id=ident, verdict=verdict, reason=reason))
    # 无效结论已单独告警，完全遗漏的复核也不能算作完整覆盖。
    for i in sorted(missing):
        warn(f"遗漏历史问题 #{i} 的复核结论", proof_paths.get(i))
    verified.extend(dict(id=i, verdict="unknown", reason="模型未返回复核结论") for i in pending)
    summary = reply["summary"]
    if corrected:
        summary = f"按唯一原文纠正 {corrected} 条行号。\n" + summary
    return issues, verified, summary, warnings
