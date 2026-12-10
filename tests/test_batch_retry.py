"""只替换模型传输，覆盖批次重试、脱敏与累计计费。"""
import json

import httpx
import pytest

from app import reviewer

FILES = [dict(filename="a.py", patch="@@ -0,0 +1 @@\n+pass")]


def test_invalid_json_retry(monkeypatch):
    replies = iter(["not-json", json.dumps(dict(summary="ok", issues=[], checks=[]))])
    def answer(*args):
        return dict(usage={"total_tokens":7}, choices=[dict(message={"content":next(replies)})])
    monkeypatch.setattr(reviewer, "_completion", answer)
    usage = []
    result = reviewer.review(FILES, [], None, usage=usage.append)
    assert result["tokens"] == 14 and usage == [7, 7]
    assert "重试" in result["summary"] and not result["partial"]


def test_auth_failure_not_retried(monkeypatch):
    calls = []
    def reject(*args):
        calls.append(1)
        raise httpx.HTTPStatusError("private-details", request=httpx.Request("POST", "https://test.invalid"),
                                    response=httpx.Response(401))
    monkeypatch.setattr(reviewer, "_completion", reject)
    with pytest.raises(RuntimeError, match="1/1.*401") as error:
        reviewer.review(FILES, [], None)
    assert len(calls) == 1 and "private-details" not in str(error.value)
