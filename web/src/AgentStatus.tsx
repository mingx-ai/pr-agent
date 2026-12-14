import {apiFetch} from './session.ts'
import {useEffect, useRef, useState} from 'react'
import {ArrowRight, Check, Clock, FileCode, Robot} from '@phosphor-icons/react'
import {Tooltip} from 'antd'
import {agentState, dashboardKey, elapsed, steps, type Agent, type Job} from './agentModel'
import './agentStatus.css'

// 按后端阶段定位当前步骤。即使所有批次都分析完，也要等校验和发布。
const stages=Object.keys(steps) as (keyof typeof steps)[]
type OpenPR=(id:number)=>void

function Review({job,live,onPR}:{job:Job;live:boolean;onPR:OpenPR}) {
  const current=stages.indexOf(job.stage==='deepening'?'analyzing':job.stage)
  // 失联后只展示最后一次上报的耗时，避免误导为仍在运行。
  const end=live?Date.now():Date.parse(job.updated_at)
  // 仓库名与 PR 编号一起显示，避免跨仓库同号任务混淆。
  const label=job.repo+' #'+job.number
  return <div className="agent-job">
    <div className="agent-line">
      {/* 整行标题可打开详情，窄屏截断的标题仍保留完整提示。 */}
      <button className="link" title={label+' · '+job.title} aria-label={'查看 '+label+' 详情'} onClick={()=>onPR(job.pr_id)}>
        <b><span>{job.repo}</span> #{job.number}</b><span>{job.title}</span><small>查看详情 <ArrowRight aria-hidden/></small>
      </button>
      <span><Clock aria-hidden/>{live?'已用':'上次记录'} {elapsed(job.started_at,end)}</span>
    </div>
    {/* 各阶段耗时差异较大，节点表示执行顺序，不折算成整体百分比。 */}
    <ol aria-label="审查阶段" className="agent-steps">
      {stages.map((step,i)=><li key={step} className={i<current?'passed':''}
        aria-current={i===current?'step':undefined}>
        <i aria-hidden>{i<current?<Check weight="bold"/>:i+1}</i>
        {step==='analyzing'&&job.stage==='deepening'?'深度审查':steps[step]}
      </li>)}
    </ol>
    <div className="agent-meta">
      {/* 获取变更前总批次数未知，进度条仅展示已完成的批次。 */}
      {job.total>0&&<span>已完成 {job.completed} / {job.total} 批
        <progress aria-label="已完成批次" max={job.total} value={job.completed}/>
      </span>}
      {/* 默认突出文件名，悬停、聚焦或点按可查看本批所有路径。 */}
      {job.files.length>0&&<Tooltip trigger={['hover','focus','click']}
        title={job.files.map(path=><div key={path}>{path}</div>)}>
        <span className="agent-file" tabIndex={0}><FileCode aria-hidden/>
          <span>{job.files[0].split('/').pop()}</span>{job.files.length>1&&' 等 '+job.files.length+' 个文件'}
        </span>
      </Tooltip>}
      {/* 规则数和提交都取自本轮快照，后续推送不改变正在审查的版本。 */}
      <span>{job.rule_count} 条规则</span>
      <code title={job.head}>{job.head.slice(0,7)}</code>
    </div>
  </div>
}

/**
 * 全仓库共用一个队列，切换仓库不重启轮询。
 * 任务进入或退出时再刷新概览，包括在两次轮询之间结束的短任务。
 * 轮询出错保留上次快照，显式标记历史状态，下一次成功后恢复。
 */
export function AgentStatus({onPR,reload}:{onPR:OpenPR;reload:()=>Promise<void>}) {
  const [data,setData]=useState<Agent>()
  const [failed,setFailed]=useState(false)
  // 父组件刷新时会创建新的回调，定时器始终使用最近一次提交的版本。
  const refresh=useRef(reload)
  useEffect(()=>{refresh.current=reload},[reload])
  useEffect(()=>{
    // 清理与超时分开处理。前者离开页面，后者仍需重试。
    const controller=new AbortController()
    let previous:string|undefined
    let timer:number
    async function poll(){
      try {
        // 限制单次请求的等待时间，防止断网后长期停在旧状态。
        const signal=AbortSignal.any([controller.signal,AbortSignal.timeout(10000)])
        const res=await apiFetch('/api/agent',{cache:'no-store',signal})
        if(!res.ok) throw new Error()
        const next:Agent=await res.json()
        if(controller.signal.aborted) return
        // 在写入组件状态之前提取任务主键，错误响应沿用旧快照。
        const key=dashboardKey(next)
        setData(next)
        setFailed(false)
        // 首屏由上层加载主表，不因首次收到心跳而重复请求。
        if(previous!==undefined&&key!==previous) void refresh.current()
        previous=key
      } catch {
        if(!controller.signal.aborted) setFailed(true)
      }
      // 串行轮询避免慢响应覆盖后到的进度，离开概览时同时取消请求和计时。
      if(!controller.signal.aborted) timer=window.setTimeout(poll,3000)
    }
    void poll()
    return ()=>{controller.abort();window.clearTimeout(timer)}
  },[])

  // 心跳失效与网络异常都会停止指示灯和计时，状态文字区分原因。
  const live=!!data?.online&&!failed
  const count=data?.jobs.length??0
  const state=agentState(data,failed)
  // 心跳时间沿用服务端时区，断线时补充日期以便判断记录新旧。
  const heartbeat=data?.heartbeat?.slice(live?11:5,19).replace('T',' ')
  return <section className="panel agent-status" aria-label="全部仓库的 Agent 状态" data-live={live}>
    <div className="agent-top">
      <div className="agent-icon"><Robot size={25} weight="duotone" aria-hidden/></div>
      <h2>审查 Agent</h2>
      <span role="status" className={'pill '+(failed?'failed':!live?'':count?'running':data?.queued?'queued':'completed')}>{state}</span>
      {/* 独立标出模拟任务，避免将回放误认为真实的后台请求。 */}
      {data?.demo&&<span className="agent-demo">模拟回放</span>}
      {heartbeat&&<span className="agent-beat">{live?'心跳':'上次心跳'} {heartbeat}</span>}
    </div>
    <div className="agent-body">
    {/* 空闲时保留与执行中相同的面板高度，避免轮询时右侧列表发生跳动。 */}
    {!count&&<div className="agent-waiting">
      <Robot size={38} weight="duotone" aria-hidden/>
      {failed?'暂时无法获取任务':!data?'正在连接 Agent':!live?'等待 Worker 心跳':
        data.queued?'任务已入队，等待执行':'当前没有审查任务'}
    </div>}
    {/* 同一个 PR 可能存在多个轮次，使用轮次编号维持节点身份。 */}
    {data?.jobs.map(job=><Review key={job.id} job={job} live={live} onPR={onPR}/>)}
    </div>
    <div className="agent-bottom">
      {/* 连接异常优先展示重试提示，旧队列和任务数不可当作实时数据。 */}
      <span className="agent-summary">{failed?'状态获取失败，正在重试':data&&<>
        全部仓库{count>0&&' · '+count+(live?' 个任务执行中':' 条上次记录')} · {data.queued} 个排队
      </>}</span>
    </div>
  </section>
}
