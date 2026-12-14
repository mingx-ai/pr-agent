import test from 'node:test'
import assert from 'node:assert/strict'
import {issueLocation, matches, unresolved} from '../src/model.ts'

test('同号的新增行和删除行能区分，访客位置未确认时不显示', () => {
  const row={path:'core.py',line:7}
  assert.equal(issueLocation(row),'core.py:7')
  assert.equal(issueLocation({...row,side:'LEFT'}),'core.py:7（删除行）')
  assert.equal(issueLocation(undefined),'')
})

// 待复核仍需跟进，已接受的风险不进入待办总数。
test('待处理口径与筛选一致', () => {
  assert.deepEqual(['open','pending','fixed','accepted','dismissed'].filter(unresolved), ['open','pending'])
})

test('搜索可按编号、作者或仓库定位，忽略大小写与首尾空格', () => {
  // 与列表展示一致，编号保留井号，也支持不完整的输入。
  assert.ok(matches(' #3 ', 'org/tools', '#32'))
  assert.ok(matches(' Ming', 'ming'))
  assert.equal(matches('admin', 'org/tools'), false)
})

// 误报和接受风险属于终态，既不能计为已修复，也不能从问题总数删除。
// 这里用多个 PR 的交错顺序，覆盖跨 PR 分组和无问题时的零值约定。
test('按 PR 独立计算发现总数、未解决和已修复', async () => {
  const {issueCounts}=await import('../src/model.ts')
  const counts=issueCounts([
    {pr_id:1,status:'pending'}, {pr_id:2,status:'fixed'},
    {pr_id:1,status:'dismissed'}, {pr_id:1,status:'accepted'}, {pr_id:1,status:'open'}
  ])
  // 首个 PR 的四个问题中，误报与接受风险都已归档，另外两个仍需跟进。
  assert.deepEqual(counts.get(1),{total:4,open:2,fixed:0})
  assert.deepEqual(counts.get(2),{total:1,open:0,fixed:1})
  assert.equal(counts.has(3),false)
})

// 发布标记只在首行有意义。保留评论中引用的原文和代码缩进。
// 不使用 HTML 解析器，避免破坏类型参数或用户编写的示例片段。
test('移除行评开头的去重标记，不改写正文', async () => {
  const {commentText}=await import('../src/model.ts')
  // 与发布端格式一致，提交哈希后紧跟平台内部问题 ID。
  // 两层缩进的代码应只移除发布时增加的外层缩进。
  const marker='<!-- mr-agent:'+'b'.repeat(40)+':42 -->'
  assert.equal(commentText(marker+'\n\n    注意边界\n        foo()'),'注意边界\n    foo()')
  assert.equal(commentText('示例\n'+marker),'示例\n'+marker)
  assert.equal(commentText('<!-- 真实评论 -->'),'<!-- 真实评论 -->')
})

test('问题正文代替根行评，其他回复按时间保留且不误删同名作者', async () => {
  const {issueThread}=await import('../src/model.ts')
  const row={issue_id:7,author:'reviewer',url:'',body:'ok',created_at:'2026-01-02'}
  const comments=[{...row,id:4},{...row,id:2},{...row,id:3,created_at:'2026-01-01'},{...row,id:1,issue_id:8}]
  const {root,replies}=issueThread(comments,{id:7,comment_id:2})
  assert.equal(root?.id,2)
  assert.deepEqual(replies.map(c=>c.id),[3,4])
  assert.deepEqual(issueThread([...comments,{...row,id:1}],{id:7,comment_id:2}).replies.map(c=>c.id),[3,1,4])
  assert.equal(issueThread(comments,{id:7}).replies.length,3)
  assert.deepEqual(comments.map(c=>c.id),[4,2,3,1])
})
