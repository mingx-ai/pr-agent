// 服务端只返回密钥的存在标记，输入框永远从空值开始。
type PublicFields={app_id:string;bot_login:string;webhook_url:string;base_url:string;model:string}
export type Snapshot=PublicFields & {repositories:string[];version:number;
  has_private_key:boolean;has_webhook_secret:boolean;has_api_key:boolean}
export type Fields=PublicFields & {repositories:string;api_key?:string;private_key?:string;webhook_secret?:string}

// 仓库按行输入，忽略首尾空白和空行。密钥原样保留，空串表示沿用旧值。
export function writeFields({repositories,api_key,private_key,webhook_secret,...fields}:Fields,version:number) {
  return {...fields,version,repositories:repositories.split('\n').map(s=>s.trim()).filter(Boolean),
    ...(api_key&&{api_key}),...(private_key&&{private_key}),...(webhook_secret&&{webhook_secret})}
}

// 只在登录组件内使用此值。UTF-8 编码避免 btoa 遇到中文密码抛错。
export function authHeader(user:string,password:string) {
  return 'Basic '+btoa(String.fromCharCode(...new TextEncoder().encode(user+':'+password)))
}

// 不使用浏览器缓存的站点凭据，配置页退出后必须重新登录。
// 禁止跟随重定向，避免带有密钥的请求体被转发到其他地址。
export async function requestSettings<T>(auth:string,path='',body?:object):Promise<T> {
  const res=await fetch('/api/settings'+path,{
    method:path?'POST':body?'PUT':'GET',credentials:'omit',redirect:'error',cache:'no-store',
    headers:{Authorization:auth,'Content-Type':'application/json'},body:JSON.stringify(body)
  }).catch(()=>{throw new Error('无法连接配置服务，请检查网络。')})
  // 认证失效时，由页面卸载整个编辑器，连同未保存的明文一起清除。
  if(res.status===401) throw Object.assign(new Error('管理员账号或密码有误，请重新登录。'),{name:'Unauthorized'})
  const result=await res.json().catch(()=>null)
  // 代理错误页和校验结构可能携带原始输入，只显示后端提供的简短消息。
  if(!res.ok||!result) throw new Error(typeof result?.detail==='string'?result.detail:'配置服务暂不可用，请稍后重试。')
  return result
}
