"""GitHub 补丁解析、行号迁移与历史问题的局部证据。"""
import re

# 块头可能带函数名，只有两组范围用于恢复左右行号。
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*$", re.M)
# 同时检查新旧路径，防止改名后泄露凭据或发送大段构建产物。
SKIP = re.compile(r"(^|/)(\.env(?:\..*)?|\.npmrc|\.netrc|id_(rsa|ed25519)|credentials.*|"
                  r"secrets?\..*|.*\.(pem|key|p12|pfx|lock|min.js|map)|package-lock.json)$|"
                  r"(^|/)(vendor|node_modules|dist)/", re.I)


def _parse(file):
    """核实每个变更块的行数，同时保留历史行所在块的修复证据。"""
    # 解析上限与单轮模型预算分开，超出一轮容量的补丁可分多轮覆盖。
    patch = file.get("patch") or ""
    if not patch.startswith("@@ ") or len(patch) > 2_000_000 or patch.count("\n") > 100_000:
        raise ValueError
    added, anchors = {}, {}
    deleted = 0
    # GitHub 可能截断 patch。块头缺省的长度为 1，显式 0 代表空侧。
    headers = list(HUNK.finditer(patch))
    if not headers or headers[0].start():
        raise ValueError
    for i, header in enumerate(headers):
        left, nleft, right, nright = header.groups()
        old, new = int(left), int(right)
        if (not old and int(nleft or 1)) or (not new and int(nright or 1)):
            raise ValueError
        # 分隔符换行不属于源代码。空白上下文仍有一个空格前缀。
        end = headers[i + 1].start() if i + 1 < len(headers) else len(patch)
        edits = set()
        # 连续的删除、插入属于同一处编辑。上下文行隔开的另一处修改不能作为替换证据。
        for row in patch[header.end() + 1:end].splitlines():
            # 文件末尾的换行标志不占用任意一侧的代码行。
            if row == r"\ No newline at end of file":
                continue
            if not row or row[0] not in " +-":
                raise ValueError
            # 去掉左右空白，允许模型省略缩进。内部空白仍必须完全相同。
            text = row[1:].strip()
            if row[0] == "+":
                added[new] = text
                edits.add(text)
            else:
                anchors[old] = (text, edits, row[0] == "-")
                if row[0] == " ":
                    edits = set()
                old += 1
            # 删除只消耗旧侧行号，上下文则让两侧都前进一行。
            if row[0] == "-":
                deleted += 1
            else:
                new += 1
        if old != int(left) + int(nleft or 1) or new != int(right) + int(nright or 1):
            raise ValueError
    # 恰好在两个完整块之间截断时，只有文件级统计可以发现缺失。
    if file.get("additions", len(added)) != len(added) or file.get("deletions", deleted) != deleted:
        raise ValueError
    return added, anchors


def relocate(delta: list[dict], issue: dict, cache=None) -> tuple[str, int]:
    """将原提交上的问题位置映射到新提交，不为被替换的行猜测位置。"""
    path, line = issue["path"], issue["line"]
    if cache is None:
        cache = {}
    if path not in cache:
        # 匹配旧侧路径。改名后同名新建的文件不能继承原问题。
        file = next((f for f in delta if f.get("previous_filename", f["filename"]) == path
                     and f.get("status") != "added"), None)
        if file is None:
            cache[path] = path, {}, {}
        else:
            try:
                cache[path] = file["filename"], *_parse(file)
            except ValueError:
                # 纯改名和不完整 patch 都只能可靠地映射路径。
                cache[path] = file["filename"], {}, {}
    target, added, anchors = cache[path]
    # 删除行绑定 PR 基线，后续推送只移动新侧。文件改名仍需更新路径。
    if issue.get("side") == "LEFT":
        return target, line
    # 只迁移唯一的原文移动；重复语句或改写后的代码不猜测目标。
    if line in anchors and anchors[line][2]:
        text = issue["snippet"].strip()
        moved = [n for n, code in added.items() if code == text]
        if anchors[line][0] == text and len(moved) == 1 and sum(
                removed and code == text for code, _, removed in anchors.values()) == 1:
            return target, moved[0]
        return target, line
    return target, shifted_line(line, added, anchors)


def shifted_line(line, added, anchors):
    # 先扣掉目标之前的删除行，得到去掉所有新增行后的中间位置。
    # 再按新侧行号依次插回新增行，连续插入时比较的是更新后的位置。
    shifted = line - sum(1 for n, (_, _, removed) in anchors.items() if removed and n < line)
    for n in added:
        if n <= shifted:
            shifted += 1
    return shifted


def unanchored_deletion(patch, full, reportable):
    # 纯删除始终复查。替换为基线内容时，只需复查同块里仍属 PR 的上下文，
    # 避免一处已完全撤销的编辑触发无关的全文件复查。相同原文不能代替坐标。
    deleted = replaced = anchored = False
    for row in [*patch.splitlines(), " "]:
        if row.startswith((" ", "@@ ")):
            if deleted and not anchored and (not replaced or nearby):
                return True
            deleted = replaced = anchored = False
            if row.startswith("@@ "):
                _, _, start, count = HUNK.fullmatch(row).groups()
                new = int(start)
                nearby = any(n in full and n not in reportable for n in range(new, new + int(count or 1)))
            else:
                new += 1
        elif row.startswith("+"):
            replaced = True
            anchored |= new in reportable
            new += 1
        elif row.startswith("-"):
            deleted = True
    return False


def _numbered_patch(patch, added, reportable):
    # 使用已校验的 GitHub 坐标。增量中恢复到基线的行仅作为上下文。
    numbers = iter(added)
    rows = patch.splitlines()
    for index, row in enumerate(rows):
        if row.startswith("@@ "):
            old = int(HUNK.fullmatch(row)[1])
        elif row.startswith("+"):
            number = next(numbers)
            if number in reportable:
                rows[index] = f"+[{number}] {row[1:]}"
        elif row.startswith((" ", "-")):
            if row.startswith("-") and -old in reportable:
                rows[index] = f"-[{old}] {row[1:]}"
            old += 1
    return "\n".join(rows)


def _history(previous, before, anchors, inserted, restored=None):
    old, proofs = [], {}
    for issue in previous:
        if issue["path"] != before:
            continue
        if issue.get("side") == "LEFT":
            # 旧侧行号不是上轮 HEAD 的行号。仅核实在基线对应位置恢复的同一原文。
            text = issue["snippet"].strip()
            if anchors is not None and (not restored or restored.get(issue["line"]) != text):
                continue
            item = {k: issue[k] for k in ("id", "line", "snippet", "title", "description", "side")}
            proofs[issue["id"]] = set()
            if anchors is not None:
                item["change"] = dict(removed=False, added=[text])
                proofs[issue["id"]].add(text)
            old.append(item)
            continue
        anchor = anchors.get(issue["line"]) if anchors is not None else None
        # 比较中没有触及旧位置时沿用原状态，不能因同文件其他修改把它改成待复核。
        if anchors is not None and not anchor:
            continue
        item = {k: issue[k] for k in ("id", "line", "snippet", "title", "description")}
        proof = set()
        if anchor and anchor[0] == issue["snippet"].strip():
            text, edits, removed = anchor
            if not removed and not edits:
                continue
            item["change"] = dict(removed=removed, added=sorted(edits))
            # 整行移动不能当作删除修复；纯删除要求引用被删原文。
            if not removed or text not in inserted:
                proof = edits - {"", text} if edits else {text}
        old.append(item)
        proofs[issue["id"]] = proof
    return old, proofs
