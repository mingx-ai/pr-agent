// 认证仅存在于当前标签页的内存中，不写入 URL、Cookie 或本地存储。
let authorization:string|undefined
export function setAuthorization(value?:string) {
  authorization=value
}

// 退出时同时卸载已打开的详情抽屉和表单，旧请求不能恢复管理员数据。
export function logout() {
  setAuthorization()
  window.location.reload()
}

export async function apiFetch(path:string,init:RequestInit={}) {
  // 管理身份只用于本站固定的 API 前缀，禁止重定向到其他主机。
  if(!path.startsWith('/api/')) throw new Error('无效的管理接口')
  const auth=authorization
  const headers=new Headers(init.headers)
  if(auth) headers.set('Authorization',auth)
  // 未开放访客访问的独立部署继续使用原有的浏览器 Basic 认证。
  const response=await fetch(path,{...init,headers,redirect:'error',cache:'no-store'})
  if(auth&&auth===authorization&&response.status===401) logout()
  return response
}
