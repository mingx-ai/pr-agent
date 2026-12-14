import {apiFetch} from './session.ts'
// null 跟随全部已启用的全局规则，空数组只使用 Agent 内置规范。
export type Policy={enabled:boolean;rule_ids:number[]|null}
// 授权来自 GitHub，允许范围来自系统设置，enabled 记录仓库自身意愿。
export type Repository=Policy & {
  id:number;name:string;authorized:boolean;allowed:boolean;version:number
  prs:number;runs:number;completed:number;partial:number;failed:number
  issues:number;unresolved:number;fixed:number;dismissed:number;risks:number;tokens:number
}
// 列表无需规则全文，审查执行时再由后端加载并保存快照。
export type RepoRule={id:number;title:string;enabled:boolean}
// 同步出错仍可返回上次的清单，错误提示与成功同步时间可以同时存在。
export type Inventory={
  items:Repository[];rules:RepoRule[];synced_at:string;error:string
  page:number;total:number;count:number;active:number
}

// 过期、排队、执行中的任务尚无可评估的完整结论，分母不计入这些任务。
export function completion({completed,partial,failed}:Pick<Repository,'completed'|'partial'|'failed'>) {
  const total=completed+partial+failed
  return total?(completed/total).toLocaleString('zh-CN',{style:'percent',maximumFractionDigits:1}):'—'
}

// 只展示运行时实际生效的数量，失效的绑定需在编辑器中可见且可移除。
export function ruleLabel(ids:Policy['rule_ids'],rules:RepoRule[]) {
  const enabled=rules.filter(r=>r.enabled)
  if(ids===null) return '跟随全局 · '+enabled.length+' 条'
  if(!ids.length) return '仅内置规范'
  return '自选 · '+enabled.filter(r=>ids.includes(r.id)).length+' / '+ids.length+' 条生效'
}

// 与看板共用同源管理员认证。每次读取都需使用服务器返回的最新版本。
async function request<T>(path:string,init?:RequestInit):Promise<T> {
  const res=await apiFetch('/api/repositories'+path,{cache:'no-store',...init})
  // 代理错误页可能包含诊断信息，界面只使用 API 返回的文本提示。
  const data=await res.json().catch(()=>null)
  if(!res.ok||!data) throw new Error(typeof data?.detail==='string'?data.detail:'仓库请求失败，请刷新后重试。')
  return data
}

// 仅管理员主动刷新时同步 GitHub，进入页面和保存配置后直接读取本地清单。
export async function loadRepositories(refresh?:{readOnly:boolean;onSynced:(message:string)=>void},
  filter?:{page:number;q:string},signal?:AbortSignal) {
  // 先报告同步成功，后续读取失败时仍可区分两次请求的结果。
  if(refresh&&!refresh.readOnly) refresh.onSynced((await syncRepositories()).message)
  const path=filter?'?'+new URLSearchParams({page:String(filter.page),q:filter.q.trim()}):''
  return request<Inventory>(path,{signal}).catch(()=>{throw new Error('读取仓库列表失败，请刷新重试。')})
}
export const syncRepositories=()=>request<{message:string}>('/sync',{method:'POST'})

// 以打开表单时的版本提交，防止后台同步或另一管理员的更改被静默覆盖。
export function saveRepository({id,version,enabled,rule_ids}:Repository) {
  return request<{message:string}>('/'+id,{method:'PUT',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({version,enabled,rule_ids})})
}
