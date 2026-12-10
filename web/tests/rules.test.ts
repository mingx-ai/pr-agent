import test from 'node:test'
import assert from 'node:assert/strict'
import {writeRule} from '../src/ruleApi.ts'

// 模拟从列表中取出的旧快照，服务端只接受可编辑字段和对应的版本号。
const rule={id:17,title:'日志',content:'不要输出令牌',enabled:true,version:3,updated_at:'2026-01-01'}
// 只改变启用状态，确保正文和标题原样保留。
const fields={title:rule.title,content:rule.content,enabled:false}

test('创建、停用和删除各自携带正确的版本信息', async t=>{
  // 记录实际序列化后的请求，防止更新时误发只读字段。
  const calls:unknown[]=[]
  t.mock.method(globalThis,'fetch',async (url:string,init:RequestInit)=>{
    calls.push([url,init.method,init.body&&JSON.parse(String(init.body))])
    return Response.json({ok:true})
  })
  // 第一条请求按新建发送，不应携带版本号。
  await writeRule(undefined,fields)
  await writeRule(rule,fields)
  // 删除也必须校验用户在确认框里看到的那一版。
  await writeRule(rule)
  assert.deepEqual(calls,[
    ['/api/rules','POST',fields],
    ['/api/rules/17','PUT',{...fields,version:3}],
    ['/api/rules/17?version=3','DELETE',undefined]
  ])
})

test('冲突提示刷新，字段校验错误显示具体原因',async t=>{
  // FastAPI 的业务错误和字段错误使用两种不同的 detail 结构。
  const mock=t.mock.method(globalThis,'fetch',async ()=>Response.json({detail:'规则已被修改，请刷新后重试'},{status:409}))
  await assert.rejects(writeRule(rule,fields),/规则已被修改，请刷新后重试$/)
  // 发生冲突后不能自动重试写入，否则会覆盖其他人的修改。
  assert.equal(mock.mock.callCount(),1)
  // 同样是 409，重名时刷新无助于解决问题，应直接提示改名。
  mock.mock.mockImplementation(async ()=>Response.json({detail:'规则标题已存在'},{status:409}))
  await assert.rejects(writeRule(undefined,fields),/规则标题已存在$/)
  mock.mock.mockImplementation(async ()=>Response.json({detail:[{msg:'标题不能为空'}]},{status:422}))
  await assert.rejects(writeRule(rule,fields),/标题不能为空/)
})
