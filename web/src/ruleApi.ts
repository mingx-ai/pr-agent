import {apiFetch} from './session.ts'
// 编辑器只持有可写字段，版本号来自打开时的列表快照。
export type RuleFields={title:string;content:string;enabled:boolean}
export type Rule=RuleFields & {id:number;version:number;updated_at:string}

// 省略表单表示删除，此时必须传入原始规则。
// 编辑与启停共用 PUT，避免两条路径使用不同的版本校验方式。
export async function writeRule(...[rule,fields]:[Rule]|[Rule|undefined,RuleFields]) {
  const url=rule?`/api/rules/${rule.id}`:'/api/rules'
  const res=fields?await apiFetch(url,{
    method:rule?'PUT':'POST',headers:{'Content-Type':'application/json'},
    // 新增时 JSON.stringify 会省略值为 undefined 的版本号。
    body:JSON.stringify({...fields,version:rule?.version})
  }):await apiFetch(`${url}?version=${rule!.version}`,{method:'DELETE'})
  if(res.ok) return
  // 代理返回的 HTML 错误页不应被原样显示在弹窗中。
  const {detail}=await res.json().catch(()=>({}))
  const reason=Array.isArray(detail)?detail.map(e=>e.msg).join('、'):detail
  // 冲突可能来自重名或并发编辑，不能直接覆盖服务器上的新版本。
  throw new Error(reason||'操作失败，请稍后重试。')
}
