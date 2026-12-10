import {apiFetch} from './session.ts'
import {useEffect, useState} from 'react'
import {Alert, Button, Empty, Form, Input, Modal, Popconfirm, Skeleton, Switch, Typography} from 'antd'
import {ArrowsClockwise, PencilSimple, Plus, Trash} from '@phosphor-icons/react'
import {stamp} from './Details'
import {writeRule, type Rule, type RuleFields} from './ruleApi'
import './rules.css'

// 规则独立于仓库筛选和审查快照，只有进入本页才发起请求。
export function Rules({readOnly}:{readOnly:boolean}) {
  // 初始值和空数组分开，保证失败、加载和空列表的文案互斥。
  const [rows,setRows]=useState<Rule[]>()
  const [loading,setLoading]=useState(true)
  const [saving,setSaving]=useState(false)
  const [error,setError]=useState('')
  // undefined 表示弹窗关闭，null 表示新建，编辑时保存打开那一刻的版本。
  const [editing,setEditing]=useState<Rule|null>()
  // 弹窗提交和列表操作互斥，防止连点导致重复写入。
  const busy=loading||saving

  // 刷新期间保留旧列表，首次请求失败时避免显示“暂无规则”。
  // 读写操作串行，避免保存前的旧请求覆盖保存后的新快照。
  async function reload(){
    setLoading(true)
    setError('')
    try {
      // 手动刷新需要最新版本，用缓存副本编辑可能持续触发冲突。
      const res=await apiFetch('/api/rules',{cache:'no-store'})
      if(!res.ok) throw new Error()
      setRows(await res.json())
    } catch {
      setError('无法获取最新规则，请刷新后重试。')
    } finally {
      setLoading(false)
    }
  }
  useEffect(()=>{void reload()},[])

  // 仅在服务端确认后更新开关、关闭表单。失败时保留草稿供用户修正。
  // 保存成功后重新读取版本号，避免在客户端推算更新时间和排序。
  async function change(...args:Parameters<typeof writeRule>){
    setSaving(true)
    setError('')
    try {
      await writeRule(...args)
      setEditing(undefined)
      // 刷新失败只提示读取异常，避免用户误以为需要重复提交。
      await reload()
    } catch(e) {
      // 重名和并发修改都返回 409，具体解决方式由服务端文案区分。
      setError(e instanceof Error?e.message:'规则操作失败，请重试。')
    } finally {
      setSaving(false)
    }
  }
  // 统计只计入实际传给模型的条目，按 Unicode 码点计数，与后端一致。
  const active=rows?.filter(r=>r.enabled)??[]
  // 已停用的草稿不占额度，名称和正文共同占用 12,000 字符。
  const used=active.reduce((n,r)=>n+[...r.title].length+[...r.content].length,0)
  const alert=error&&<Alert showIcon type="error" message={error}/>
  return <section className="panel rules">
    <div className="heading">
      <div className="row">
        <h2>全局规则</h2>
        {/* 服务端返回前不展示虚假的零值。 */}
        {rows&&<small role="status">已启用 {active.length} / {rows.length} 条{!readOnly&&<> · {used.toLocaleString('zh-CN')} / 12,000 字符</>}</small>}
      </div>
      {/* 规则独立刷新，避免误将控制台数据刷新当成规则同步。 */}
      <div className="row">
        <Button aria-label="刷新规则" title="刷新规则" loading={loading} disabled={saving} onClick={reload} icon={<ArrowsClockwise size={18}/>}/>
        {!readOnly&&<Button type="primary" disabled={busy} onClick={()=>{setError('');setEditing(null)}} icon={<Plus size={17}/>}>新增规则</Button>}
      </div>
    </div>
    <p className="muted">仓库默认跟随已启用的全局规则，可在「代码仓库」单独选择规范。修改从下一次审查开始生效。历史审查结果保持不变。</p>
    {/* 错误跟随操作所在层，弹窗打开时读屏只会播报一次。 */}
    {editing===undefined&&alert}
    {!rows&&loading&&<Skeleton active/>}
    {rows?.length===0&&<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={readOnly?"暂无自定义规则":"暂无自定义规则，点击「新增规则」添加团队审查要求。"}/>}
    {/* 保持服务端顺序，启停后原行仍在同一位置。 */}
    {rows?.map(rule=>{
      const {id,title,content,enabled,version,updated_at}=rule
      const action=enabled?'停用':'启用'
      return <article className="rule-item" key={id}>
        <div className="rule-copy">
          <div className="row"><h3>{title}</h3><span className={'pill '+(enabled?'completed':'')}>{enabled?'已启用':'已停用'}</span></div>
          {/* 纯文本保留多行代码与缩进，长规则在列表内即可展开查看。 */}
          <Typography.Paragraph ellipsis={{rows:3,expandable:'collapsible',symbol:open=>open?'收起':'展开'}}>{content}</Typography.Paragraph>
          {/* 时间只供阅读，冲突检测使用版本号。 */}
          <small>版本 {version} · 更新于 {stamp(updated_at)}</small>
        </div>
        {!readOnly&&<div className="row rule-actions">
          {/* 启停影响所有仓库，确认前始终显示服务器返回的状态。 */}
          <Popconfirm title={action+'这条全局规则？'} okText={action} disabled={busy}
            onConfirm={()=>change(rule,{title,content,enabled:!enabled})}>
            <Switch checked={enabled} disabled={busy} aria-label={action+'规则 '+title}/>
          </Popconfirm>
          <Button disabled={busy} icon={<PencilSimple size={16}/>} onClick={()=>{setError('');setEditing(rule)}}>编辑</Button>
          {/* 删除时再确认目标名称，防止列表较长时选错行。 */}
          <Popconfirm title="删除规则？" description={<span className="rule-delete">「{title}」删除后无法恢复。</span>}
            okText="删除" okButtonProps={{danger:true}} disabled={busy} onConfirm={()=>change(rule)}>
            <Button type="text" danger disabled={busy} icon={<Trash size={18}/>} aria-label={'删除规则 '+title} title="删除"/>
          </Popconfirm>
        </div>}
      </article>
    })}
    {/* 销毁关闭的表单，切换条目时不沿用上一条规则的草稿和校验结果。 */}
    {/* 表单实例随弹窗创建。快速切换时也不能沿用上一条规则的初始值。 */}
    {editing!==undefined&&<Modal key={editing?.id??'create'} title={editing?'编辑规则 · 版本 '+editing.version:'新增规则'} open
      width={560} destroyOnHidden maskClosable={false} confirmLoading={saving} okText="保存规则"
      okButtonProps={{form:"rule-editor",htmlType:"submit"}} onCancel={()=>{if(!saving){setEditing(undefined);setError('')}}}>
      {/* 从表单白名单取值，排除 initialValues 中的只读元数据。 */}
      <Form<RuleFields> id="rule-editor" layout="vertical" preserve={false} initialValues={editing??{enabled:true}}
        onFinish={({title,content,enabled})=>change(editing??undefined,{title:title.trim(),content:content.trim(),enabled})}>
        {/* 拒绝纯空白输入，但保留规则内部的换行和缩进。 */}
        <Form.Item name="title" label="规则名称" rules={[{required:true,whitespace:true,message:'请输入规则名称'}]}>
          <Input maxLength={80} showCount placeholder="例如：日志脱敏"/>
        </Form.Item>
        {/* 多行内容独立滚动，避免长规则把保存按钮推到过远的位置。 */}
        <Form.Item name="content" label="审查要求" rules={[{required:true,whitespace:true,message:'请输入审查要求'}]}>
          <Input.TextArea maxLength={2000} showCount autoSize={{minRows:6,maxRows:12}}
            placeholder="例如：检查新增的日志语句。如果直接记录了手机号、访问令牌或密码，请指出具体位置并建议脱敏方式。"/>
        </Form.Item>
        {/* 新建时允许先保存为停用状态，方便团队分批上线。 */}
        <Form.Item name="enabled" label="启用规则" valuePropName="checked"><Switch/></Form.Item>
        {alert}
      </Form>
    </Modal>}
  </section>
}
