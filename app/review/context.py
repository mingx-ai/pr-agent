"""只读、固定提交的源码查询。目录和文件缓存仅在当前任务内共享。"""
import re
from pathlib import PurePosixPath

from ..github import MAX_SOURCE_BYTES
from .diff import SKIP

MAX_READS = 16
SOURCE = re.compile(r"\.(?:[cm]?[jt]sx?|pyi?|go|java|kt|rs|rb|php|c|h|cpp|hpp|cs|swift|scala|sql|vue|svelte|dart|sh|lua|ex|exs)$", re.I)
EXCLUDE = re.compile(r"(^|/)(\.|build/|target/|out/|coverage/|generated/|third_party/|secrets?/|"
                     r"[^/]*(?:credentials?|private[_-]?key|secrets?|passwords?)[^/]*$)|[\\\x00-\x1f\x7f\ud800-\udfff]", re.I)
SECRET = re.compile(r"(?:api[_-]?key|password|passwd|token|secret|authorization|private[_-]?key)\b['\"]?\s*[:=]"
                    r"|\bbearer\s+\S+|://[^/\s]+:[^/\s]+@|\b[A-Za-z0-9_+/=-]{40,}", re.I)
IDENT = re.compile(r"\b[^\W\d]\w{2,63}\b")
KEYWORDS = set("def function class return let var const void int bool str import from export public private "
               "static final async await for while try except catch throw true false none null new this self "
               "interface string number type package func else not and with pass".split())


def symbols(text):
    return {s for s in IDENT.findall(text) if s.lower() not in KEYWORDS}


def eligible(path):
    return (isinstance(path, str) and 0 < len(path) <= 240 and SOURCE.search(path)
            and not SKIP.search(path) and not EXCLUDE.search(path) and "" not in path.split("/"))


class CodeContext:
    def __init__(self, git, head, files, check=None):
        self.git = git
        self.head = head
        self.check = check
        self.blocked = {f["filename"] for f in files if not eligible(f.get("previous_filename", f["filename"]))}
        self.tree = None
        self.cache = {}

    def catalog(self, focus, names):
        if self.tree is None:
            if self.check:
                self.check()
            self.tree = {}
            for item in self.git.code_tree(self.head):
                path = item["path"]
                if (item["type"] == "blob" and item["mode"] in ("100644", "100755")
                        and type(item.get("size")) is int and 0 < item["size"] <= MAX_SOURCE_BYTES
                        and eligible(path) and path not in self.blocked and re.fullmatch("[0-9a-f]{40}", item["sha"])):
                    self.tree[path] = item["sha"]

        # 优先展示补丁里提到的模块、同目录和同语言的文件，不把整个仓库目录发给模型。
        terms = {s.lower() for s in names}
        folders = {PurePosixPath(p).parent for p in focus}
        extensions = {PurePosixPath(p).suffix for p in focus}

        def rank(path):
            file = PurePosixPath(path)
            return (path not in focus, file.stem.lower() not in terms, file.parent not in folders,
                    file.suffix not in extensions, path)

        files, size = [], 0
        for path in sorted(self.tree, key=rank)[:60]:
            size += len(path)
            if size > 3000:
                break
            files.append(path)
        return files

    def _read(self, path):
        sha = self.tree[path]
        if sha not in self.cache:
            if len(self.cache) >= MAX_READS:
                return []
            if self.check:
                self.check()
            # 失败和不可用文件也消耗读取名额，防止模型循环试探。
            self.cache[sha] = []
            text = self.git.code_blob(sha)
            if text and "PRIVATE KEY-----" not in text:
                self.cache[sha] = [line if len(line) <= 320 and not SECRET.search(line) else ""
                                   for line in text.splitlines()]
        return self.cache[sha]

    def query(self, request, files, names, focus):
        """只接受已展示的文件或符号。返回的行号来自真实文件，只在这些行上校验证据。"""
        if not isinstance(request, dict):
            raise ValueError
        tool = request.get("tool")
        if tool == "read_file" and set(request) == {"tool", "path", "line"}:
            path, line = request["path"], request["line"]
            if path not in files or type(line) is not int or line < 1:
                raise ValueError
            targets = [path]
        elif tool == "search_code" and set(request) == {"tool", "symbol"}:
            name = request["symbol"]
            if not isinstance(name, str) or name not in names:
                raise ValueError
            pattern = re.compile(r"\b" + re.escape(name) + r"\b")
            # 搜索优先找调用方和定义，命中当前修改行不能作为独立证据。
            targets = sorted(files, key=lambda p: (p in focus, name.lower() not in p.lower()))[:5]
        else:
            raise ValueError

        result, size = [], 0
        for path in targets:
            rows = self._read(path)
            if tool == "search_code":
                line = next((i for i, row in enumerate(rows, 1) if pattern.search(row)), 0)
            if not 1 <= line <= len(rows):
                continue
            excerpt = []
            for n in range(max(1, line-4), min(len(rows), line+4)+1):
                text = rows[n-1]
                if text.strip() and size + len(text) <= 2400:
                    size += len(text)
                    excerpt.append((n, text))
            if excerpt:
                result.append(dict(path=path, lines=excerpt))
                if len(result) == 3:
                    break
        return result
