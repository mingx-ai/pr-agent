"""用真实 GitHub patch 格式验证审查边界，仅替换外部 HTTP 请求。"""

import json

import httpx
import pytest

from app import reviewer


# 首段包含上下文和被删行，第二段重新定位行号。
FILE = {"filename": "a.py", "status": "modified",
        "patch": "@@ -1,2 +1,2 @@\n keep\n-old\n+first\n@@ -8 +8 @@\n-safe\n+risky(x)"}
# 第一行是上下文，只有第 2 和第 8 行是新侧可评论的位置。
ISSUE = {"path": "a.py", "line": 8, "snippet": "risky(x)", "title": "缺少检查",
         "description": "输入不合法时会异常", "suggestion": "检查参数",
         "severity": "high", "type": "bug", "rule": "input-check"}
# 旧问题复用同一片段，便于验证新旧侧的行号和原文是否都匹配。
OLD = dict(ISSUE, id=3, status="open")
# evidence 是模型返回的内部校验字段，不写入对外结果。
FIX = {"id": 3, "verdict": "fixed", "reason": "已使用安全函数", "evidence": "safe(x)"}


@pytest.fixture
def model(monkeypatch):
    # 任何一次 HTTP 请求都留在本地，连错误分支也不访问外部服务。
    for key, value in {"AI_BASE_URL": "https://ai.invalid/v1/",
                       "AI_API_KEY": "secret", "AI_MODEL": "demo"}.items():
        monkeypatch.setenv(key, value)
    # 默认返回空的合法报告。每个用例只改动自己关心的字段。
    answer = {"issues": [], "checks": [], "summary": "完成"}
    requests = []

    def post(url, **kwargs):
        # 同时检查路径、身份，以及角色隔离。
        assert url == "https://ai.invalid/v1/chat/completions"
        assert kwargs["headers"]["Authorization"] == "Bearer secret"
        payload = kwargs["json"]
        assert payload["model"] == "demo"
        system, user = payload["messages"]
        assert system["role"] == "system" and user["role"] == "user"
        # 记录模型能看到的内容，保证跳过的文件没有离开进程。
        requests.append(user["content"])
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
            "usage": {"total_tokens": 42},
        })

    # 仅替换网络边界，保留生产代码的解析、校验和汇总。
    monkeypatch.setattr(httpx, "post", post)
    return answer, requests


def test_full_review(model):
    # 完整校验工作流使用的结果形状，避免漏掉计费或覆盖信息。
    model[0]["issues"] = [ISSUE]
    assert reviewer.review([FILE], [], None) == {
        "issues": [ISSUE], "checks": [], "tokens": 42, "partial": False, "incomplete_files": [], "summary": "完成"}


@pytest.mark.parametrize("change", [
    # 模型不能伪造位置、证据、类型，也不能把布尔值当作行号。
    {"line": 1, "snippet": "keep"}, {"line": True}, {"path": "b.py"},
    {"snippet": "safe"}, {"type": "fake"}, {"severity": "normal"}, {"rule": ""},
    {"title": "NUL\0"}, {"description": "\ud800"}, {"id": 123},
])
def test_invalid_issue_is_filtered(model, change):
    # 同批有效结果必须保留，过滤后不能标记为完整审查。
    model[0]["issues"] = [dict(ISSUE, **change), ISSUE]
    result = reviewer.review([FILE], [], None)
    assert result["partial"] and result["issues"] == [ISSUE]
    assert len(model[1]) == 1


def test_incremental_intersection(model):
    # first 只在原 PR 中新增。reverted 仅在本次推送新增，实际恢复到基线。
    delta = dict(FILE, patch="@@ -7,2 +7,2 @@\n-other\n+reverted\n-foo\n+risky(x)")
    model[0]["issues"] = [ISSUE]
    assert reviewer.review([FILE], [], [delta])["issues"] == [ISSUE]
    # 确认全量数据只用于本地核验，没有把历史差异再发给模型。
    assert "first" not in model[1][0]
    # 两组坐标均有真实的代码原文，但分别缺少一种差异的支持。
    for line, snippet in [(2, "first"), (7, "reverted")]:
        model[0]["issues"] = [dict(ISSUE, line=line, snippet=snippet)]
        result = reviewer.review([FILE], [], [delta])
        assert result["partial"] and not result["issues"]


@pytest.mark.parametrize("patch,full", [
    ("@@ -8,2 +8 @@\n-guard()\n risky(x)", "@@ -7,0 +8 @@\n+risky(x)"),
    ("@@ -8,2 +8,2 @@\n-guard()\n risky(x)\n+other()", "@@ -7,0 +8,2 @@\n+risky(x)\n+other()"),
    ("@@ -7,2 +7,2 @@\n-guard()\n+pass\n risky(x)", "@@ -7,0 +8 @@\n+risky(x)"),
    # 保护条件恢复为基线的 pass，另一处也新增同名 pass。必须按坐标判断编辑块能否定位。
    ("@@ -7,2 +7,3 @@\n-guard()\n+pass\n risky(x)\n+pass", "@@ -7,0 +8,2 @@\n+risky(x)\n+pass"),
])
def test_removed_guard_rechecks_remaining_pr_lines(model, patch, full):
    # 已修复的问题不在 previous 中。删掉保护后，旧调用仍是 PR 新增行。
    current = dict(FILE, patch=full)
    model[0]["issues"] = [ISSUE]
    result = reviewer.review([current], [], [dict(FILE, patch=patch)])
    assert result["issues"] == [ISSUE] and not result["partial"]
    assert "+[8] risky(x)" in model[1][0]
    assert json.loads(model[1][0])[0]["removed_since"] == ["guard()"]


@pytest.mark.parametrize("incremental", [False, True])
def test_pr_with_only_deletions_uses_verified_left_side(model, incremental):
    deletion = dict(FILE, patch="@@ -8 +7,0 @@\n-guard()")
    removed = dict(ISSUE, side="LEFT", snippet="guard()")
    model[0]["issues"] = [removed]
    result = reviewer.review([deletion], [], [deletion] if incremental else None)
    assert not result["partial"] and result["issues"] == [removed]
    item, = json.loads(model[1][0])
    assert item["deleted"] == [8] and not item["reportable"] and "-[8] guard()" in item["patch"]
    # 撤回 PR 新增的整个文件已恢复基线，无需为它报告覆盖缺口。
    assert not reviewer.review([], [], [deletion])["partial"]
    assert len(model[1]) == 1


def test_same_number_on_both_sides_cannot_exchange_evidence(model):
    file = dict(FILE, patch="@@ -2 +1,0 @@\n-guard()\n@@ -3,0 +2 @@\n+risky(x)")
    left = dict(ISSUE, line=2, side="LEFT", snippet="guard()")
    right = dict(ISSUE, line=2)
    model[0]["issues"] = [dict(left, side="RIGHT"), dict(right, side="LEFT"), left, right]
    result = reviewer.review([file], [], None)
    assert result["partial"] and result["issues"] == [left, right]


def test_left_issue_cannot_be_shifted_or_closed_by_unrelated_new_side_edit(model):
    old = dict(OLD, side="LEFT", snippet="guard()")
    delta = dict(FILE, patch="@@ -1,0 +1 @@\n+other()\n@@ -8 +9 @@\n-guard()\n+safe(x)")
    assert reviewer.relocate([delta], old) == ("a.py", 8)
    model[0]["checks"] = [FIX]
    assert not reviewer.review([delta], [old], [delta])["checks"]
    restored = dict(FILE, patch="@@ -7,0 +8 @@\n+guard()")
    model[0]["checks"] = [dict(FIX, evidence="guard()")]
    assert reviewer.review([], [old], [restored])["checks"][0]["verdict"] == "fixed"


def test_reverted_pr_still_has_fix_evidence(model):
    # 修复恰好撤销了 PR 的整个文件，仍可从上次提交到 HEAD 的差异核实。
    delta = dict(FILE, patch="@@ -8 +8 @@\n-risky(x)\n+safe(x)")
    model[0]["checks"] = [FIX]
    assert reviewer.review([], [OLD], [delta])["checks"] == [
        {"id": 3, "verdict": "fixed", "reason": "已使用安全函数"}]


@pytest.mark.parametrize("patch", [
    # 跨块拼凑证据、模型编造替换内容均不能关闭问题；无关改动单独验证不复核。
    "@@ -2 +2 @@\n-a\n+safe(x)\n@@ -8 +8 @@\n-risky(x)\n+bad(x)",
    "@@ -8 +8 @@\n-risky(x)\n+bad(x)",
])
def test_unproven_fix_is_unknown(model, patch):
    model[0]["checks"] = [FIX]
    # 复核结果必须保留，便于后续人工判断。
    checks = reviewer.review([], [OLD], [dict(FILE, patch=patch)])["checks"]
    assert checks[0]["verdict"] == "unknown"


def test_empty_delta_does_not_rescan_or_close(model):
    # 空数组与未取得增量不同，再次推送同一内容无需请求模型。
    result = reviewer.review([FILE], [OLD], [])
    assert not model[1] and not result["checks"] and not result["issues"]


def test_incomplete_or_sensitive_files_never_sent(model):
    # 包括改名绕过、二进制及 GitHub 只返回部分文本的情形。
    files = [dict(FILE, filename="api/.env.development"), dict(FILE, previous_filename="key.pem"),
             dict(FILE, patch=None), dict(FILE, additions=10), dict(FILE, patch="@@ -1 +1,2 @@\n-a\n+b")]
    # 文件统计不符和块内截断属于两种独立的覆盖缺口。
    assert reviewer.review(files, [], None)["partial"]
    assert not model[1]


def test_batches_count_tokens_and_limit_work(model):
    # 使用不同文件名模拟一次批量提交，确保按实际文件分组。
    # 让每份补丁都能单独审查，但所有文件合并后会超出单次预算。
    files = [dict(FILE, filename=f"{i}.py", patch="@@ -1 +1 @@\n-a\n+" + "x" * 9000)
             for i in range(100)]
    result = reviewer.review(files, [], None)
    assert 1 < len(model[1]) < 100 and result["partial"]
    # 被跳过的变更不能产生额外的用量。
    assert result["tokens"] == 42 * len(model[1])


def test_malformed_result_cannot_be_a_clean_review(model):
    # 跨批 ID 必须丢弃，不能关闭另一个批次的问题。
    model[0]["checks"] = [FIX]
    result = reviewer.review([FILE], [], None)
    assert result["partial"] and not result["checks"]
    # 空对象是合法 JSON，但不满足审查输出的约定。
    model[0].clear()
    with pytest.raises(RuntimeError):
        reviewer.review([FILE], [], None)


def test_guard_added_in_renamed_file(model):
    # 代码行没删，但同一变更块增加了保护条件，保留旧路径关联。
    delta = dict(FILE, filename="b.py", previous_filename="a.py", status="renamed",
                 patch="@@ -8 +8,2 @@\n+if not x: return\n risky(x)")
    model[0]["checks"] = [dict(FIX, evidence="if not x: return", reason="新增参数检查")]
    # 原问题行仍在，检查依据应来自同一块新增的保护语句。
    assert reviewer.review([delta], [OLD], [delta])["checks"][0]["verdict"] == "fixed"


def test_full_review_cannot_infer_fix_from_baseline(model):
    # 完整 PR 的旧侧是合并基线，不能代替上次审查的 HEAD。
    model[0]["checks"] = [FIX]
    patch = "@@ -8 +8 @@\n-risky(x)\n+safe(x)"
    # 模拟完整 PR 也恰好呈现相同的替换，防止误用旧侧版本。
    result = reviewer.review([dict(FILE, patch=patch)], [OLD], None)
    assert result["checks"][0]["verdict"] == "unknown"


def test_moving_same_code_is_not_a_deletion(model):
    # 两个变更块之间的未展示代码保持不变。
    # 原位置删除后在另一块重新插入，相同风险还存在。
    # 即使模型引用了真实的删除行，也不能以此判定修复。
    delta = dict(FILE, patch="@@ -8 +7,0 @@\n-risky(x)\n@@ -12,0 +12 @@\n+risky(x)")
    model[0]["checks"] = [dict(FIX, evidence="risky(x)")]
    assert reviewer.review([delta], [OLD], [delta])["checks"][0]["verdict"] == "unknown"


def test_removing_the_only_risky_line(model):
    # 块头右侧长度为零，右侧起始行指向被删除代码的上一行。
    # 纯删除不存在可引用的新侧行，允许引用原有行。
    # 与整段代码移位的区别是本次变更中没有把它加回去。
    delta = dict(FILE, status="removed", patch="@@ -8 +7,0 @@\n-risky(x)")
    model[0]["checks"] = [dict(FIX, evidence="risky(x)", reason="已删除风险调用")]
    assert reviewer.review([], [OLD], [delta])["checks"][0]["verdict"] == "fixed"


def test_response_truncated_after_valid_json(model, monkeypatch):
    # 即便 JSON 完整，也要尊重模型接口返回的长度上限标记。
    # 复用正常的响应体，隔离 finish_reason 的影响。
    normal = httpx.post

    def truncated(*args, **kwargs):
        response = normal(*args, **kwargs)
        body = response.json()
        body["choices"][0]["finish_reason"] = "length"
        return httpx.Response(200, json=body, request=response.request)

    monkeypatch.setattr(httpx, "post", truncated)
    with pytest.raises(RuntimeError):
        reviewer.review([FILE], [], None)


def test_omitted_check_remains_unknown(model):
    # 模型可能只返回新问题列表，漏掉历史问题。
    # 保留原 ID，让工作流可以记录本次未能复核。
    result = reviewer.review([FILE], [OLD], [FILE])
    checks = result["checks"]
    assert len(checks) == 1
    assert checks[0]["id"] == 3 and checks[0]["verdict"] == "unknown"
    assert result["partial"]


def test_no_implicit_provider(model, monkeypatch):
    # 缺少地址时，不能把仓库内容发往隐式指定的公网服务。
    monkeypatch.delenv("AI_BASE_URL")
    with pytest.raises(RuntimeError):
        reviewer.review([FILE], [], None)
    assert not model[1]


@pytest.mark.parametrize("patch,expected", [
    # 纯插入时块头从前一行开始。插在旧第 8 行后不应影响它自身。
    ("@@ -7,0 +8,2 @@\n+a\n+b", 10),
    ("@@ -8,0 +9 @@\n+a", 8),
    # 跨块累加位移，同时核对块内上下文的精确映射。
    ("@@ -1,2 +0,0 @@\n-a\n-b\n@@ -8 +6,2 @@\n+guard\n risky(x)", 7),
    ("@@ -3,2 +2,0 @@\n-a\n-b", 6),
    # 锚点本身被替换或补丁被截断时，不能猜测新的行号。
    ("@@ -8 +8,2 @@\n-risky(x)\n+a\n+b", 8),
    ("@@ -3,2 +2,0 @@\n-a", 8),
])
def test_relocate_renamed_issue(patch, expected):
    renamed = dict(FILE, previous_filename="a.py", filename="b.py", patch=patch)
    assert reviewer.relocate([renamed], OLD) == ("b.py", expected)
    # 字典在下一轮可能继续使用，原地修改会让连续测试互相干扰。
    # 旧值用于审查和持久化对比，此函数自身不修改调用方的数据。
    assert OLD["path"] == "a.py" and OLD["line"] == 8


def test_relocate_rename_without_text_change():
    # 单纯改名时 GitHub 可能不提供 patch，路径信息依然可靠。
    renamed = {"previous_filename": "a.py", "filename": "b.py", "status": "renamed"}
    assert reviewer.relocate([renamed], OLD) == ("b.py", 8)
    # 未改动路径的位置必须保持原样。
    assert reviewer.relocate([], OLD) == ("a.py", 8)


def test_renamed_file_does_not_attach_issue_to_recreated_path(model):
    # 移走原文件后又在原路径新建文件。历史问题只属于改名后的文件。
    # 若两个文件都收到同一 ID，另一个文件可能错误地覆盖复核证据。
    renamed = dict(FILE, previous_filename="a.py", filename="b.py", status="renamed",
                   patch="@@ -8 +8 @@\n-risky(x)\n+safe(x)")
    recreated = dict(FILE, status="added", patch="@@ -0,0 +1 @@\n+other()")
    model[0]["checks"] = [FIX]
    result = reviewer.review([renamed, recreated], [OLD], [renamed, recreated])
    assert result["checks"][0]["verdict"] == "fixed"
    # 除了结果正确，还需确保发送给模型的历史归属唯一。
    assert [len(f["previous"]) for f in json.loads(model[1][0])] == [1, 0]


def test_validation_warnings_do_not_echo_model_data():
    # 无效复核不消耗 ID；后续有效复核仍可用，重复项不能覆盖它。
    reply = dict(issues=[None, dict(ISSUE, snippet="untrusted"), ISSUE],
                 checks=[dict(FIX, reason=""), FIX, FIX, None, dict(FIX, id=5, evidence=[])],
                 summary="完成")
    issues, checks, _, warnings = reviewer._validate(
        reply, {"a.py": {8: "risky(x)"}}, {3: {"safe(x)"}, 5: set(), 6: set()})
    assert issues == [ISSUE]
    assert [(c["id"], c["verdict"]) for c in checks] == [(3, "fixed"), (5, "unknown"), (6, "unknown")]
    assert any("2" in w and "snippet" in w for w in warnings)
    assert any("1" in w and "reason" in w for w in warnings)
    assert not any("untrusted" in w for w in warnings)


@pytest.mark.parametrize("body, reason", [
    ({"choices":[]}, "choices"),
    ({"choices":[{"finish_reason":"length"}]}, "截断"),
    ({"choices":[{"message":{"content":"untrusted"}}]}, "JSON"),
    ({"choices":[{"message":{"content":None}}]}, "content"),
])
def test_reply_errors_preserve_usage_without_leaking_response(monkeypatch, body, reason):
    monkeypatch.setattr(reviewer, "_completion", lambda *a: dict(body, usage={"total_tokens": 17}))
    counts = []
    with pytest.raises(reviewer.ReplyError, match=reason) as error:
        reviewer._ask("[]", [], usage=counts.append)
    assert counts == [17] and "untrusted" not in str(error.value)


@pytest.mark.parametrize("content", ['```json\n{"ok": true}\n```', ' ```\n{"ok":true}\n``` '])
def test_only_unwrap_a_single_fenced_reply(content):
    def parse(raw):
        return reviewer.parse_response({"choices": [{"message": {"content": raw}}]}, None)[0]
    assert parse(content) == {"ok": True}
    for invalid in ("text " + content, content + " text", content + content, content.replace("true", "tru")):
        with pytest.raises(reviewer.ReplyError):
            parse(invalid)


def test_invalid_storage_text_is_not_checkpointed():
    # JSON 能表示 NUL 和孤立代理码，PostgreSQL 文本字段不能保存它们。
    reply = dict(issues=[dict(ISSUE, title="x\0"), ISSUE], checks=[dict(FIX, reason="\ud800")], summary="ok")
    issues, checks, _, warnings = reviewer._validate(reply, {"a.py": {8: "risky(x)"}}, {3: {"safe(x)"}})
    assert issues == [ISSUE] and checks[0]["verdict"] == "unknown" and len(warnings) == 2
    with pytest.raises(reviewer.ReplyError, match="summary"):
        reviewer._validate(dict(reply, summary="x\0"), {}, {})


def test_logic_review_precedes_team_rules_on_retry(monkeypatch):
    # 以最终发送的消息为准，防止重试提示或团队规范覆盖核心审查要求。
    messages = []
    def capture(sent, *args):
        messages.extend(sent)
        return {"choices": [{"message": {"content": "{}"}}]}
    monkeypatch.setattr(reviewer, "_completion", capture)
    rules = [{"id": 7, "title": "示例规范", "content": "检查团队约定"}]
    reviewer._ask("代码数据", rules, retry_reason=reviewer.TRUNCATED)
    system, user = messages
    prompt = system["content"]
    assert user == {"role": "user", "content": "代码数据"} and "代码数据" not in prompt
    assert prompt.index("业务逻辑") < prompt.index("P3 低危") < prompt.index("示例规范")
    assert all(word in prompt for word in ("P0", "P1", "P2", "并发", "幂等", "异常", "边界", "测试",
                                           "注释率", "合并", "reportable", "previous", "team-", reviewer.TRUNCATED))
