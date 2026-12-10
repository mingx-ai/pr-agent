import test from 'node:test'
import assert from 'node:assert/strict'
import {authHeader,requestSettings,writeFields} from '../src/settingsApi.ts'

// 表单展示密钥的配置状态，但不能把状态当作密钥提交。
const values={app_id:'123',bot_login:'review[bot]',repositories:' org/one  \n\norg/two',
  webhook_url:'https://review.example.com/webhook',model:'example',base_url:'https://example.com/v1'}

test('保存和测试共用仓库拆分规则，空密钥保留，密钥内容不做转换',()=>{
  const data=writeFields({...values,api_key:'',webhook_secret:'',private_key:'abc\ndef'},7)
  assert.deepEqual(data,{...values,repositories:['org/one','org/two'],private_key:'abc\ndef',version:7})
  // 空白行不会形成一个空名称的仓库。
  assert.deepEqual(writeFields({...values,repositories:'  '},7).repositories,[])
})

test('配置请求显式携带管理员凭据，禁用缓存及重定向',async t=>{
  const auth=authHeader('admin','pass')
  t.mock.method(globalThis,'fetch',async(url:string,init:RequestInit)=>{
    assert.equal(url,'/api/settings/sync')
    assert.equal(init.method,'POST')
    assert.equal(new Headers(init.headers).get('Authorization'),'Basic YWRtaW46cGFzcw==')
    assert.equal(init.credentials,'omit')
    assert.equal(init.redirect,'error')
    assert.equal(init.cache,'no-store')
    // 同步只接受已保存的版本，不能带入当前输入框里的密钥。
    assert.deepEqual(JSON.parse(String(init.body)),{version:7})
    return Response.json({message:'同步成功'})
  })
  assert.deepEqual(await requestSettings(auth,'/sync',{version:7}),{message:'同步成功'})
})

test('认证失败要求重新登录，代理错误页不进入提示文案',async t=>{
  const mock=t.mock.method(globalThis,'fetch',async()=>new Response('sensitive',{status:401}))
  await assert.rejects(requestSettings('wrong'),{name:'Unauthorized'})
  // 代理在服务不可用时可能直接返回 HTML。
  mock.mock.mockImplementation(async()=>new Response('sensitive',{status:502}))
  await assert.rejects(requestSettings('token'),/配置服务/)
})

test('管理登录只向同源 API 发送内存凭据，退出后不再携带',async t=>{
  const {setAuthorization,apiFetch}=await import('../src/session.ts')
  const calls:RequestInit[]=[]
  t.mock.method(globalThis,'fetch',async(_:string,options:RequestInit)=>{
    calls.push(options)
    return Response.json({})
  })
  // 访客未登录，应用不能自行构造认证头。
  await apiFetch('/api/dashboard')
  const auth=authHeader('admin','secret')
  setAuthorization(auth)
  await apiFetch('/api/issues/3/status',{method:'POST',headers:{'Content-Type':'application/json'}})
  await assert.rejects(apiFetch('https://other.example/api/dashboard'))
  setAuthorization()
  await apiFetch('/api/dashboard')
  assert.deepEqual(calls.map(c=>new Headers(c.headers).get('Authorization')),[null,auth,null])
  assert.equal(calls[1].redirect,'error')
  assert.equal(new Headers(calls[1].headers).get('Content-Type'),'application/json')
})
