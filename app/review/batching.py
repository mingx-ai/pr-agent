"""按变更块分片和装批，历史证据与本轮可评论范围分开计算。"""
import json
from dataclasses import dataclass, field
from hashlib import sha256

from .diff import HUNK, SKIP, _parse, _numbered_patch, _history, shifted_line, unanchored_deletion


@dataclass
class Batch:
    items: list = field(default_factory=list)
    lines: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)
    proof_paths: dict = field(default_factory=dict)
    fragments: dict = field(default_factory=dict)


def _parts(path, patch, reportable, old, max_chars, extra_size=0):
    def encode(text, lines, prior):
        item = dict(path=path, patch=text, reportable=[n for n in lines if n > 0], previous=prior)
        deleted = [-n for n in lines if n < 0]
        if deleted:
            item["deleted"] = deleted
        return json.dumps(item, ensure_ascii=False, separators=(",", ":"))

    item = encode(patch, reportable, old)
    if len(item) + 2 + extra_size <= max_chars:
        yield item, reportable, old
        return

    def single_side(rows, lines):
        # 大片段独立于调用边界。通常合并两片装满一批，有撤回上下文时首批可以只取一片，
        # 这样下次补审即使没有上一轮的上下文，分片坐标和指纹也保持一致。
        size = 0
        chunk, positions = [], {}
        limit = min(max_chars // 2, max_chars - extra_size)
        for row, n in zip(rows, lines, strict=True):
            # JSON 字符串的两侧引号恰好抵消转义换行的两个字符，另计数组逗号和行号。
            extra = len(json.dumps(row, ensure_ascii=False)) + 1 + len(str(abs(n)))
            if chunk and size + extra > limit:
                yield "\n".join(chunk), positions
                size, chunk, positions = 0, [], {}
                limit = max_chars // 2
            size += extra if chunk else len(encode(row, [n], [])) + 2
            chunk.append(row)
            positions[n] = lines[n]
        if chunk:
            yield "\n".join(chunk), positions

    def split_block(rows, start, left, header=""):
        # 仅按已经校验的行类型计数，不从源码中的数字反推行号。
        stop = start + sum(row.startswith(("+", " ")) for row in rows)
        lines = {n: reportable[n] for n in range(start, stop) if n in reportable}
        end = left + sum(row.startswith(("-", " ")) for row in rows)
        lines.update({-n: reportable[-n] for n in range(left, end) if -n in reportable})
        if not lines and not any(row.startswith("-") for row in rows):
            return
        text = header + "\n".join(rows)
        item = encode(text, lines, [])
        if len(item) + 2 + extra_size > max_chars and len(rows) > 1:
            if len(lines) == len(rows) and (len(lines) == stop-start or len(lines) == end-left):
                yield from single_side(rows, lines)
                return
            # 优先在上下文边界切分，保留完整的连续编辑。
            cuts = [i for i in range(1, len(rows)) if rows[i].startswith(" ") or rows[i-1].startswith(" ")]
            if cuts:
                mid = min(cuts, key=lambda i: abs(i - len(rows) // 2))
                first, second = rows[:mid], rows[mid:]
            else:
                # 整块替换没有上下文切点。将两侧分别按整行对半分，使相近区域仍在一批。
                # 这不是行级替换关系，历史修复证据仍从未拆分的原始变更计算。
                before = [r for r in rows if r.startswith("-")]
                after = [r for r in rows if r.startswith("+")]
                lmid, rmid = len(before)//2, len(after)//2
                if not (lmid or rmid):
                    yield text, lines
                    return
                first = before[:lmid] + after[:rmid]
                second = before[lmid:] + after[rmid:]
            next_line = start + sum(row.startswith(("+", " ")) for row in first)
            next_left = left + sum(row.startswith(("-", " ")) for row in first)
            # 子片段继续使用原始编号，不附加已经失效的整块行数。
            yield from split_block(first, start, left)
            yield from split_block(second, next_line, next_left)
            return
        yield text, lines

    # 优先把删除的保护条件和相邻调用放在一起。无法合并时，独立删除仍可定位在旧侧。
    headers = list(HUNK.finditer(patch))
    pending = ""
    anchors = {}
    for index, header in enumerate(headers):
        end = headers[index+1].start() if index+1 < len(headers) else len(patch)
        rows = patch[header.end()+1:end].splitlines()
        for text, lines in split_block(rows, int(header[3]), int(header[1]), header[0] + "\n"):
            # 同侧分片交给外层装批，避免撤回上下文长度变化导致已审的两片重新合成一片。
            if pending and any(n > 0 for n in anchors) != any(n > 0 for n in lines):
                merged = pending + "\n" + text
                if len(encode(merged, anchors | lines, [])) + 2 + extra_size <= max_chars:
                    pending, anchors = merged, anchors | lines
                    continue
            if pending:
                yield encode(pending, anchors, []), anchors, []
            pending, anchors = text, lines
    if pending:
        yield encode(pending, anchors, []), anchors, []
    # 旧坐标不一定出现在本轮 PR 补丁中，独立使用两次提交之间的局部证据。
    if old:
        history = encode("", {}, old)
        if len(history) + 2 <= max_chars:
            yield history, {}, old
        else:
            # 按问题保留完整证据，交给外层按预算组批，避免单条超限拖累其他复核。
            for prior in old:
                yield encode("", {}, [prior]), {}, [prior]


def plan_batches(files, previous, delta, history_delta, max_chars, max_batches, covered, policy, originals=None):
    # None 表示从基线全量扫描，空数组则表明已比较且无差异。
    current = {f["filename"]: f for f in files}
    incomplete = set()
    completed = {}
    batches = []
    scope = {}
    overflow = False
    size = 0
    # 补审使用该文件的整个 PR 补丁，只有两次提交间的真实差异可作为历史修复证据。
    history = history_delta if history_delta is not None else delta
    changes = {f["filename"]: f for f in history or []}
    # 跨文件移动也不等于删除风险。仅保留已知问题原文的交集，不把其他文件送给模型。
    snippets = {i["snippet"].strip() for i in previous}

    def moved_in(diff):
        return {row[1:].strip() for f in diff if snippets for row in (f.get("patch") or "").splitlines()
                if row.startswith("+") and row[1:].strip() in snippets}

    moved = moved_in(changes.values())
    prior_moves = {pair: moved_in(diff.values()) for pair, diff in (originals or {}).items()}
    # 全量回退也要复核已经从 PR 消失的文件，但这些文件不能再产生新行评。
    targets = {f["filename"]: f for f in delta} if delta is not None else {**changes, **current}
    for path, file in targets.items():
        change = changes.get(path)
        source = covered.get(path, {}).get("comparison") if delta is not None else None
        if source:
            pair = source["base"], source["head"]
            change = originals[pair].get(path)
            if not change:
                # 原比较已不可用时仍可审查当前 PR，但不能据此宣告旧缺口已完成。
                incomplete.add(path)
        before = source["before"] if source else (change or file).get("previous_filename", path)
        if any(SKIP.search(p) for p in (path, before, current.get(path, {}).get("previous_filename", path))):
            incomplete.add(path)
            continue
        try:
            added, anchors = _parse(file)
            if file is current.get(path):
                full, baseline = added, anchors
            else:
                full, baseline = _parse(current[path]) if path in current else ({}, {})
            reportable = {n: text for n, text in added.items() if full.get(n) == text}
        except ValueError:
            incomplete.add(path)
            continue

        old, proofs, prior = [], {}, {}
        if history is None:
            # PR 基线不是旧提交。即使回复声称已修复也不能据此自动关单。
            old, proofs = _history(previous, path, None, set())
        elif change:
            try:
                changed, prior = (added, anchors) if change is file else _parse(change)
                pending = previous
                if source:
                    # 旧问题已迁移到新版本。复核旧比较时只还原当时存在的问题及其原位置。
                    lines = source["lines"]
                    pending = [dict(i, path=before, line=lines[str(i["id"])])
                               for i in previous if str(i["id"]) in lines]
                # 找回此前被删除的基线行，不能仅凭新侧相同的数字就判定已恢复。
                restored = {i["line"]: changed.get(shifted_line(i["line"], full, baseline))
                            for i in pending if i.get("side") == "LEFT" and i["path"] == before
                            and not (i["line"] in baseline and baseline[i["line"]][2])}
                if change.get("status") == "added":
                    pending = [i for i in pending if i.get("side") == "LEFT"]
                old, proofs = _history(pending, before, prior, prior_moves[pair] if source else moved, restored)
            except ValueError:
                # 历史补丁不完整时仍审查当前 PR 可定位的变更行。
                incomplete.add(path)
        # 删除保护条件可能让原有 PR 新增行重新出现风险。历史证据仍取自两次提交之间。
        if delta is not None and path in current and file is not current[path] and (
                not reportable or unanchored_deletion(file["patch"], full, reportable)):
            file, added, reportable = current[path], full, full.copy()
        # 仅 PR 差异能确定 LEFT 行号，compare 的旧坐标属于上次提交。
        full_patch = path in current and file["patch"] == current[path]["patch"]
        removed_since = []
        if full_patch:
            reportable.update({-n: text for n, (text, _, removed) in baseline.items() if removed})
            if prior and change["patch"] != file["patch"]:
                removed_now = {text for text, _, removed in baseline.values() if removed}
                removed_since = [text for text, _, removed in prior.values() if removed and text and text not in removed_now]
        if path in current and not reportable:
            incomplete.add(path)
        if not reportable and not old:
            continue
        patch = _numbered_patch(file["patch"], added, reportable)
        extra = ""
        if removed_since:
            extra = ',"removed_since":' + json.dumps(removed_since, ensure_ascii=False, separators=(",", ":"))
            if len(extra) >= max_chars:
                incomplete.add(path)
                extra = ""
        # 只复用策略和完整 PR 补丁均相同的片段。保留首轮给撤回代码预留的字符数，
        # 否则补审时一整块恰好能合并，已审的前半段也会被重复发送。
        reserve, known, deferred = len(extra), set(), set()
        if full_patch or path not in current:
            digest = sha256((policy + patch).encode()).hexdigest()
            removed = sha256(extra.encode()).hexdigest() if extra else None
            saved = covered.get(path) if delta is not None else None
            if saved and saved.get("digest") == digest and (not extra or saved.get("removed") == removed):
                reserve, known = saved["reserve"], set(saved["parts"])
                deferred = set(saved.get("deferred", []))
            completed[path] = dict(digest=digest, reserve=reserve, removed=removed, parts=set(), deferred=[])
        for item, allowed, prior_items in _parts(path, patch, reportable, old, max_chars, reserve):
            if len(item) + 2 > max_chars or (not allowed and not prior_items):
                incomplete.add(path)
                continue
            key = sha256(item.encode()).hexdigest() if path in completed else None
            if extra and allowed and len(item) + len(extra) + 2 <= max_chars:
                # 重放撤回证据时仍绑定原分片，即使该片本轮跳过，也不能挪给下一片。
                item = item[:-1] + extra + '}'
                extra = ""
            # 复核用的旧问题可能被人工更新。可以延后重试，但不能直接沿用旧结论。
            if key in known and not prior_items:
                completed[path]["parts"].add(key)
                continue
            if key in deferred:
                incomplete.add(path)
                completed[path]["deferred"].append(key)
                continue
            if not batches or size + len(item) + 1 > max_chars:
                if len(batches) == max_batches:
                    # 当前片段放不下，后续较小的变更仍可能放进最后一批。
                    incomplete.add(path)
                    overflow = True
                    continue
                batches.append(Batch())
                size = 1
            scope[path] = reportable
            batch = batches[-1]
            batch.items.append(item)
            size += len(item) + 1
            batch.lines.setdefault(path, {}).update(allowed)
            batch.evidence.update({i["id"]: proofs[i["id"]] for i in prior_items})
            batch.proof_paths.update({i["id"]: path for i in prior_items})
            if key:
                batch.fragments.setdefault(path, set()).add(key)
        if extra:
            incomplete.add(path)
    # 先让未送审的片段用完一轮预算，再从头重试未核验的片段。新推送可能恰好
    # 撤回了所有未送审的文件，此时直接重排，避免一次没有模型调用的空补审。
    if not batches and any(s["deferred"] for s in completed.values()):
        retry = {p: dict(s, deferred=[]) for p, s in covered.items()}
        return plan_batches(files, previous, delta, history_delta, max_chars, max_batches, retry, policy, originals)
    if not overflow:
        for saved in completed.values():
            saved.pop("deferred")
    return batches, scope, incomplete, completed
