"""从管理接口写入，跨会话确认审查器能看到的规则。"""
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.main import create_app
from app.rules import active_rules

RULE = dict(title="检查除零", content="分母可能为零时应有保护。", enabled=True)


@pytest.fixture
def api(tmp_path, monkeypatch):
    # 使用真实管理路由，避免测试绕过登录和跨站请求检查。
    monkeypatch.setenv("ADMIN_PASSWORD", "test-only")
    # 文件库允许请求线程和审查任务通过各自连接读取同一份数据。
    db = connect("sqlite:///" + str(tmp_path / "rules.db"))
    with TestClient(create_app(db)) as client:
        client.auth = ("admin", "test-only")
        yield client, db


def test_rule_changes_require_current_version(api):
    client, db = api
    # 匿名请求即使只读，也不能取得内部审查规范。
    assert client.get("/api/rules", auth=None).status_code == 401
    # 浏览器可能自动携带 Basic 凭据，跨站写请求仍应被拦截。
    assert client.post("/api/rules", json=RULE, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    # 响应必须返回规范化后的文本，避免客户端展示与模型实际输入不一致。
    result = client.post("/api/rules", json=dict(RULE, title=" 检查除零 ", content="  " + RULE["content"]))
    assert result.status_code == 201
    row = result.json()
    assert row == dict(RULE, id=1, version=1, updated_at=row["updated_at"])
    # 在另一会话中读取独立快照，后续停用不能改变已取出的内容。
    with db() as s:
        snapshot = active_rules(s)
    edit = dict(RULE, enabled=False, version=1)
    updated = client.put("/api/rules/1", json=edit).json()
    assert updated["version"] == 2 and not updated["enabled"]
    # 启停也属于修改，管理列表的时间应随版本前进。
    assert updated["updated_at"] > row["updated_at"]
    # 旧页面既不能覆盖新内容，也不能删除别人刚刚改过的规则。
    assert client.put("/api/rules/1", json=dict(RULE, version=1)).status_code == 409
    assert client.delete("/api/rules/1?version=1").status_code == 409
    # 两次冲突均不能改变已提交的状态或再推进版本。
    assert client.get("/api/rules").json() == [updated]
    # 停用的定义继续在管理界面可见，但新审查应读到空规则集。
    with db() as s:
        assert active_rules(s) == []
    assert snapshot == [dict(id=1, title="检查除零", content="分母可能为零时应有保护。", version=1)]
    # 删除既不能省略版本，也不能依赖上一个写请求的隐式状态。
    assert client.delete("/api/rules/1").status_code == 422
    assert client.delete("/api/rules/1?version=2").json() == {"ok": True}
    assert client.get("/api/rules").json() == []
    # 删除后重建的规则不能复用旧编号，否则旧页面可误删版本同为 1 的新规则。
    assert client.post("/api/rules", json=RULE).json()["id"] != 1
    assert client.delete("/api/rules/1?version=1").status_code == 404


def test_rule_validation_and_duplicate_titles(api):
    client, _ = api
    # 纯空白标题和正文在去除首尾空白后同样无效。
    for patch in [dict(title=" "), dict(title="字" * 81), dict(content="\n"), dict(content="字" * 2001)]:
        assert client.post("/api/rules", json=dict(RULE, **patch)).status_code == 422
    assert client.post("/api/rules", json=RULE).status_code == 201
    # 统一标题后判重，停用规则的标题也需保留。
    other = dict(RULE, title="其他", enabled=False)
    assert client.post("/api/rules", json=other).status_code == 201
    assert client.post("/api/rules", json=dict(RULE, title=" 其他 ")).status_code == 409
    # 修改标题时也必须检查现存规则，不能只在创建入口判重。
    assert client.put("/api/rules/1", json=dict(other, version=1)).status_code == 409
    # 保存失败不能留下重名记录，也不能破坏创建顺序。
    assert [r["title"] for r in client.get("/api/rules").json()] == ["检查除零", "其他"]


def test_enabled_budget_includes_titles_and_excludes_replaced_version(api):
    client, _ = api
    # 六条各占两千字符，标题和正文都将进入模型上下文。
    for i in range(6):
        data = dict(RULE, title=str(i), content="字" * 1999)
        assert client.post("/api/rules", json=data).status_code == 201
    # 替换等长正文仍然恰好达标，新增或扩充一字都会超限。
    assert client.put("/api/rules/6", json=dict(data, version=1, content="文" * 1999)).status_code == 200
    assert client.put("/api/rules/6", json=dict(data, version=2, content="文" * 2000)).status_code == 422
    assert client.post("/api/rules", json=RULE).status_code == 422
    # 可先保存为停用，启用失败时内容、状态和版本均应保留。
    saved = client.post("/api/rules", json=dict(RULE, enabled=False)).json()
    assert client.put(f"/api/rules/{saved['id']}", json=dict(RULE, version=1)).status_code == 422
    assert client.get("/api/rules").json()[-1] == saved


def test_concurrent_edit_only_accepts_one_writer(api):
    client, _ = api
    row = client.post("/api/rules", json=RULE).json()

    def edit(content):
        # 两个管理页面拿到相同版本，各自保存不同正文。
        data = dict(RULE, version=row["version"], content=content)
        return client.put(f"/api/rules/{row['id']}", json=data)

    # 调度顺序不确定，只要求有且仅有一次写入成功。
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(edit, ["修改一", "修改二"]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    # 读取持久化结果，防止被拒绝的写入仍然覆盖成功的一方。
    assert client.get("/api/rules").json() == [r.json() for r in responses if r.status_code == 200]
