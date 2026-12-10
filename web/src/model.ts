// 字典同时约束接口值与筛选项，避免把 GitHub 的 open 和问题的 open 混用。
export const states = { open:'开放', draft:'草稿', merged:'已合并', closed:'已关闭' }
// open 表示仍需处理，pending 表示复核证据不足，二者都进入待办。
// fixed 只表示已修复，不从 GitHub 线程的 resolved 标志自动推导。
// dismissed 表示人工判定误报，accepted 表示确认问题后接受风险。
// 这些枚举也用于历史记录，旧决定不会因新一轮审查而丢失。
export const statuses = { open:'待处理', pending:'待复核', fixed:'已修复', dismissed:'误报', accepted:'接受风险' }
// partial 表示存在未覆盖的变更，不能展示为完整成功。
// stale 表示发生后续推送，针对旧提交的结果只可追溯，不应重试。
export const stages = { queued:'排队中', running:'审查中', completed:'已完成', partial:'部分完成', failed:'失败', stale:'已过期' }
// 类型和严重程度是独立维度，安全类问题也可能仅有低危影响。
export const types = { security:'安全', bug:'缺陷', performance:'性能', quality:'代码质量' }
// 枚举顺序决定风险图例和筛选项的顺序。
export const levels = { critical:'严重', high:'高危', medium:'中危', low:'低危' }
export type Severity = keyof typeof levels
export type Status = keyof typeof statuses
// id 是平台主键，number 只在单个 GitHub 仓库中唯一。
// head 用于校验失败轮次是否仍对应最新提交。
export type PR = {
  id:number; repo:string; number:number; title:string; author:string
  state:keyof typeof states; url:string; updated_at:string; head:string
}
// 进行中的任务尚无耗时，不能把缺失时间显示为零秒。
export type Run = {
  id:number; pr_id:number; head:string; status:keyof typeof stages; created_at:string
  finished_at:string|null; summary:string; error:string; duration:number|null
  mode:'full'|'incremental'; tokens:number; files:string[]
}
// 问题跨审查轮次保留，定位信息可能因新提交而变化。
// thread_resolved 是 GitHub 对话标志，status 是独立的处理决定。
// verification 保留最近一次复核依据，不能从对话是否关闭推导。
export type Issue = {
  id:number; pr_id:number; path:string; line:number; title:string; description:string
  suggestion:string; severity:Severity; type:keyof typeof types; status:Status
  verification:string; thread_resolved:boolean; comment_count?:number; comment_id?:number|null; comment_url:string; created_at:string; updated_at:string
}
// 以同一个快照渲染列表、图表和详情，避免局部刷新后数据不一致。
export type Dashboard = {
  demo:boolean; readonly:boolean; authenticated:boolean; today:string; prs:PR[]; runs:Run[]; issues:Issue[]
  comments:{id:number; issue_id:number; author:string; body:string; url:string; created_at:string}[]
  history:{id:number; issue_id:number; status:Status; reason:string; created_at:string}[]
  // webhook 投递编号为字符串，与内部自增主键不同。
  events:{id:string; event:string; action:string; repo:string; status:string; created_at:string}[]
}

// 全文匹配按字段独立进行，不允许跨字段边界意外命中。
export const matches = (q:string, ...fields:string[]) =>
  fields.some(value => value.toLowerCase().includes(q.trim().toLowerCase()))

// 已接受风险、误报和修复均不进入当前风险统计。
export const unresolved = (status:string) => status === 'open' || status === 'pending'

// 同一 PR 的历史任务不会因后续推送消失，列表只展示最新创建的任务。
// 时间戳相同时按任务编号打破平局，避免重载后状态跳动。
export function latestRuns<T extends {pr_id:number; created_at:string; id?:number}>(runs:T[]) {
  // 每个 PR 仅保存一个索引项，保留原任务对象供详情和状态筛选复用。
  const latest = new Map<number,T>()
  for (const run of runs) {
    const old = latest.get(run.pr_id)
    if (!old || run.created_at > old.created_at ||
      (run.created_at === old.created_at && Number(run.id) > Number(old.id))) latest.set(run.pr_id, run)
  }
  return latest
}

// 接口统一使用北京时间。UTC 只用于日期加减，浏览器所在时区不会影响统计窗口。
// 每个任务计一次，历史问题的复核和状态变更不重复计入新增问题。
type Dated = { created_at:string }
export function activity(today:string, count:number, runs:Dated[], issues:Dated[]) {
  // 先按日期聚合两个序列，避免为每个刻度重复扫描全部历史。
  const total = (rows:Dated[]) => {
    const buckets = new Map<string,number>()
    for (const row of rows) {
      // 时间戳已经带有 +08:00，直接取日期以保留跨午夜的归属。
      const date = row.created_at.slice(0,10)
      buckets.set(date, (buckets.get(date) ?? 0) + 1)
    }
    return buckets
  }
  const reviews = total(runs), findings = total(issues)
  // 先生成日期网格，使没有任务的日期也保留刻度。
  return Array.from({length:count}, (_,i) => {
    const date = new Date(Date.parse(today) - (count - i - 1) * 86400000).toISOString().slice(0,10)
    return {date, runs:reviews.get(date) ?? 0, issues:findings.get(date) ?? 0}
  })
}

// 今日按创建时间统计，安全风险则涵盖所有日期未解决的安全问题。
export function daily(today:string, runs:Pick<Run,'pr_id'|'created_at'>[], issues:Pick<Issue,'type'|'status'|'created_at'>[]) {
  // 以创建时间归属轮次，跨日完成的任务不会从前一天的趋势中消失。
  const current=runs.filter(r=>r.created_at.startsWith(today))
  return {
    // 去重键使用内部主键，不同仓库的相同 PR 编号各计一次。
    prs:new Set(current.map(r=>r.pr_id)).size,
    runs:current.length,
    added:issues.filter(i=>i.created_at.startsWith(today)).length,
    risks:issues.filter(i=>i.type==='security'&&unresolved(i.status)).length
  }
}

// 以问题而不是评论为单位汇总，避免多条回复让数字膨胀。
// 按内部 PR 主键分组，跨仓库的同号 PR 不会合并。
// 同一个问题只看最新处理状态，历史状态不再参与计数。
// 总数包括误报和接受风险，因此未解决和已修复相加可能小于总数。
export function issueCounts(issues:Pick<Issue,'pr_id'|'status'>[]) {
  const counts=new Map<number,{total:number;open:number;fixed:number}>()
  for (const issue of issues) {
    // 无问题的 PR 不创建条目，显示端统一回退到三个零值。
    const row=counts.get(issue.pr_id)??{total:0,open:0,fixed:0}
    row.total++
    if(unresolved(issue.status)) row.open++
    if(issue.status==='fixed') row.fixed++
    counts.set(issue.pr_id,row)
  }
  return counts
}

// GitHub 行评首行保存的是发布去重键，由后端在失败重试时使用。
// 仅展示时剥离完整标记，数据库保留原始文本以便追溯。
// 普通回复和引用中的标记原样保留，不执行宽泛的 HTML 清洗。
export function commentText(body:string) {
  const marker=/^<!-- mr-agent:[0-9a-f]{40}:\d+ -->\r?\n\r?\n/i
  // 发布端为安全展示统一增加四个空格；仅撤销这一层缩进，保留代码的相对缩进。
  return marker.test(body)?body.replace(marker,'').replace(/^    /gm,''):body
}

// 根行评已由结构化问题展示。只按 GitHub ID 排除，保留机器人后续回复。
export function issueThread(comments:Dashboard['comments'], issue:Pick<Issue,'id'|'comment_id'>) {
  const thread=comments.filter(c=>c.issue_id===issue.id)
  return {
    root:thread.find(c=>c.id===issue.comment_id),
    replies:thread.filter(c=>c.id!==issue.comment_id).sort((a,b)=>a.created_at.localeCompare(b.created_at))
  }
}
