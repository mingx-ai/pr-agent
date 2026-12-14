import {IssueCode} from './IssueCode'
import './issueDetail.css'
import {apiFetch} from './session.ts'
import {useEffect, useRef, useState, type ReactNode} from 'react'
import {Alert, Button, Drawer, Empty, Input, Select, Tabs, Timeline} from 'antd'
import {ArrowSquareOut, ChatCircleText, ClockCounterClockwise, GitCommit, LockSimple} from '@phosphor-icons/react'
import {canRetry, commentText, decision, issueCounts, issueLocation, issueThread, levels, stages, statuses, types, type Dashboard, type Decision, type Detail, type PullSnapshot} from './model'
import {useIssueLocations} from './useIssueLocations'
import {options, stamp} from './format'

// 仅允许进入 github.com 的 HTTPS 链接；仓库提交中的文本不解析为 HTML。
export function External({url,children}:{url:string;children:ReactNode}) {
  return url?.startsWith('https://github.com/')?
    <a className="link" href={url} target="_blank" rel="noopener noreferrer">{children} <ArrowSquareOut/></a>:null
}

// 两种写操作均等待服务器确认，失败时保留用户输入和当前面板。
async function post(path:string, body?:object) {
  // 重试接口不带请求体，状态接口使用 JSON。凭据按浏览器同源规则传递。
  const res=await apiFetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
  if(!res.ok) {
    // FastAPI 的校验错误可能是数组，禁止把非文本对象直接交给 React。
    const detail=(await res.json().catch(()=>null))?.detail
    throw Object.assign(new Error(typeof detail==='string'?detail:'操作失败，请刷新后重试'),{status:res.status})
  }
}

// 历史规范按需加载，避免轮询看板时为每一轮重复传输全文。
function RuleSnapshot({id}:{id:number}) {
  type Snapshot={id:number;title:string;content:string;version:number}
  const [rows,setRows]=useState<Snapshot[]|null>()
  const [error,setError]=useState(false)
  async function read(){
    if(rows!==undefined) return
    setError(false)
    try{
      const res=await apiFetch('/api/runs/'+id+'/rules',{cache:'no-store'})
      if(!res.ok) throw new Error()
      setRows(await res.json())
    }catch{setError(true)}
  }
  // 旧版历史和未领取的任务没有快照，不能直接按未配置规则处理。
  return <details onToggle={e=>{if(e.currentTarget.open) void read()}}>
    <summary>本轮审查规范</summary>
    {error?<p className="error">读取失败，请收起后重试</p>:rows===undefined?'读取中…':
      rows===null?'暂无规范快照':!rows.length?'仅使用内置审查要求':
      rows.map(r=><div key={r.id}><b>{r.title} · 版本 {r.version}</b><pre>{r.content}</pre></div>)}
  </details>
}

type Shared={id:number;data:Dashboard;reload:()=>Promise<boolean>;close:()=>void}
/**
 * 聚合同一个 PR 的历史审查与长期跟踪的问题。
 * 一个问题可以跨多次推送继续复核，不能按最新提交过滤。
 * 每条审查保留当时的文件清单与摘要，便于追溯增量范围。
 */
export function PullDetail({data,id,close,open,reload}:Shared & {open:(id:number)=>void}) {
  const [busy,setBusy]=useState<number>()
  const [error,setError]=useState('')
  const [snapshot,setSnapshot]=useState<PullSnapshot>()
  const [failed,setFailed]=useState(false)
  const locations=useIssueLocations(data.readonly?snapshot?.issues:undefined)
  // 打开抽屉是主动操作，之后由概览轮询触发的刷新不能给会话续期。
  const background=useRef(data).current!==data
  useEffect(()=>{
    const controller=new AbortController()
    const {signal}=controller
    setFailed(false)
    void apiFetch('/api/pulls/'+id,{signal,headers:background?{'X-Portal-Background':'1'}:{}}).then(async res=>{
      if(!res.ok) throw new Error()
      const result=await res.json()
      if(!signal.aborted) setSnapshot(result)
    }).catch(()=>{if(!signal.aborted) setFailed(true)})
    return ()=>controller.abort()
  },[id,data])
  if(failed||!snapshot) return <Drawer open onClose={close} title="拉取请求" width={620}>
    {failed?<Alert type="warning" message="读取 PR 失败" action={<Button onClick={()=>reload()}>重试</Button>}/>:'正在加载 PR…'}
  </Drawer>
  const {issues,runs,pr}=snapshot
  // 抽屉只使用当前 PR 的完整问题清单，不依赖列表分页结果。
  const counts=issueCounts(issues).get(pr.id)
  // 失败任务从断点重试，部分完成的任务另起一轮补审。
  async function retry(id:number,supplement:boolean) {
    // 期间禁用其他行的重试按钮，避免多轮同时入队。
    setBusy(id)
    setError('')
    try {await post('runs/'+id+(supplement?'/supplement':'/retry'));await reload()}
    catch(e){setError((e as Error).message)}
    finally{setBusy(undefined)}
  }
  // 演示后端不连接 GitHub，也不接受任务重试。
  // 未完成的任务即使有默认耗时零值，也显示为「未结束」。
  const reviews=runs.map(r=><article key={r.id}>
    <div className="row"><b>#{r.id} · {r.mode==='full'?'全量':'增量'}审查</b>
      <span className={'pill '+r.status}>{stages[r.status]}</span></div>
    <p className="muted">{stamp(r.created_at)} · {r.head.slice(0,8)} · {r.finished_at?r.duration?.toFixed(1)+' 秒':'未结束'} · {r.tokens} tokens</p>
    <p>{r.summary}</p>
    <RuleSnapshot id={r.id}/>
    {r.error&&<p className="error">{r.error}</p>}
    {!!r.incomplete_files?.length&&<details><summary>未完整覆盖 {r.incomplete_files.length} 个文件</summary>
      <pre>{r.incomplete_files.join('\n')}</pre></details>}
    {!!r.files?.length&&<details><summary>涉及 {r.files.length} 个文件</summary><pre>{r.files.join('\n')}</pre></details>}
    {!data.readonly && !data.demo && canRetry(pr,r) &&
      <Button loading={busy===r.id} disabled={busy!==undefined} onClick={()=>retry(r.id,r.status==='partial')}>
        {r.status==='partial'?'补审未覆盖文件':'重试审查'}</Button>}
  </article>)
  // 每条审查意见独立展示处理结果；GitHub 对话状态不参与修复判定。
  const findings=issues.map(i=><article key={i.id}>
    <div className="row"><span className={'pill '+i.severity}>{levels[i.severity]}</span>
      <button className="text-button" onClick={()=>open(i.id)}>{i.title}</button></div>
    {(i.path||locations[i.id])&&<p className="muted">{issueLocation(i.path?i:locations[i.id])}</p>}
    <div className="row"><span className={'pill decision-state '+i.status}>{statuses[i.status]}</span>
      {i.thread_resolved?'对话已解决':'对话未解决'} · {i.comment_count??0} 条评论
      <button className="link" onClick={()=>open(i.id)}>{data.readonly?'查看详情':'处理详情'}</button></div>
  </article>)
  return <Drawer open onClose={close} title={pr.repo+' #'+pr.number} width={620}>
    <h2>{pr.title}</h2>
    <p className="row">{pr.author}<GitCommit/>{pr.head.slice(0,8)}<External url={pr.url}>查看 PR</External></p>
    {error&&<Alert type="error" message={error}/>}
    {/* 先展示需要处理的意见，运行错误和任务摘要可从审查记录查阅。 */}
    <p>问题总数 {issues.length}　·　未解决 {counts?.open??0}　·　已修复 {counts?.fixed??0}</p>
    <Tabs items={[
      {key:'issues',label:'问题与评论 ('+issues.length+')',children:issues.length?findings:<Empty description="暂无问题"/>},
      {key:'runs',label:'审查记录 ('+runs.length+')',children:runs.length?reviews:<Empty description="暂无审查"/>}
    ]}/>
  </Drawer>
}

/**
 * 人工处理只更新本地问题生命周期，不会替用户关闭 GitHub 对话。
 * 在提交成功之前，顶部展示原状态，下拉框展示拟提交状态。
 * 标为误报或已接受风险的问题允许重新开启，历史记录继续保留。
 */
export function IssueDetail({data,id,close,reload}:Shared) {
  const [detail,setDetail]=useState<Detail>()
  const [failure,setFailure]=useState(0)
  const [retry,setRetry]=useState(0)
  const background=useRef(data).current!==data
  useEffect(()=>{
    const controller=new AbortController()
    async function read(){
      setFailure(0)
      try {
        const res=await apiFetch('/api/issues/'+id,{signal:controller.signal,
          headers:background?{'X-Portal-Background':'1'}:{}})
        if(!res.ok) {
          if(!controller.signal.aborted){setDetail(undefined);setFailure(res.status)}
          return
        }
        const result=await res.json()
        if(!controller.signal.aborted) setDetail(result)
      } catch {if(!controller.signal.aborted){setDetail(undefined);setFailure(503)}}
    }
    void read()
    return ()=>controller.abort()
  },[id,data,retry])
  const [draft,setDraft]=useState<Decision>()
  const [busy,setBusy]=useState(false)
  const [error,setError]=useState('')
  if(!detail) return <Drawer open onClose={close} title={'问题详情 #'+id} width="min(840px, 100vw)">
    {failure===401?<div className="private-note"><LockSimple size={17}/>该仓库未确认公开，请登录管理后查看问题详情。</div>
     :failure?<Alert type="warning" message="暂时无法读取问题详情" action={<Button onClick={()=>setRetry(retry+1)}>重试</Button>}/>
     :<p role="status">正在加载问题详情…</p>}
  </Drawer>
  const i=detail.issue
  const edit=decision(i,draft)
  const stale=edit.updated_at!==i.updated_at
  // 评论按对话顺序阅读，处理历史优先显示最近一次判定。
  const {root,replies}=issueThread(detail.comments,i)
  const history=[...detail.history].sort((a,b)=>b.created_at.localeCompare(a.created_at))
  // 保存后重新拉取问题、时间线和概览，禁止重复提交同一次变更。
  async function save() {
    setBusy(true)
    setError('')
    try {
      // 原因可选；去除纯空白后由后端生成默认处理说明。
      await post('issues/'+i.id+'/status',{...edit,reason:edit.reason.trim()})
      setDraft(undefined)
    }catch(e){
      setError((e as Error).message)
      if((e as {status?:number}).status!==409) {setBusy(false);return}
    }
    // 新快照会同时刷新两个抽屉。看板刷新失败时仍需单独确认已提交的决定。
    if(!await reload()) setRetry(n=>n+1)
    setBusy(false)
  }
  return <Drawer open onClose={close} title={'问题详情 #'+i.id} width="min(840px, 100vw)" rootClassName="issue-drawer"
    extra={<div className="row"><span className={'pill decision-state '+i.status}>{statuses[i.status]}</span>
      <External url={i.comment_url}>GitHub 评论</External></div>}>
    <div className="review-thread">
      <IssueCode key={[i.id,i.comment_id,i.path,i.line].join('/')} issue={i}/>
      <div className="review-entry">
        <div className="byline">
          <img src="/mark.svg" alt=""/>
          <b>{root?.author?.replace(/\[bot\]$/,'')||'PR Agent'}</b>
          <span className="bot-label">Bot</span>
          <time>{stamp(root?.created_at||i.created_at)}</time>
        </div>
        <h2 className="review-title"><span className={'pill '+i.severity}>{levels[i.severity]}</span>
          <span>{types[i.type]}</span><span className="title-divider"/> {i.title}</h2>
          <h3>问题描述</h3><ReviewText text={i.description}/>
          {i.suggestion&&<><h3>修复建议</h3><ReviewText text={i.suggestion}/></>}
          {i.verification&&<><h3>复核依据</h3><ReviewText text={i.verification}/></>}
      </div>
      <div className="discussion-bar">
        <ChatCircleText size={17}/>GitHub 对话
        <span>{replies.length} 条回复</span>
        <span className="spacer"/>{!i.comment_id?'未发布行评':i.thread_resolved?'已解决':'未解决'}
      </div>
      {replies.map(c=><div className="review-entry reply" key={c.id}>
        <div className="byline">
          <span className="reply-avatar" aria-hidden>{c.author.slice(0,1).toUpperCase()}</span>
          <b>{c.author}</b><time>{stamp(c.created_at)}</time>
          <span className="spacer"/><External url={c.url}>原文</External>
        </div>
        <ReviewText text={commentText(c.body)}/>
      </div>)}
    </div>
    {!data.readonly&&<section className="issue-action">
      <h3>处理状态</h3>
      <Input.TextArea aria-label="处理原因" placeholder="填写处理原因（选填）" maxLength={500} autoSize={{minRows:2,maxRows:5}}
        disabled={busy||stale} value={edit.reason} onChange={e=>setDraft(decision(i,draft,{reason:e.target.value}))}/>
      <div className="row"><Select aria-label="处理状态" disabled={busy||stale} value={edit.status} options={options(statuses)}
        onChange={status=>setDraft(decision(i,draft,{status}))}/>
        <Button type="primary" disabled={stale||edit.status===i.status} loading={busy} onClick={save}>保存状态</Button></div>
      {stale?<Alert type="warning" message="问题已更新，请核对最新状态后重新选择。" action={
        <Button onClick={()=>{setError('');setDraft(decision(i,undefined,{reason:edit.reason}))}}>重新选择</Button>
      }/>:error&&<Alert type="error" message={error}/>}
    </section>}
    <details className="issue-history">
      <summary><ClockCounterClockwise size={17}/>处理历史（{history.length}）</summary>
      {!history.length&&<p className="muted">暂无状态变更</p>}
      <Timeline items={history.map(h=>({children:<><b>{statuses[h.status]}</b> · {stamp(h.created_at)}
        {h.reason&&<p>{h.reason}</p>}</>}))}/>
    </details>
  </Drawer>
}

// 保留模型和回复中的原始段落，常见的行内代码只做文本样式处理。
function ReviewText({text}:{text:string}) {
  return <>{text.split(/(?<=[。；])(?=触发条件：|实际行为：|预期行为：|影响：|修复建议：)/).map((line,n)=>
    <p key={n}>{line.split(/(`[^`\n]+`)/g).map((part,index)=>index%2?<code key={index}>{part.slice(1,-1)}</code>:part)}</p>)}</>
}
