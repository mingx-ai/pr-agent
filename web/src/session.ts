// 登录凭证仅在 HttpOnly Cookie 中。页面只记录是否要求服务端按管理员身份响应。
let authenticated=false
export function setAuthenticated(value:boolean) {
  authenticated=value
}

// 其他标签页也要卸载旧的详情和表单，重新向服务端确认当前身份。
let channel:BroadcastChannel|undefined
export function watchSession() {
  if(typeof BroadcastChannel==='undefined') return
  channel=new BroadcastChannel('portal-session')
  channel.onmessage=()=>window.location.reload()
  return ()=>{channel?.close();channel=undefined}
}

export async function apiFetch(path:string,init:RequestInit={}) {
  if(!path.startsWith('/api/')) throw new Error('无效的管理接口')
  const required=authenticated&&path!=='/api/session'
  const headers=new Headers(init.headers)
  headers.set('X-Portal-Request','1')
  if(required) headers.set('X-Portal-Session','required')
  const response=await fetch(path,{...init,headers,credentials:'same-origin',redirect:'error',cache:'no-store'})
  if(required&&authenticated&&response.status===401) {
    setAuthenticated(false)
    window.location.reload()
  }
  return response
}

export async function login(username:string,password:string) {
  const res=await apiFetch('/api/session',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({username,password})}).catch(()=>{throw new Error('无法连接登录服务，请检查网络。')})
  if(res.status===401) throw new Error('管理员账号或密码有误，请重新登录。')
  if(!res.ok||!(await res.json().catch(()=>null))?.ok) throw new Error('登录服务暂不可用，请稍后重试。')
  setAuthenticated(true)
  channel?.postMessage('login')
}

export async function logout() {
  const res=await apiFetch('/api/session',{method:'DELETE'})
  if(!res.ok||!(await res.json().catch(()=>null))?.ok) throw new Error('退出登录失败，请重试。')
  setAuthenticated(false)
  channel?.postMessage('logout')
  window.location.reload()
}
