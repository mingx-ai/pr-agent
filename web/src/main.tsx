import {apiFetch,logout,setAuthenticated,watchSession} from './session.ts'
import {lazy, Suspense, useEffect, useRef, useState} from 'react'
import {createRoot} from 'react-dom/client'
import {Alert, Button, ConfigProvider, Select, Skeleton, Spin} from 'antd'
import zhCN from 'antd/locale/zh_CN'
import {ArrowRight, ArrowsClockwise, ListChecks, BookBookmark, CircleDashed, GearSix, GithubLogo, GitPullRequest, MagnifyingGlass, SquaresFour, WebhooksLogo} from '@phosphor-icons/react'
import {options, stamp} from './format'
import type {RefTable} from 'antd/es/table/interface'
import {Overview, type Filter} from './Overview'
import {issueCounts,latestRuns,levels,matches,stages,states,statuses,types,unresolved,type Dashboard,type PR} from './model'
import './style.css'
import {AgentStatus} from './AgentStatus'

// 首屏只用概览。表格、编辑表单与详情抽屉在首次打开对应页面时再下载。
const Rules=lazy(()=>import('./Rules').then(m=>({default:m.Rules})))
const Settings=lazy(()=>import('./Settings').then(m=>({default:m.Settings})))
const Repositories=lazy(()=>import('./Repositories').then(m=>({default:m.Repositories})))
const IssueDetail=lazy(()=>import('./Details').then(m=>({default:m.IssueDetail})))
const PullDetail=lazy(()=>import('./Details').then(m=>({default:m.PullDetail})))
const Input=lazy(()=>import('antd/es/input'))
// React.lazy 会抹去行类型泛型，保留 antd 的列和数据源类型检查。
const Table=lazy(()=>import('antd/es/table')) as RefTable

// 页面标题与导航来自同一份定义，移动端沿用相同顺序。
const pages = {
  home:['审查概览',SquaresFour], prs:['拉取请求',GitPullRequest],
  issues:['问题管理',CircleDashed], repos:['代码仓库',BookBookmark], rules:['审查规范',ListChecks], events:['Webhook 日志',WebhooksLogo],
  settings:['系统配置',GearSix]
} as const
type Page = keyof typeof pages
// 首屏只展示最近六条，其余列表分页。由表格维护当前页和越界修正。
const pagination={pageSize:12,showSizeChanger:false,hideOnSinglePage:true}

/**
 * 仓库是跨页面的查询条件，文本筛选仅作用于当前表格。
 * 总览、导航徽标和详情都在当前快照上投影，不维护第二份问题状态。
 * 详情使用未筛选的数据，即使修改状态使记录从列表消失，仍能看到处理历史。
 */
function Console({data,reload,busy,signedIn}:{data:Dashboard;reload:(background?:boolean)=>Promise<void>;busy:boolean;signedIn:()=>void}) {
  const [page,setPage]=useState<Page>('home')
  const [leaving,setLeaving]=useState(false)
  const [logoutError,setLogoutError]=useState(false)
  async function signOut() {
    setLeaving(true)
    setLogoutError(false)
    try {await logout()} catch {setLeaving(false);setLogoutError(true)}
  }
  const [q,setQ]=useState('')
  const [repo,setRepo]=useState<string>()
  const [filter,setFilter]=useState<Filter>({})
  const [stage,setStage]=useState<string>()
  // 仅储存选中的主键。刷新后详情必须反映服务端最新值。
  const [prId,setPR]=useState<number>()
  const [issueId,setIssue]=useState<number>()
  const prs=new Map(data.prs.map(p=>[p.id,p]))
  const pr=prs.get(prId!)
  // 访客仅在浏览问题列表和 PR 抽屉时读取位置。首页不等待 GitHub 可见性校验。
  const [locations,setLocations]=useState<Record<number,{path:string;line:number}>>({})
  const listing=page==='issues'
  useEffect(()=>{
    setLocations({})
    if(!data.readonly||(!listing&&!pr)) return
    const controller=new AbortController()
    const sources=new Map<string,number>()
    for(const p of data.prs) {
      if(listing&&(!repo||p.repo===repo)&&!sources.has(p.repo)) sources.set(p.repo,p.id)
    }
    if(pr) sources.set(pr.repo,pr.id)
    for(const id of sources.values()){
      void apiFetch('/api/pulls/'+id+'/issue-locations',{signal:controller.signal}).then(async res=>{
        if(!res.ok) return
        const rows=await res.json()
        if(!controller.signal.aborted) setLocations(prev=>({...prev,...rows}))
      }).catch(()=>{/* 未确认公开时不展示路径，仍可打开详情重试。 */})
    }
    return ()=>controller.abort()
  },[data.prs,data.readonly,listing,repo,pr])
  const indexed=data.readonly?data.issues.map(i=>locations[i.id]?{...i,...locations[i.id]}:i):data.issues
  const issue=indexed.find(i=>i.id===issueId)
  // 所有轮次均保留在详情，表格只取每个 PR 最近创建的一轮。
  const latest=latestRuns(data.runs)
  // 空仓库名来自与仓库无关的投递，保留日志但不加入选择器。
  const repos=Array.from(new Set([...data.prs,...data.events].map(p=>p.repo).filter(Boolean))).sort()
  const active=data.issues.filter(i=>unresolved(i.status))
  // 仓库选择跨页面保留，文本和状态筛选只在本页生效。
  function go(next:Page,f:Filter={}) {
    setPage(next)
    setQ('')
    setFilter(f)
    setStage(undefined)
    window.scrollTo(0,0)
  }
  // 先按仓库收窄 PR 集合，再过滤子表，防止切换仓库时残留其他项目的数据。
  // 与按仓库聚合的口径一致，GitHub 名称大小写变化不会漏掉历史记录。
  const scoped=(p:{repo:string})=>!repo||p.repo.toLowerCase()===repo.toLowerCase()
  const selected=data.prs.filter(scoped).sort((a,b)=>b.updated_at.localeCompare(a.updated_at))
  const ids=new Set(selected.map(p=>p.id))
  const scopedIssues=indexed.filter(i=>ids.has(i.pr_id))
  const scopedRuns=data.runs.filter(r=>ids.has(r.pr_id))
  // 单次遍历生成角标数字，避免每次表格绘制都从全部问题中逐条查找。
  // 聚合范围独立于问题列表筛选条件，与 PR 详情的完整问题清单保持一致。
  const counts=issueCounts(scopedIssues)
  const home=page==='home'
  // PR 的生命周期与审查轮次互相独立，两个条件同时选择时取交集。
  const visible=selected.filter(p=>matches(q,p.title,p.repo,p.author,'#'+p.number)&&
    (!filter.status||p.state===filter.status)&&(!stage||stage===latest.get(p.id)?.status))
  // 通过仓库、PR 主键关联问题，避免不同仓库同号 PR 相互污染。
  const issues=scopedIssues.filter(i=>{
    const p=prs.get(i.pr_id)!
    return matches(q,i.title,i.path,p.repo,p.author,'#'+p.number)&&
      (!filter.type||filter.type===i.type)&&(!filter.severity||filter.severity===i.severity)&&
      (!filter.today||i.created_at.startsWith(data.today))&&
      (!filter.status||(filter.status==='active'?unresolved(i.status):i.status===filter.status))
  })
  // 日志不依赖 PR 存在。被忽略或未触发审查的事件同样可查。
  const events=data.events.filter(e=>scoped(e)&&matches(q,e.event,e.action,e.repo,e.status,e.id))
  // 搜索提示同时作为输入框的无障碍名称，键入后仍能读出搜索范围。
  const searchLabel={home:'',settings:'',rules:'',prs:'搜索标题、PR 编号或作者',issues:'搜索问题、文件或 PR 编号',repos:'搜索仓库名称',events:'搜索事件、操作或投递 ID'}[page]
  return <>
    <aside>
      <div className="brand"><img src="/mark.svg" alt=""/>PR Agent</div>
      {/* 角标对应整个所选仓库的待办，不随表格里的关键词改变。 */}
      <nav aria-label="主导航">{(Object.keys(pages) as Page[]).map(key=>{
        const [title,Icon]=pages[key]
        return <button key={key} aria-current={page===key?'page':undefined} onClick={()=>go(key)}>
          <Icon size={20} weight={page===key?'duotone':'regular'}/>{title}
          {key==='issues'&&<small>{active.filter(i=>ids.has(i.pr_id)).length}</small>}
        </button>
      })}</nav>
      <footer><GithubLogo weight="fill" size={24}/>GitHub.com</footer>
    </aside>
    <main>
      <header>
        <h1>{pages[page][0]}</h1>
        {/* 后端显式标记演示模式，不能通过仓库名推断访问权限。 */}
        {data.demo&&<span className="demo">演示模式</span>}
        {/* 访客可直接浏览，管理入口与系统配置共用一个登录表单。 */}
        {data.authenticated?<Button size="small" loading={leaving} onClick={signOut}>退出登录</Button>:data.readonly&&<>
          <span className="viewer">访客只读</span>
          {page!=='settings'&&<button className="link" onClick={()=>go('settings')}>登录管理</button>}
        </>}
        <div className="spacer"/>
        <span className="date">{data.today} · 北京时间</span>
        {/* 仓库页是全局索引，点选具体仓库时再带入 PR 列表。 */}
        {page!=='repos'&&page!=='rules'&&page!=='settings'&&<Select className="repo-select" allowClear showSearch aria-label="选择仓库" placeholder="全部仓库"
          value={repo} options={repos.map(value=>({value,label:value}))} onChange={setRepo}/>}
        {page!=='rules'&&page!=='settings'&&page!=='repos'&&<Button icon={<ArrowsClockwise size={18}/>} loading={busy} onClick={()=>reload()} aria-label="刷新数据" title="刷新数据"/>}
      </header>
      {logoutError&&<Alert type="error" message="未能确认退出登录，请检查网络后重试。"/>}
      {/* 只传入当前仓库的审查和问题，趋势与风险分布保持同一范围。 */}
      {home&&<Overview data={{...data,prs:selected,runs:scopedRuns,issues:scopedIssues}}
        toIssues={f=>go('issues',f)}/>}
      {home?<div className="overview-bottom">
        {/* 左侧关注全局执行队列，右侧跟随顶部仓库筛选。 */}
        <AgentStatus onPR={setPR} reload={()=>reload(true)}/>
        <section className="panel recent" aria-label="最近更新的 PR">
          <div className="heading"><h2>最近更新的 PR</h2>
            <button className="link" onClick={()=>go('prs')}>查看全部 <ArrowRight/></button>
          </div>
          {/* 保留最近六条。标题、提交信息分行，窄栏不复用全宽表格。 */}
          <div className="recent-rows">
            {visible.length===0&&<p className="muted">暂无拉取请求</p>}
            {visible.slice(0,6).map(p=>{
              const run=latest.get(p.id)
              const count=counts.get(p.id)
              return <button key={p.id} className="recent-pr pr-cell" onClick={()=>setPR(p.id)}>
                <GitPullRequest size={19} className={p.state} aria-hidden/>
                <span className="recent-info">
                  <strong title={p.title}>{p.title}</strong>
                  <small title={p.repo+' · '+p.author}>{p.repo} #{p.number} · {p.author} · {states[p.state]}</small>
                </span>
                <span className="recent-count">
                  <span className={'pill '+(run?.status??'')}>{run?stages[run.status]:'未审查'}</span>
                  <small>{count?.total??0} 个问题 · <b className={count?.open?'warn':''}>{count?.open??0} 未解决</b> · {count?.fixed??0} 已修复</small>
                </span>
                <time className="muted" dateTime={p.updated_at}>{stamp(p.updated_at).slice(5)}</time>
              </button>
            })}
          </div>
        </section>
      </div>:<Suspense fallback={<Skeleton active/>}>
      {page==='rules'?<Rules readOnly={data.readonly}/>:page==='settings'?<Settings demo={data.demo} authenticated={data.authenticated} signedIn={signedIn}/>:page==='repos'?
        <Repositories demo={data.demo} readOnly={data.readonly} open={(name,toIssues)=>{
          // 仓库统计可能晚于看板快照，进入明细时同步刷新 PR 和问题。
          setRepo(name);go(toIssues?'issues':'prs');void reload()
        }}/>:<section className="panel list">
        <div className="filters">
          <Input allowClear value={q} onChange={e=>setQ(e.target.value)} aria-label={searchLabel}
            prefix={<MagnifyingGlass size={17}/>} placeholder={searchLabel}/>
          {page==='prs'&&<>
            <Select aria-label="PR 状态" allowClear placeholder="PR 状态" value={filter.status} options={options(states)} onChange={status=>setFilter({status})}/>
            <Select aria-label="审查状态" allowClear placeholder="审查状态" value={stage} options={options(stages)} onChange={setStage}/>
          </>}
          {/* active 是筛选预设，不能作为处理状态提交给后端。 */}
          {page==='issues'&&<>
            <Select aria-label="问题等级" allowClear placeholder="全部等级" value={filter.severity} options={options(levels)} onChange={severity=>setFilter({...filter,severity})}/>
            <Select aria-label="问题类型" allowClear placeholder="全部类型" value={filter.type} options={options(types)} onChange={type=>setFilter({...filter,type})}/>
            <Select aria-label="问题状态" allowClear placeholder="全部状态" value={filter.status} options={options({active:'未解决',...statuses})} onChange={status=>setFilter({...filter,status})}/>
            {filter.today&&<Button onClick={()=>setFilter({...filter,today:false})}>今日新增 ×</Button>}
          </>}
          <span className="muted">共 {{home:0,rules:0,prs:visible.length,issues:issues.length,events:events.length}[page]} 条</span>
        </div>
        {/* 完整列表保留全部列，按页查看历史记录。 */}
        {page==='prs'&&<Table<PR> rowKey="id" scroll={{x:885}} pagination={pagination}
          dataSource={visible} columns={[
            {title:'拉取请求',render:(_,p)=><div className="pr-cell"><GitPullRequest size={20} className={p.state}/>
              <div><button className="text-button" onClick={()=>setPR(p.id)}>{p.title}</button>
                <small>{p.repo} <b>#{p.number}</b></small></div></div>},
            {title:'提交人',dataIndex:'author',width:'15%',ellipsis:true},
            {title:'PR 状态',width:102,render:(_,p)=><span className={'pill '+p.state}>{states[p.state]}</span>},
            {title:'最新审查',width:118,render:(_,p)=>{
              const run=latest.get(p.id)
              return run?<span className={'pill '+run.status}>{stages[run.status]}</span>:'未审查'
            }},
            // 保留三个独立数字，避免误把非待办全部解释为已修复。
            // 先展示总量，再突出仍需处理的数量，最后展示有修复结论的数量。
            {title:'总数 / 未解决 / 已修复',width:174,render:(_,p)=>{
              const row=counts.get(p.id)
              return <span>{row?.total??0}　/　<b className={row?.open?'warn':''}>{row?.open??0}</b>　/　{row?.fixed??0}</span>
            }},
            {title:'更新时间',width:134,render:(_,p)=><span className="muted">{stamp(p.updated_at).slice(5)}</span>}
          ]}/>}
        {/* 标题定位问题，来源列则定位对应 PR，避免整行点击劫持不同入口。 */}
        {page==='issues'&&<Table rowKey="id" scroll={{x:830}} pagination={pagination} dataSource={issues} columns={[
          {title:'等级',width:92,render:(_,i)=><span className={'pill '+i.severity}>{levels[i.severity]}</span>},
          {title:'问题与位置',render:(_,i)=><div><button className="text-button" onClick={()=>setIssue(i.id)}>{i.title}</button><small>{i.path?i.path+':'+i.line:''}</small></div>},
          {title:'来源 PR',width:'22%',render:(_,i)=><button className="link" onClick={()=>setPR(i.pr_id)}>{prs.get(i.pr_id)?.repo} #{prs.get(i.pr_id)?.number}</button>},
          {title:'类型',width:98,render:(_,i)=>types[i.type]},
          {title:'对话',width:88,render:(_,i)=>i.thread_resolved?'已解决':'未解决'},
          {title:'处理状态',width:110,render:(_,i)=><span className={'pill decision-state '+i.status}>{statuses[i.status]}</span>}
        ]}/>}
        {/* 保留 GitHub 的原始事件名和投递 ID，方便与 Deliveries 页面逐项核对。 */}
        {page==='events'&&<Table rowKey="id" scroll={{x:830}} pagination={pagination} dataSource={events} columns={[
          {title:'投递时间',width:172,render:(_,e)=>stamp(e.created_at)},{title:'仓库',dataIndex:'repo'},
          {title:'事件',dataIndex:'event'},{title:'操作',dataIndex:'action'},{title:'结果',dataIndex:'status'},{title:'投递 ID',dataIndex:'id',ellipsis:true}
        ]}/>}
      </section>}
      </Suspense>}
    </main>
    {/* 从 PR 进入问题时保留下层抽屉，关闭后返回之前的审查上下文。 */}
    <Suspense fallback={<Spin fullscreen delay={180} tip="正在加载详情…"/>}>
      {pr&&<PullDetail data={{...data,issues:indexed}} pr={pr} reload={reload} close={()=>setPR(undefined)} open={setIssue}/>}
      {issue&&<IssueDetail key={issue.id} data={data} issue={issue} reload={reload} close={()=>setIssue(undefined)}/>}
    </Suspense>
  </>
}

/**
 * 首次加载显示骨架，后续刷新保留上一次成功的数据和已打开的抽屉。
 * 首屏仅获取紧凑快照，问题正文、评论和处理历史在抽屉打开后加载。
 * 刷新失败后的横幅允许原位重试，避免丢失筛选和未提交的原因。
 */
function App(){
  const [data,setData]=useState<Dashboard>()
  const [error,setError]=useState('')
  const [busy,setBusy]=useState(false)
  const request=useRef(0)
  // 若手动刷新和保存重叠，较早的响应不能覆盖较新的快照。
  async function reload(background=false) {
    const id=++request.current
    setBusy(true)
    try {
      // 自动轮询引起的刷新不代表管理员正在使用页面。
      const res=await apiFetch('/api/dashboard?compact=true',background?{headers:{'X-Portal-Background':'1'}}:{})
      if(!res.ok) throw new Error()
      // 错误页或过期代理返回的 HTML 会在这里被捕获，避免替换有效快照。
      const snapshot=await res.json()
      if(id===request.current){
        setAuthenticated(snapshot.authenticated)
        setData(snapshot)
        setError('')
      }
    } catch {
      if(id===request.current) setError('无法获取审查数据，请检查服务和登录凭据。')
    } finally {
      if(id===request.current) setBusy(false)
    }
  }
  function signedIn() {
    // 即使刷新看板失败，仍可退出已建立的会话。管理数据等新快照确认后再显示。
    setData(current=>current&&{...current,authenticated:true})
    void reload()
  }
  useEffect(()=>{void reload();return watchSession()},[])
  return <>
    {error&&<Alert banner type="error" message={error} action={<Button onClick={()=>reload()}>重新加载</Button>}/>}
    {data?<Console data={data} reload={reload} busy={busy} signedIn={signedIn}/>:busy&&<Skeleton active/>}
  </>
}

// 下拉、分页和空数据文案统一使用简体中文。
createRoot(document.getElementById('root')!).render(
  <ConfigProvider locale={zhCN} theme={{token:{colorPrimary:'#345cf6',colorText:'#202b42',colorBorder:'#dce2eb',
    fontFamily:'inherit',borderRadius:8,controlHeight:36},components:{Table:{headerBg:'#f8f9fc',headerColor:'#61708a',headerSplitColor:'transparent',borderColor:'#edf0f5'}}}}>
    <App/>
  </ConfigProvider>
)
