import test from 'node:test'
import assert from 'node:assert/strict'
import {requestSettings,writeFields} from '../src/settingsApi.ts'

// 表单展示密钥的配置状态，但不能把状态当作密钥提交。
const values={app_id:'123',bot_login:'review[bot]',repositories:' org/one  \n\norg/two',
  webhook_url:'https://review.example.com/webhook',model:'example',base_url:'https://example.com/v1'}

test('保存和测试共用仓库拆分规则，空密钥保留，密钥内容不做转换',()=>{
  const data=writeFields({...values,api_key:'',webhook_secret:'',private_key:'abc\ndef'},7)
  assert.deepEqual(data,{...values,repositories:['org/one','org/two'],private_key:'abc\ndef',version:7})
  // 空白行不会形成一个空名称的仓库。
  assert.deepEqual(writeFields({...values,repositories:'  '},7).repositories,[])
})

test('登录只向同源会话接口提交密码，配置和其他管理请求使用 Cookie',async t=>{
  const {login,apiFetch,setAuthenticated}=await import('../src/session.ts')
  t.after(()=>setAuthenticated(false))
  const calls:[string,RequestInit][]=[]
  t.mock.method(globalThis,'fetch',async(url:string,init:RequestInit)=>{
    calls.push([url,init])
    return Response.json({ok:true})
  })
  await apiFetch('/api/dashboard')
  await login('admin','测试密码')
  await requestSettings('/sync',{version:7})
  await assert.rejects(apiFetch('https://other.example/api/dashboard'))
  assert.deepEqual(calls.map(([url,c])=>[url,c.method??'GET',c.body&&JSON.parse(String(c.body))]),[
    ['/api/dashboard','GET',undefined],
    ['/api/session','POST',{username:'admin',password:'测试密码'}],
    ['/api/settings/sync','POST',{version:7}]
  ])
  for(const [,options] of calls){
    const headers=new Headers(options.headers)
    assert.equal(headers.has('Authorization'),false)
    assert.equal(headers.get('X-Portal-Request'),'1')
    assert.equal(options.credentials,'same-origin')
    assert.equal(options.redirect,'error')
    assert.equal(options.cache,'no-store')
  }
  assert.deepEqual(calls.map(([,c])=>new Headers(c.headers).get('X-Portal-Session')),[null,null,'required'])
})

test('错误密码和代理异常不回显请求内容，也不切换管理员状态',async t=>{
  const {login,apiFetch}=await import('../src/session.ts')
  const mock=t.mock.method(globalThis,'fetch',async()=>new Response('sensitive',{status:401}))
  await assert.rejects(login('admin','wrong'),/密码/)
  mock.mock.mockImplementation(async()=>new Response('sensitive',{status:502}))
  await assert.rejects(requestSettings(),/配置服务/)
  await apiFetch('/api/dashboard')
  assert.equal(new Headers(mock.mock.calls.at(-1)!.arguments[1]?.headers).has('X-Portal-Session'),false)
})

test('恢复登录后，退出失败仍保留身份，直到服务端确认注销',async t=>{
  const {logout,setAuthenticated,apiFetch}=await import('../src/session.ts')
  const calls:[string,RequestInit][]=[]
  let reloads=0
  Object.assign(globalThis,{window:{location:{reload:()=>reloads++}}})
  t.after(()=>{Reflect.deleteProperty(globalThis,'window');setAuthenticated(false)})
  t.mock.method(globalThis,'fetch',async(url:string,options:RequestInit)=>{
    calls.push([url,options])
    return calls.length===1?new Response('',{status:503}):Response.json({ok:true})
  })
  setAuthenticated(true)
  await assert.rejects(logout())
  assert.equal(reloads,0)
  await apiFetch('/api/rules')
  assert.equal(new Headers(calls[1][1].headers).get('X-Portal-Session'),'required')
  await logout()
  assert.equal(calls[2][0],'/api/session')
  assert.equal(calls[2][1].method,'DELETE')
  assert.equal(reloads,1)
})

test('管理员会话失效时清除当前界面，访客收到 401 不反复刷新',async t=>{
  const {setAuthenticated,apiFetch}=await import('../src/session.ts')
  let reloads=0
  Object.assign(globalThis,{window:{location:{reload:()=>reloads++}}})
  t.after(()=>{Reflect.deleteProperty(globalThis,'window');setAuthenticated(false)})
  t.mock.method(globalThis,'fetch',async()=>new Response('',{status:401}))
  setAuthenticated(true)
  await apiFetch('/api/dashboard')
  await apiFetch('/api/dashboard')
  assert.equal(reloads,1)
})

test('其他标签页只接收登录和退出通知，重新从服务端加载身份',async t=>{
  const {watchSession,login,logout}=await import('../src/session.ts')
  let reloads=0
  Object.assign(globalThis,{window:{location:{reload:()=>reloads++}}})
  const other=new BroadcastChannel('portal-session')
  const stop=watchSession()
  t.after(()=>{stop?.();other.close();Reflect.deleteProperty(globalThis,'window')})
  t.mock.method(globalThis,'fetch',async()=>Response.json({ok:true}))
  const event=()=>new Promise(resolve=>{other.onmessage=e=>resolve(e.data)})
  const signedIn=event()
  await login('admin','测试口令')
  assert.equal(await signedIn,'login')
  const signedOut=event()
  await logout()
  assert.equal(await signedOut,'logout')
  assert.equal(reloads,1)
  const reloaded=new Promise<void>(resolve=>{window.location.reload=()=>resolve()})
  other.postMessage('login')
  await reloaded
})
