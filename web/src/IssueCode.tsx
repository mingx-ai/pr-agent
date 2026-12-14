import {lazy, Suspense, useEffect, useState} from 'react'
import {CaretDown, Check, Copy, FileCode} from '@phosphor-icons/react'
import {apiFetch} from './session'
import type {Issue} from './model'

type Line={old:number|null;new:number|null;kind:'add'|'delete'|'context';text:string}
type ReviewCode={head?:string;snippet:string;rows:Line[];path:string;line:number}
// 高亮资源加载失败时保留原始代码，避免整页因异步模块失败而中断。
const Highlight=lazy(()=>import('./Highlight').catch(()=>({default:({text}:{text:string;path:string})=>text})))

export function IssueCode({issue}:{issue:Issue}) {
  const [code,setCode]=useState<ReviewCode>()
  const [failed,setFailed]=useState(false)
  const [attempt,setAttempt]=useState(0)
  const [copy,setCopy]=useState('')
  const [expanded,setExpanded]=useState(true)
  useEffect(()=>{
    const controller=new AbortController()
    async function read(){
      try {
        // 详情正文已经记录用户的打开操作，代码也可能因后台复核移动位置而自动重载。
        const res=await apiFetch('/api/issues/'+issue.id+'/code',{signal:controller.signal,
          headers:attempt?{}:{'X-Portal-Background':'1'}})
        if(!res.ok) throw new Error()
        const result=await res.json()
        if(!controller.signal.aborted) setCode(result)
      }catch{if(!controller.signal.aborted) setFailed(true)}
    }
    void read()
    return ()=>controller.abort()
  },[issue.id,attempt])
  useEffect(()=>{
    if(!copy) return
    const timer=window.setTimeout(()=>setCopy(''),2000)
    return ()=>window.clearTimeout(timer)
  },[copy])
  async function copyLine(){
    if(!code?.snippet) return
    try {await navigator.clipboard.writeText(code.snippet);setCopy('已复制')}
    catch {setCopy('请手动复制')}
  }
  const path=code?.path||issue.path
  const line=code?.line||issue.line
  const deleted=issue.side==='LEFT'
  const historical=path!==issue.path||line!==issue.line
  return <section className="review-code" aria-label="问题代码">
    <div className="file-bar">
      <button type="button" aria-expanded={expanded} onClick={()=>setExpanded(!expanded)}>
        <CaretDown size={15}/><FileCode size={17}/><code>{path}</code>
        <span>{code?.head?code.head.slice(0,8)+' · ':historical?'原行评 · ':''}{deleted?'删除行 · ':''}L{line}</span>
      </button>
      {code?.snippet&&<button className="copy-line" onClick={copyLine} aria-label="复制问题代码" title="复制问题代码">
        {copy==='已复制'?<Check size={16}/>:<Copy size={16}/>}<span aria-live="polite">{copy||'复制代码'}</span>
      </button>}
    </div>
    {expanded&&<>
      {failed?<div className="code-note">代码加载失败 <button className="link" onClick={()=>{setFailed(false);setAttempt(attempt+1)}}>重试</button></div>
        :!code?<div className="code-note" role="status">正在加载代码…</div>
        :code.rows.length?<div className={code.head?'diff-scroll source-lines':'diff-scroll'} tabIndex={0} aria-label={code.head?'提交源码':'代码差异'}>
          <table><tbody>{code.rows.map((row,index)=>
            <tr key={index} className={row.kind+((deleted?row.old:row.new)===line?' target-line':'')}>
              <td>{row.old}</td><td>{row.new}</td><td>{row.kind==='add'?'+':row.kind==='delete'?'−':' '}</td>
              <td><Suspense fallback={row.text}><Highlight path={path} text={row.text}/></Suspense></td>
            </tr>)}</tbody></table>
        </div>:code.snippet?<div className="saved-code">
          <span>审查原文</span><pre tabIndex={0}><Suspense fallback={code.snippet}><Highlight path={path} text={code.snippet}/></Suspense></pre>
        </div>:<div className="code-note">本条审查未保存代码片段</div>}
      {historical&&<div className="code-note">当前定位 <code>{issue.path}:{issue.line}</code></div>}
    </>}
  </section>
}
