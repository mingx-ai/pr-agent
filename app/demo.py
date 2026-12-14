"""本地演示固定使用临时 SQLite，不读取生产数据库，不向 GitHub 或模型发请求。"""
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory

import uvicorn
from sqlalchemy import select

from .activity import Activity
from .rules import Rule, active_rules

from .db import CHINA, now, Comment, Event, History, Issue, Pull, Run, connect
from .main import create_app
from .repositories import Repository, SyncState

# 使用不同仓库与状态演示筛选。所有数据均为虚构。
# 每行依次给出仓库、PR 标题、问题、严重程度、类型及文件名。
# 相同仓库有多条 PR，方便观察仓库过滤与跨 PR 汇总的区别。
examples = [
    ("checkout", "优化订单支付回调的幂等处理", "重试时可能重复扣减库存", "high", "bug", "payment.py"),
    ("gateway", "新增组织成员访问控制", "未校验请求所属的组织", "critical", "security", "access.ts"),
    ("console", "调整项目列表的分页逻辑", "切换筛选条件后页码未重置", "low", "quality", "ProjectList.tsx"),
    ("search", "支持商品组合条件搜索", "用户输入直接参与查询拼接", "high", "security", "search.py"),
    ("checkout", "支持批量查询订单详情", "循环内逐条读取订单", "medium", "performance", "orders.py"),
    ("gateway", "优化登录会话续期", "过期会话仍可刷新", "medium", "security", "session.ts"),
]


# 最后一行是行评原文。演示模式直接使用本地片段，不请求 GitHub。
CODE = {
    "payment.py": ["def on_payment(event):", "    order = orders.get(event.order_id)",
                   "    for item in order.items:", "        stock.deduct(item.sku, item.quantity)"],
    "access.ts": ["export async function getMember(id: string) {", "  const user = await members.find(id)",
                  "  if (!user) throw new Error('Not found')", "  return user.profile"],
    "ProjectList.tsx": ["const [page, setPage] = useState(1)", "const [query, setQuery] = useState('')",
                        "function onFilter(value: string) {", "  setQuery(value)"],
    "search.py": ["def find_products(query):", "    name = query.get('name', '')",
                  "    sql = 'SELECT * FROM products'", """    return db.execute(sql + f" WHERE name = '{name}'")"""],
    "orders.py": ["def find_orders(ids):", "    result = []", "    for order_id in ids:",
                  "        result.append(orders.get(order_id))"],
    "session.ts": ["async function refresh(token: string) {", "  const session = await sessions.find(token)",
                   "  if (!session) return null", "  return issueToken(session.userId)"],
}


def code_rows(path, line):
    lines = CODE.get(path.removeprefix("src/"), [])
    return [dict(old=None, new=n, kind="add", text=text) for n, text in enumerate(lines, line-len(lines)+1)]


def seed(db):
    # 使用和正式看板一致的北京时间，避免跨日后今日指标全部为零。
    today = datetime.now(CHINA)
    with db.begin() as s:
        # 样例只写入本机临时库，新部署的规范列表默认留空。
        s.add_all([
            Rule(title="组织数据隔离", content="读取或修改组织资源前，检查当前用户是否属于该组织。缺少校验时指出调用路径。"),
            Rule(title="支付回调幂等性", content="支付回调可能重复送达。检查订单更新与库存扣减是否能防止重复执行。"),
            Rule(title="数据库查询性能", content="检查循环内逐条查库的代码，说明查询次数如何随输入规模增长。", enabled=False)
        ])
        rules = active_rules(s)
        # 生成按日期变化的审查量，每个 PR 包含一至两轮记录。
        for day in range(29, -1, -1):
            for k in range((6, 3, 5, 2, 4, 3, 2)[day % 7]):
                # 每一天最多六条记录，预留六个编号让评论 ID 在全库唯一。
                n = day * 6 + k
                repo, title, problem, level, kind, path = examples[(k + day) % 6]
                timestamp = (today - timedelta(days=day)).replace(hour=10, minute=50-k*7).isoformat()
                # 当天数据不会被标记成尚未到达的时刻，避免出现未来的 PR。
                if day == 0:
                    timestamp = today.replace(second=max(0, today.second-k)).isoformat()
                pr = Pull(repo="demo/" + repo, number=426-n, author=["lin", "morgan", "chen"][n % 3],
                          state="open" if day < 3 else "merged", title=title, updated_at=timestamp,
                          url="", head=f"{90000000-n:08d}" + "a"*32)
                s.add(pr)
                s.flush()
                # 同一 PR 的多个提交会增加审查次数，但不会增加当天 PR 数。
                for r in range(1 + (n % 2)):
                    # 演示数据不提供外链，避免误跳转到同名真实仓库。
                    sha = pr.head if r == n % 2 else "b"*40
                    run = Run(pr_id=pr.id, head=sha, status="completed", mode="incremental" if r else "full",
                              created_at=timestamp, finished_at=timestamp, duration=14+k, files=[path],
                              summary="已复核上轮问题" if r else "已审查变更，发现需要确认的问题", tokens=1320+n)
                    s.add(run)
                    s.flush()
                    s.add(Activity(id=run.id, stage="publishing", rules=rules))
                    s.add(Event(id=f"demo-{n}-{r}", event="pull_request", action="synchronize" if r else "opened",
                                repo=pr.repo, created_at=timestamp, status="queued"))
                # 保留一个讨论已关闭、代码仍需复核的示例。
                # 较早的记录则演示已处理的历史问题。
                status = "fixed" if day >= 3 or k == 4 else "pending" if k == 2 else "open"
                issue = Issue(pr_id=pr.id, title=problem, path="src/"+path, line=42+n, severity=level, type=kind,
                              snippet=CODE[path][-1].strip(), comment_id=2*n+1,
                              status=status, thread_resolved=status=="fixed" or k == 2, created_at=timestamp,
                              updated_at=timestamp, description=problem+"，需要覆盖异常路径。",
                              suggestion="补充边界检查，并添加相应回归测试。")
                s.add(issue)
                s.flush()
                # 人工处理会追加新记录，重启演示后自动恢复初始数据。
                s.add(History(issue_id=issue.id, status="open", reason="审查发现", created_at=timestamp))
                if status != "open":
                    s.add(History(issue_id=issue.id, status=status, reason="后续提交复查", created_at=timestamp))
                # 同一问题有一条机器人行评和一条开发者回复。
                # 两条评论共用 issue_id，因此不会把问题数量算成两倍。
                s.add(Comment(id=2*n+1, issue_id=issue.id, author="pr-agent[bot]", body=problem, created_at=timestamp))
                s.add(Comment(id=2*n+2, issue_id=issue.id, author=pr.author, body="我会补充回归测试。", created_at=timestamp))

        # 演示清单与样例 PR 一同提交，兼容先启动接口再载入样例的测试。
        s.merge(SyncState(id=1, synced_at=now()))
        s.add_all([
            Repository(name="demo/checkout", enabled=True, rule_ids=[rules[1]["id"]]),
            Repository(name="demo/gateway", enabled=True, rule_ids=[rules[0]["id"]]),
            Repository(name="demo/console", enabled=True),
            Repository(name="demo/search", enabled=True),
            # 尚未产生任何 PR 的新仓库也应出现在列表中。
            Repository(name="demo/docs", enabled=False),
        ])


def replay(s, second=None):
    # 以独立的演示时钟展示五个阶段和空闲，不修改 PR 历史或触发实际任务。
    clock = datetime.now(CHINA)
    t = int(clock.timestamp()) % 48 if second is None else second
    run, pr = s.execute(select(Run, Pull).join(Pull).order_by(Pull.number.desc()).limit(1)).one()
    result = dict(online=True, heartbeat=clock.isoformat(), queued=0, jobs=[], latest_id=run.id, demo=True)
    if t >= 40:
        return result
    stage = ("preparing" if t < 4 else "fetching" if t < 8 else "analyzing" if t < 26 else "deepening" if t < 32
             else "validating" if t < 36 else "publishing")
    # 每个阶段仅呈现当时已知的信息，获取变更之前不显示虚构的完成百分比。
    files = ["payment.py", "orders.py", "inventory.py", "test_payment.py"]
    complete = max(0, min(4, (t-8)//6))
    result["jobs"].append(dict(id=run.id, pr_id=pr.id, repo=pr.repo, number=pr.number, title=pr.title,
                               head=run.head, stage=stage, completed=complete, total=4 if t>=8 else 0,
                               files=files[complete:complete+1] if stage in ("analyzing", "deepening") else [],
                               started_at=(clock-timedelta(seconds=t)).isoformat(), updated_at=clock.isoformat(),
                               rule_count=len(s.get(Activity, run.id).rules)))
    return result


if __name__ == "__main__":
    # 正式部署有自己的鉴权与数据库。演示入口只允许本机访问，
    # 且关闭 Webhook，确保浏览后台时不会意外触发真实审查。
    with TemporaryDirectory() as tmp:
        db = connect(f"sqlite:///{tmp}/demo.db")
        seed(db)
        # 退出进程后临时目录被自动清理，重新启动即可重置演示。
        uvicorn.run(create_app(db, demo=True), host="127.0.0.1", port=18471)
