import test from 'node:test'
import assert from 'node:assert/strict'
import {completion,ruleLabel,saveRepository,syncRepositories} from '../src/repositoryApi.ts'

// 零个样本与已经执行但全部失败具有不同含义。
test('完整审查率只包含产生结论的轮次，缺少样本时不显示百分比',()=>{
  assert.equal(completion({completed:0,partial:0,failed:0}),'—')
  // 部分完成计入分母，不能按一次完整成功处理。
  assert.equal(completion({completed:2,partial:1,failed:3}),'33.3%')
  assert.equal(completion({completed:0,partial:1,failed:0}),'0%')
})

// 规范按 ID 选取，显示名称相同也不会误用其他条目。
test('区分全局、仅内置和自选规范，停用或删除的规范不计入生效数',()=>{
  const rules=[{id:1,title:'日志脱敏',enabled:true},{id:2,title:'缓存',enabled:false}]
  assert.equal(ruleLabel(null,rules),'跟随全局 · 1 条')
  assert.equal(ruleLabel([],rules),'仅内置规范')
  // 选中的三条中，一条停用、一条已删除，只有第一条生效。
  assert.equal(ruleLabel([1,2,3],rules),'自选 · 1 / 3 条生效')
})

test('仓库开关只提交策略与版本，不泄漏统计字段，保留空数组和继承的区别',async t=>{
  // 模拟带统计信息的完整列表行，检查提交时有没有带上多余字段。
  const original={id:32,name:'demo/checkout',enabled:true,version:4,rule_ids:null,tokens:12345}
  const requests:object[]=[]
  // 拦截传输边界，保证同步测试无需网络或真实安装凭据。
  t.mock.method(globalThis,'fetch',async(url:string,init:RequestInit)=>{
    requests.push([url,init.method,init.body?JSON.parse(String(init.body)):null])
    return Response.json({message:'成功'})
  })
  // 仓库策略只包含自动审查开关和规范选择，模型由系统统一配置。
  await saveRepository({...original,enabled:false})
  await saveRepository({...original,rule_ids:[]})
  // 同步只需要发送动作，不得将列表行上传。
  await syncRepositories()
  assert.deepEqual(requests,[
    ['/api/repositories/32','PUT',{enabled:false,version:4,rule_ids:null}],
    ['/api/repositories/32','PUT',{enabled:true,version:4,rule_ids:[]}],
    ['/api/repositories/sync','POST',null],
  ])
})
