"""新看板返回聚合数据与当前页，完整审查记录只在单个 PR 详情读取。"""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import dashboard
from app.db import CHINA, Comment, Event, Issue, Pull, ReviewCoverage, Run, connect
from app.main import create_app

URL = "/api/dashboard/view"
AUTH = ("admin", "test-view")


@pytest.fixture
def portal(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIC_DASHBOARD", "true")
    monkeypatch.setenv("ADMIN_PASSWORD", AUTH[1])
    db = connect(f"sqlite:///{tmp_path}/portal.db")
    clock = datetime(2026, 1, 2, 0, 15, tzinfo=CHINA)
    monkeypatch.setattr(dashboard, "now", clock.isoformat)
    with db.begin() as s:
        for ident in range(1, 15):
            time = (clock - timedelta(days=14-ident)).isoformat()
            s.add(Pull(id=ident, repo="team/api" if ident > 1 else "team/mobile", installation=8,
                       number=ident, title=f"修复 {ident}", state="open", author="tester",
                       updated_at=time, head="b", url=""))
            s.add(Run(id=ident, pr_id=ident, head="b", status="completed", created_at=time,
                      summary="private-result", files=["private-file"]))
            s.add(Issue(id=ident, pr_id=ident, title=f"问题 {ident}", type="security", severity="high",
                        path=f"private_{ident}.py", line=1, description="private-body",
                        status="fixed" if ident == 1 else "pending", created_at=time))
        # 最新入库的轮次指向旧提交，不能掩盖实际完成的当前版本。
        s.add(Run(id=15, pr_id=14, head="a", status="stale", created_at=clock.isoformat()))
        s.add(Comment(id=32, issue_id=14, body="private-comment"))
        s.add(Event(id="private-delivery", event="pull_request", repo="logs/only", status="queued",
                    created_at=clock.isoformat()))
    client = TestClient(create_app(db))
    client.db = db
    return client


def test_overview_aggregates_and_selects_current_run(portal):
    response = portal.get(URL)
    assert response.status_code == 200
    assert "private" not in response.text
    data = response.json()
    assert data["readonly"] and data["repos"] == ["logs/only", "team/api", "team/mobile"]
    assert len(data["prs"]) == 6 and not data.get("issues") and not data.get("runs")
    assert data["prs"][0]["stage"] == "completed"
    assert data["prs"][0]["counts"] == {"total": 1, "open": 1, "fixed": 0}
    assert data["active"] == 13
    stats = data["overview"]
    assert stats["daily"] == {"prs": 1, "runs": 2, "added": 1, "risks": 13}
    assert stats["levels"]["high"] == 13 and stats["fixed"] == 1
    assert len(stats["days"]) == 30
    assert stats["days"][-1] == {"date": data["today"], "runs": 2, "issues": 1}
    assert stats["days"][-3] == {"date": "2025-12-31", "runs": 1, "issues": 1}
    assert stats["days"][0]["runs"] == 0
    mobile = portal.get(URL, params={"repo": "TEAM/mobile"}).json()
    assert mobile["active"] == 0 and mobile["overview"]["fixed"] == 1
    assert mobile["overview"]["daily"]["prs"] == 0


@pytest.mark.parametrize("tab", ["prs", "issues"])
def test_page_is_bounded_and_scoped_before_pagination(portal, tab):
    params = {"tab": tab, "repo": "TEAM/API", "q": " TESTER "}
    page = portal.get(URL, params=params, auth=AUTH)
    assert page.status_code == 200
    assert "private-body" not in page.text and "private-result" not in page.text
    assert len(page.json()[tab]) == 12 and page.json()["total"] == 13
    last = portal.get(URL, params={**params, "page": 2}, auth=AUTH).json()
    assert [row["id"] for row in last[tab]] == [2]
    assert portal.get(URL, params={**params, "page": 0}).status_code == 422


def test_filters_match_current_pr_and_issue_drilldown(portal):
    prs = portal.get(URL, params={"tab": "prs", "q": "#14", "stage": "completed", "status": "open"})
    assert prs.status_code == 200
    assert [p["id"] for p in prs.json()["prs"]] == [14]
    filtered = {"tab": "issues", "today": True, "type": "security", "severity": "high", "status": "active"}
    issues = portal.get(URL, params=filtered).json()
    assert [i["id"] for i in issues["issues"]] == [14]
    filtered["status"] = "open"
    assert portal.get(URL, params=filtered).json()["total"] == 0
    assert portal.get(URL, params={"tab": "issues", "q": "%"}).json()["total"] == 0
    assert portal.get(URL, params={"tab": "issues", "q": "PRIVATE_14"}, auth=AUTH).json()["total"] == 1


def test_guest_search_and_detail_do_not_disclose_hidden_fields(portal):
    with portal.db.begin() as s:
        s.get(Run, 14).status = "partial"
        s.add(ReviewCoverage(run_id=14, incomplete_files=["private-gap.py"]))
    for params in ({"tab": "issues"}, {"tab": "events"}):
        page = portal.get(URL, params=params)
        assert page.status_code == 200 and "private" not in page.text
        assert portal.get(URL, params={**params, "q": "private"}).json()["total"] == 0
    private = {"tab": "issues", "q": "private", "repo": "team/api"}
    assert portal.get(URL, params=private).json()["total"] == 0
    guest = portal.get("/api/pulls/14")
    assert guest.status_code == 200 and "private" not in guest.text
    assert all("incomplete_files" not in run for run in guest.json()["runs"])
    assert guest.json()["pr"]["current_run_id"] == 14
    detail = portal.get("/api/pulls/14", auth=AUTH).json()
    assert [r["id"] for r in detail["runs"]] == [15, 14]
    assert detail["runs"][1]["summary"] == "private-result"
    assert detail["runs"][1]["incomplete_files"] == ["private-gap.py"]
    assert detail["issues"][0]["comment_count"] == 1
    assert "private-body" not in str(detail)
    assert portal.get("/api/pulls/99").status_code == 404


def test_guest_file_search_only_with_confirmed_repo_and_installation(portal, monkeypatch):
    # 仅替代外部仓库可见性检查，实际查询仍须排除旧安装下的同名仓库。
    with portal.db.begin() as s:
        s.get(Pull, 13).installation = 7

    def verified(db, ident):
        with db() as s:
            return s.get(Pull, ident), None

    monkeypatch.setattr(dashboard, "require_public", verified)
    search = {"tab": "issues", "q": "private_"}
    assert portal.get(URL, params=search).json()["total"] == 0
    page = portal.get(URL, params={**search, "repo": "TEAM/api"}).json()
    assert page["total"] == 12
    assert 13 not in [row["id"] for row in page["issues"]]


def test_logs_only_filter_recent_events_and_clamp_last_page(portal):
    with portal.db.begin() as s:
        s.add_all(Event(id=f"test-{i:03}", event="push", repo="team/api", created_at="2030-01-01")
                  for i in range(300))
    recent = portal.get(URL, params={"tab": "events", "page": 26}, auth=AUTH).json()
    assert recent["total"] == 300 and recent["page"] == 25
    assert recent["events"][-1]["id"] == "test-000"
    old = portal.get(URL, params={"tab": "events", "q": "private-delivery"}, auth=AUTH).json()
    assert old["total"] == 0


def test_pr_page_limits_history_before_aggregation(portal):
    from sqlalchemy import event
    queries = []

    def capture(conn, cursor, statement, params, context, many):
        if 'review_runs' in statement:
            queries.append(statement)

    event.listen(portal.db.kw["bind"], "before_cursor_execute", capture)
    last = portal.get(URL, params={"tab": "prs", "page": 2}).json()
    assert last["total"] == 14 and [p["stage"] for p in last["prs"]] == ["completed"] * 2
    assert len(queries) == 1 and "review_runs.pr_id IN" in queries[0]
    queries.clear()
    assert not portal.get(URL, params={"tab": "prs", "q": "no-match"}).json()["prs"]
    assert not queries


def test_stage_filter_before_page_including_pr_without_current_run(portal):
    with portal.db.begin() as s:
        s.get(Run, 1).status = "failed"
        s.get(Pull, 14).head = "unreviewed"
    first = portal.get(URL, params={"tab": "prs"}).json()
    assert first["prs"][0]["stage"] is None
    failed = portal.get(URL, params={"tab": "prs", "stage": "failed"}).json()
    assert failed["total"] == 1 and failed["prs"][0]["id"] == 1
    params = dict(tab="prs", stage="failed", repo="team/mobile", status="open", q="#1")
    assert portal.get(URL, params=params).json()["prs"] == failed["prs"]
    assert portal.get(URL, params={**params, "repo": "team/api"}).json()["total"] == 0


def test_index_upgrade_on_existing_data(tmp_path):
    from sqlalchemy import inspect, text
    url = "sqlite:///" + str(tmp_path/"old.db")
    db = connect(url)
    with db.begin() as s:
        s.add(Pull(id=1, repo="team/demo", number=1))
        s.add(Run(id=1, pr_id=1, finished_at="2026-01-01"))
        s.add(Issue(id=1, pr_id=1, line=16))
        s.flush()
        s.execute(text("ALTER TABLE issues DROP COLUMN side"))
        s.execute(text("DROP INDEX IF EXISTS ix_review_runs_latest"))
    db.kw["bind"].dispose()
    for _ in range(2):
        db = connect(url)
        indexes = inspect(db.kw["bind"]).get_indexes("review_runs")
        assert any(i["column_names"] == ["finished_at", "id"] for i in indexes)
        with db() as s:
            assert s.get(Run, 1).finished_at == "2026-01-01"
            issue = s.get(Issue, 1)
            assert (issue.side, issue.line) == ("RIGHT", 16)
