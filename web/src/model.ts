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
export type PR = {
  id:number; repo:string; number:number; title:string; author:string
  state:keyof typeof states; url:string; updated_at:string; head:string
}
export type PullRow = PR & {
  stage:keyof typeof stages|null; counts:{total:number;open:number;fixed:number}
}
// 进行中的任务尚无耗时，不能把缺失时间显示为零秒。
export type Run = {
  id:number; pr_id:number; head:string; status:keyof typeof stages; created_at:string
  finished_at:string|null; summary?:string; error?:string; duration:number|null
  mode:'full'|'incremental'; tokens:number; files?:string[]; incomplete_files?:string[]|null
}
// 问题跨审查轮次保留，定位信息可能因新提交而变化。
// thread_resolved 是 GitHub 对话标志，status 是独立的处理决定。
// verification 保留最近一次复核依据，不能从对话是否关闭推导。
export type Issue = {
  id:number; pr_id:number; path:string; line:number; side?:'LEFT'|'RIGHT'; title:string; description:string
  suggestion:string; severity:Severity; type:keyof typeof types; status:Status
  verification:string; thread_resolved:boolean; comment_count?:number; comment_id?:number|null; comment_url:string; created_at:string; updated_at:string
}
export type IssueRow=Pick<Issue,'id'|'pr_id'|'title'|'type'|'status'|'severity'|'thread_resolved'|'comment_count'|'updated_at'>
  & {repo:string;number:number;path?:string;line?:number;side?:Issue['side']}
export function issueLocation(row?:Pick<IssueRow,'path'|'line'|'side'>) {
  return row?.path?row.path+':'+row.line+(row.side==='LEFT'?'（删除行）':''):''
}
export type PullSnapshot={pr:PR & {current_run_id:number|null};runs:Run[];issues:IssueRow[]}
export type Metrics={
  levels:Partial<Record<Severity,number>>;fixed:number
  daily:{prs:number;runs:number;added:number;risks:number}
  days:{date:string;runs:number;issues:number}[]
}
export type Dashboard = {
  demo:boolean; readonly:boolean; authenticated:boolean; today:string; repos:string[];active:number
  overview?:Metrics;prs?:PullRow[]; issues?:IssueRow[];page?:number;total?:number
  // webhook 投递编号为字符串，与内部自增主键不同。
  events?:{id:string; event:string; action:string; repo:string; status:string; created_at:string}[]
}
export type Detail = {
  issue:Issue
  comments:{id:number; issue_id:number; author:string; body:string; url:string; created_at:string}[]
  history:{id:number; issue_id:number; status:Status; reason:string; created_at:string}[]
}

export function canRetry(pr:Pick<PullSnapshot['pr'],'state'|'head'|'current_run_id'>,run:Pick<Run,'id'|'status'|'head'|'incomplete_files'>) {
  const actionable=run.status==='failed'||(run.status==='partial'&&!!run.incomplete_files?.length)
  return pr.state==='open'&&actionable&&run.head===pr.head&&run.id===pr.current_run_id
}

export type Decision=Pick<Issue,'status'|'updated_at'> & {reason:string}
// 初次填写状态或理由时固定详情版本。后续刷新不能把旧草稿伪装成基于新版本的操作。
export function decision(issue:Pick<Issue,'status'|'updated_at'>,draft?:Decision,change?:Partial<Pick<Decision,'status'|'reason'>>):Decision {
  return {...(draft??{status:issue.status,updated_at:issue.updated_at,reason:''}),...change}
}

export function locationPaths(rows:Pick<IssueRow,'repo'|'id'|'pr_id'>[]) {
  const groups=new Map<string,{pr:number;ids:number[]}>()
  for(const row of rows){
    const group=groups.get(row.repo)??{pr:row.pr_id,ids:[]}
    group.ids.push(row.id)
    groups.set(row.repo,group)
  }
  const paths:string[]=[]
  for(const {pr,ids} of groups.values()){
    // 列表最多 12 条，同一 PR 抽屉可能跨越多次审查积累超过 100 个问题。
    for(let i=0;i<ids.length;i+=100) paths.push('/api/pulls/'+pr+'/issue-locations?ids='+ids.slice(i,i+100).join(','))
  }
  return paths
}

// 全文匹配按字段独立进行，不允许跨字段边界意外命中。
export const matches = (q:string, ...fields:string[]) =>
  fields.some(value => value.toLowerCase().includes(q.trim().toLowerCase()))

// 已接受风险、误报和修复均不进入当前风险统计。
export const unresolved = (status:string) => status === 'open' || status === 'pending'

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
export function issueThread(comments:Detail['comments'], issue:Pick<Issue,'id'|'comment_id'>) {
  const thread=comments.filter(c=>c.issue_id===issue.id)
  return {
    root:thread.find(c=>c.id===issue.comment_id),
    replies:thread.filter(c=>c.id!==issue.comment_id).sort((a,b)=>Date.parse(a.created_at)-Date.parse(b.created_at)||a.id-b.id)
  }
}
