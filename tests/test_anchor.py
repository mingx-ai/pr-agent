"""行评必须绑定到本批同一路径的可评论原文。"""
import pytest

from app import reviewer


def check(line, snippet, path="a.py"):
    issue = dict(path=path, line=line, snippet=snippet, title="计算异常", description="缺少判断",
                 suggestion="检查分母", rule="division", type="bug", severity="high")
    lines = {"a.py": {12: "return a / b", 15: "pass", 16: "pass", 20: "+total", 21: "total"},
             "b.py": {12: "other()"}}
    issues, _, _, warnings = reviewer._validate(dict(issues=[issue], checks=[], summary=""), lines, {})
    return issues, warnings


@pytest.mark.parametrize("line,snippet", [
    (15, "  return a / b  "), (11, "return a / b"), (12, "+[12] return a / b"),
    (13, "+    return a / b"),
])
def test_unique_exact_line_is_recovered(line, snippet):
    issues, warnings = check(line, snippet)
    assert not warnings
    assert (issues[0]["line"], issues[0]["snippet"]) == (12, "return a / b")


@pytest.mark.parametrize("line,snippet", [
    (12, "pass"), (12, "a / b"), (12, "return a/b"), (12, "other()"),
    (0, "return a / b"), (-1, "return a / b"), (True, "return a / b"), ("12", "return a / b"),
    (12, "return a / b\npass"), (12, "+[15] return a / b"), (12, "+other()"),
])
def test_ambiguous_or_unverified_anchor_is_filtered(line, snippet):
    issues, warnings = check(line, snippet)
    assert not issues and len(warnings) == 1


def test_exact_match_preserves_duplicate_position_and_unary_plus():
    # 多处相同的代码以正确行号为准；原文中的一元加号不是 diff 记号。
    assert check(16, "pass")[0][0]["line"] == 16
    assert check(20, "+total")[0][0]["snippet"] == "+total"
    assert check(21, "+total")[0][0]["line"] == 20
    assert not check(12, "return a / b", "missing.py")[0]
