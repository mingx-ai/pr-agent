import {apiFetch,logout,setAuthenticated,watchSession} from './session.ts'
import {lazy, Suspense, useEffect, useRef, useState} from 'react'
import {createRoot} from 'react-dom/client'
import {Alert, Button, ConfigProvider, Select, Skeleton, Spin} from 'antd'
import zhCN from 'antd/locale/zh_CN'
import {ArrowRight, ArrowsClockwise, ListChecks, BookBookmark, CircleDashed, GearSix, GithubLogo, GitPullRequest, MagnifyingGlass, SquaresFour, WebhooksLogo} from '@phosphor-icons/react'
import {options, stamp} from './format'
import type {RefTable} from 'antd/es/table/interface'
import {Overview, type Filter} from './Overview'
import {levels,stages,states,statuses,types,type Dashboard,type PullRow} from './model'
import {useIssueLocations} from './useIssueLocations'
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

function App() {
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
  const [pageNumber,setPageNumber]=useState(1)
  // 只存选中的主键。保存后即使问题从筛选列表消失，仍然可以查看详情。
  const [prId,setPR]=useState<number>()
  const [issueId,setIssue]=useState<number>()
  const home=page==='home'
  const params=new URLSearchParams({tab:page,page:String(pageNumber)})
  for(const [name,value] of Object.entries({repo,q:q.trim(),stage,...filter})){
    if(value) params.set(name,String(value))
  }
  const path=home||page==='prs'||page==='issues'||page==='events'?'/api/dashboard/view?'+params:''
  const {data,error,busy,current,reload,signedIn}=useDashboard(path,!!q)
  const locations=useIssueLocations(current&&data?.readonly?data.issues:undefined)
  const warning=error&&<Alert banner type="error" message={error} action={<Button onClick={()=>reload()}>重新加载</Button>}/>
  if(!data) return <>{warning}{busy&&<Skeleton active/>}</>
  // 新筛选的响应未到达前不能展示上一仓库或上一页的数据。
  const visible=current?data.prs??[]:[]
  const issues=current?data.issues??[]:[]
  const events=current?data.events??[]:[]
  const pagination={current:current?data.page:pageNumber,total:current?data.total:0,pageSize:12,
    showSizeChanger:false,hideOnSinglePage:true,onChange:setPageNumber}
  function go(next:Page,f:Filter={}) {
    setPage(next)
    setPageNumber(1)
    setQ('')
    setFilter(f)
    setStage(undefined)
    window.scrollTo(0,0)
  }
  function filterBy(f:Filter) {
    setPageNumber(1)
    setFilter(f)
  }
  const issueLabel=data.readonly&&!repo?'搜索问题或 PR 编号，选仓库后可搜文件':'搜索问题、文件或 PR 编号'
  const searchLabel={home:'',settings:'',rules:'',prs:'搜索标题、PR 编号或作者',issues:issueLabel,repos:'搜索仓库名称',events:data.readonly?'搜索事件或操作':'搜索事件、操作或投递 ID'}[page]
  return <>
    {warning}
    <aside>
      <div className="brand"><img src="/mark.svg" alt=""/>PR Agent</div>
      {/* 角标对应整个所选仓库的待办，不随表格里的关键词改变。 */}
      <nav aria-label="主导航">{(Object.keys(pages) as Page[]).map(key=>{
        const [title,Icon]=pages[key]
        return <button key={key} aria-current={page===key?'page':undefined} onClick={()=>go(key)}>
          <Icon size={20} weight={page===key?'duotone':'regular'}/>{title}
          {key==='issues'&&<small>{data.active}</small>}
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
          value={repo} options={data.repos.map(value=>({value,label:value}))} onChange={name=>{setPageNumber(1);setRepo(name)}}/>}
        {page!=='rules'&&page!=='settings'&&page!=='repos'&&<Button icon={<ArrowsClockwise size={18}/>} loading={busy} onClick={()=>reload()} aria-label="刷新数据" title="刷新数据"/>}
      </header>
      {logoutError&&<Alert type="error" message="未能确认退出登录，请检查网络后重试。"/>}
      {home&&(current&&data.overview?<Overview data={data.overview} active={data.active}
        toIssues={f=>go('issues',f)}/>:<Skeleton active={busy}/>)}
      {home?<div className="overview-bottom">
        {/* 左侧关注全局执行队列，右侧跟随顶部仓库筛选。 */}
        <AgentStatus onPR={setPR} reload={async()=>{await reload(true)}}/>
        <section className="panel recent" aria-label="最近更新的 PR">
          <div className="heading"><h2>最近更新的 PR</h2>
            <button className="link" onClick={()=>go('prs')}>查看全部 <ArrowRight/></button>
          </div>
          {/* 保留最近六条。标题、提交信息分行，窄栏不复用全宽表格。 */}
          <div className="recent-rows">
            {current&&visible.length===0&&<p className="muted">暂无拉取请求</p>}
            {visible.map(p=>{
              const count=p.counts
              return <button key={p.id} className="recent-pr pr-cell" onClick={()=>setPR(p.id)}>
                <GitPullRequest size={19} className={p.state} aria-hidden/>
                <span className="recent-info">
                  <strong title={p.title}>{p.title}</strong>
                  <small title={p.repo+' · '+p.author}>{p.repo} #{p.number} · {p.author} · {states[p.state]}</small>
                </span>
                <span className="recent-count">
                  <span className={'pill '+(p.stage??'')}>{p.stage?stages[p.stage]:'未审查'}</span>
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
          setRepo(name);go(toIssues?'issues':'prs')
        }}/>:<section className="panel list">
        <div className="filters">
          <Input allowClear value={q} onChange={e=>{setPageNumber(1);setQ(e.target.value)}} aria-label={searchLabel}
            prefix={<MagnifyingGlass size={17}/>} placeholder={searchLabel}/>
          {page==='prs'&&<>
            <Select aria-label="PR 状态" allowClear placeholder="PR 状态" value={filter.status} options={options(states)} onChange={status=>filterBy({status})}/>
            <Select aria-label="审查状态" allowClear placeholder="审查状态" value={stage} options={options(stages)} onChange={value=>{setPageNumber(1);setStage(value)}}/>
          </>}
          {/* active 是筛选预设，不能作为处理状态提交给后端。 */}
          {page==='issues'&&<>
            <Select aria-label="问题等级" allowClear placeholder="全部等级" value={filter.severity} options={options(levels)} onChange={severity=>filterBy({...filter,severity})}/>
            <Select aria-label="问题类型" allowClear placeholder="全部类型" value={filter.type} options={options(types)} onChange={type=>filterBy({...filter,type})}/>
            <Select aria-label="问题状态" allowClear placeholder="全部状态" value={filter.status} options={options({active:'未解决',...statuses})} onChange={status=>filterBy({...filter,status})}/>
            {filter.today&&<Button onClick={()=>filterBy({...filter,today:false})}>今日新增 ×</Button>}
          </>}
          <span className="muted">共 {current?data.total:'…'} 条</span>
        </div>
        {/* 完整列表保留全部列，按页查看历史记录。 */}
        {page==='prs'&&<Table<PullRow> rowKey="id" scroll={{x:885}} pagination={pagination} loading={busy}
          dataSource={visible} columns={[
            {title:'拉取请求',render:(_,p)=><div className="pr-cell"><GitPullRequest size={20} className={p.state}/>
              <div><button className="text-button" onClick={()=>setPR(p.id)}>{p.title}</button>
                <small>{p.repo} <b>#{p.number}</b></small></div></div>},
            {title:'提交人',dataIndex:'author',width:'15%',ellipsis:true},
            {title:'PR 状态',width:102,render:(_,p)=><span className={'pill '+p.state}>{states[p.state]}</span>},
            {title:'当前审查',width:118,render:(_,p)=>p.stage?<span className={'pill '+p.stage}>{stages[p.stage]}</span>:'未审查'},
            // 保留三个独立数字，避免误把非待办全部解释为已修复。
            // 先展示总量，再突出仍需处理的数量，最后展示有修复结论的数量。
            {title:'总数 / 未解决 / 已修复',width:174,render:(_,p)=>{
              const row=p.counts
              return <span>{row?.total??0}　/　<b className={row?.open?'warn':''}>{row?.open??0}</b>　/　{row?.fixed??0}</span>
            }},
            {title:'更新时间',width:134,render:(_,p)=><span className="muted">{stamp(p.updated_at).slice(5)}</span>}
          ]}/>}
        {/* 标题定位问题，来源列则定位对应 PR，避免整行点击劫持不同入口。 */}
        {page==='issues'&&<Table rowKey="id" scroll={{x:830}} pagination={pagination} loading={busy} dataSource={issues} columns={[
          {title:'等级',width:92,render:(_,i)=><span className={'pill '+i.severity}>{levels[i.severity]}</span>},
          {title:'问题与位置',render:(_,i)=><div><button className="text-button" onClick={()=>setIssue(i.id)}>{i.title}</button><small>{i.path?i.path+':'+i.line:locations[i.id]?locations[i.id].path+':'+locations[i.id].line:''}</small></div>},
          {title:'来源 PR',width:'22%',render:(_,i)=><button className="link" onClick={()=>setPR(i.pr_id)}>{i.repo} #{i.number}</button>},
          {title:'类型',width:98,render:(_,i)=>types[i.type]},
          {title:'对话',width:88,render:(_,i)=>i.thread_resolved?'已解决':'未解决'},
          {title:'处理状态',width:110,render:(_,i)=><span className={'pill decision-state '+i.status}>{statuses[i.status]}</span>}
        ]}/>}
        {/* 保留 GitHub 的原始事件名和投递 ID，方便与 Deliveries 页面逐项核对。 */}
        {page==='events'&&<Table rowKey="id" scroll={{x:830}} pagination={pagination} loading={busy} dataSource={events} columns={[
          {title:'投递时间',width:172,render:(_,e)=>stamp(e.created_at)},{title:'仓库',dataIndex:'repo'},
          {title:'事件',dataIndex:'event'},{title:'操作',dataIndex:'action'},{title:'结果',dataIndex:'status'},{title:'投递 ID',dataIndex:'id',ellipsis:true}
        ]}/>}
      </section>}
      </Suspense>}
    </main>
    {/* 从 PR 进入问题时保留下层抽屉，关闭后返回之前的审查上下文。 */}
    <Suspense fallback={<Spin fullscreen delay={180} tip="正在加载详情…"/>}>
      {prId&&<PullDetail key={prId} data={data} id={prId} reload={reload} close={()=>setPR(undefined)} open={setIssue}/>}
      {issueId&&<IssueDetail key={issueId} data={data} id={issueId} reload={reload} close={()=>setIssue(undefined)}/>}
    </Suspense>
  </>
}

// 筛选和翻页均通过服务端完成。仅搜索输入防抖，手动刷新、保存和轮询立即生效。
function useDashboard(path:string,searching:boolean) {
  const [data,setData]=useState<Dashboard>()
  const [loaded,setLoaded]=useState('')
  const [error,setError]=useState('')
  const [busy,setBusy]=useState(true)
  const request=useRef<AbortController|undefined>(undefined)
  const latest=useRef(path)
  async function reload(background=false) {
    // 等待保存期间用户可能已关掉抽屉并切换筛选。旧回调应刷新当前页。
    const target=latest.current
    request.current?.abort()
    const controller=new AbortController()
    request.current=controller
    setBusy(true)
    try {
      const res=await apiFetch(target||'/api/dashboard/view',{signal:controller.signal,
        headers:background?{'X-Portal-Background':'1'}:{}})
      if(!res.ok) throw new Error()
      const snapshot=await res.json()
      if(!controller.signal.aborted){
        setAuthenticated(snapshot.authenticated)
        setData(snapshot)
        setLoaded(target)
        setError('')
        return true
      }
    } catch {
      if(!controller.signal.aborted) setError('无法获取审查数据，请检查服务和登录凭据。')
    } finally {
      if(!controller.signal.aborted) setBusy(false)
    }
    return false
  }
  function signedIn() {
    setData(current=>current&&{...current,authenticated:true})
    void reload()
  }
  useEffect(()=>watchSession(),[])
  useEffect(()=>{
    latest.current=path
    if(!path) return
    const timer=window.setTimeout(()=>void reload(),searching?220:0)
    return ()=>{window.clearTimeout(timer);request.current?.abort()}
  },[path,searching])
  return {data,error,busy,current:loaded===path,reload,signedIn}
}

// 下拉、分页和空数据文案统一使用简体中文。
createRoot(document.getElementById('root')!).render(
  <ConfigProvider locale={zhCN} theme={{token:{colorPrimary:'#345cf6',colorText:'#202b42',colorBorder:'#dce2eb',
    fontFamily:'inherit',borderRadius:8,controlHeight:36},components:{Table:{headerBg:'#f8f9fc',headerColor:'#61708a',headerSplitColor:'transparent',borderColor:'#edf0f5'}}}}>
    <App/>
  </ConfigProvider>
)
