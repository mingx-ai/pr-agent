import test from 'node:test'
import assert from 'node:assert/strict'
import {agentState, dashboardKey, elapsed} from '../src/agentModel.ts'

// 接口故障时，缓存中的任务不能继续显示为实时审查。
const idle={online:true,heartbeat:'2026-05-01T12:00:00+08:00',queued:0,jobs:[],latest_id:3}
const busy={...idle,jobs:[{id:5},{id:4}],queued:2}
test('按连接、心跳、任务和队列的优先级显示状态',()=>{
  // 首次请求尚未返回，不能误报离线。
  assert.equal(agentState(undefined,false),'连接中')
  assert.equal(agentState(idle,false),'在线待命')
  assert.equal(agentState({...idle,queued:1},false),'等待执行')
  // 有并发任务时，排队数量不应掩盖正在执行的任务。
  assert.equal(agentState(busy,false),'审查中')
  // 从未上报心跳和曾经在线需要不同的运维提示。
  assert.equal(agentState({...busy,online:false,heartbeat:null},false),'离线')
  assert.equal(agentState({...busy,online:false},false),'心跳中断')
  assert.equal(agentState(busy,true),'连接异常')
})

test('只在轮次或队列发生变化时刷新概览',()=>{
  // 顺序、批次及时间变化都不影响主表。
  const next={...busy,heartbeat:'12:00:03',jobs:[{id:4,completed:1},{id:5,completed:2}]}
  assert.equal(dashboardKey(busy),dashboardKey(next))
  // 一个任务结束时即需刷新，即使另一个仍在运行。
  assert.notEqual(dashboardKey(busy),dashboardKey({...busy,jobs:[{id:4}]}))
  assert.notEqual(dashboardKey(busy),dashboardKey({...busy,queued:3}))
  // 两次轮询之间完成的短任务不会出现在进行中列表。
  assert.notEqual(dashboardKey(idle),dashboardKey({...idle,latest_id:4}))
})

test('跨日耗时保留分钟和秒，浏览器时钟落后时不显示负值',()=>{
  // 显式携带时区，避免测试受运行机器所在地区影响。
  const start='2026-05-01T23:59:58+08:00'
  assert.equal(elapsed(start,Date.parse('2026-05-02T00:01:01+08:00')),'1 分 03 秒')
  assert.equal(elapsed(start,Date.parse(start)-500),'0 秒')
})
