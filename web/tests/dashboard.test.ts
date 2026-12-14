import test from 'node:test'
import assert from 'node:assert/strict'
import * as model from '../src/model.ts'

test('目标分支改变但 SHA 未变时，旧轮不能重试',()=>{
  const current={state:'open',head:'abc',current_run_id:8} as const
  assert.equal(model.canRetry(current,{id:7,head:'abc',status:'failed'}),false)
  assert.equal(model.canRetry(current,{id:8,head:'abc',status:'failed'}),true)
  assert.equal(model.canRetry(current,{id:8,head:'abc',status:'completed'}),false)
  const partial={id:8,head:'abc',status:'partial' as const,incomplete_files:['large.py']}
  assert.equal(model.canRetry(current,partial),true)
  assert.equal(model.canRetry(current,{...partial,incomplete_files:[]}),false)
  assert.equal(model.canRetry(current,{...partial,id:7}),false)
  assert.equal(model.canRetry({...current,state:'closed'},{id:8,head:'abc',status:'failed'}),false)
})

test('位置仅请求所展示的问题，按仓库合并且不超出服务器单次限制',()=>{
  const rows=[{repo:'team/app',pr_id:3,id:9},{repo:'team/api',pr_id:4,id:2},{repo:'team/app',pr_id:2,id:1}]
  assert.deepEqual(model.locationPaths(rows),[
    '/api/pulls/3/issue-locations?ids=9,1','/api/pulls/4/issue-locations?ids=2'
  ])
  assert.deepEqual(model.locationPaths([]),[])
  const many=Array.from({length:101},(_,index)=>({...rows[0],id:index+1}))
  assert.equal(model.locationPaths(many)[1],'/api/pulls/3/issue-locations?ids=101')
})

test('未编辑时跟随最新状态，开始编辑后保留原版本，不能用轮询后的版本覆盖他人的处理',()=>{
  const issue={status:'open',updated_at:'first'} as const
  const draft=model.decision(issue,undefined,{status:'accepted'})
  const newer={status:'fixed',updated_at:'second'} as const
  assert.deepEqual(model.decision(newer),{status:'fixed',updated_at:'second',reason:''})
  assert.deepEqual(model.decision(newer,draft,{reason:'原因'}),{status:'accepted',updated_at:'first',reason:'原因'})
})
