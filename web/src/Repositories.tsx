import {useEffect,useState} from 'react'
import {Alert,Button,Empty,Input,Modal,Pagination,Radio,Select,Skeleton,Switch,Tooltip} from 'antd'
import {ArrowsClockwise,GithubLogo,Info,MagnifyingGlass} from '@phosphor-icons/react'
import {stamp} from './Details'
import {matches} from './model'
import {completion,loadRepositories,ruleLabel,saveRepository,syncRepositories,
  type Inventory,type Repository} from './repositoryApi'
import './repositories.css'

const pageSize=12
// 保留历史仓库的统计和 PR 入口，但只有授权范围内的仓库才能修改配置。
const blocked=(r:Repository)=>!r.authorized?'已取消授权':!r.allowed?'系统配置已排除':''
// 统计实际能执行审查的仓库。被全局名单排除后可以保留原开关值。
const active=(r:Repository)=>!blocked(r)&&r.enabled
// Token 采用整数分组，避免按千或万取整后无法核对提供商用量。
const count=(value:number)=>value.toLocaleString('zh-CN')

// 仓库列表来自安装清单，不能从 PR 或 Webhook 历史反推。
// 同一份响应包含仓库策略、可用规则和审查结果，首个 PR 之前也可配置。
// PR 与问题详情借助父组件切换，复用已有的仓库筛选与详情抽屉。
export function Repositories({demo,readOnly,open}:{demo:boolean;readOnly:boolean;open:(name:string,issues?:boolean)=>void}) {
  // undefined 表示首次加载中或读取失败，空列表表示已成功读取。
  const [data,setData]=useState<Inventory>()
  const [query,setQuery]=useState('')
  const [page,setPage]=useState(1)
  // 同步与本地刷新分开指示，防止重复请求远端。
  const [busy,setBusy]=useState<'load'|'sync'|'save'|undefined>('load')
  const [error,setError]=useState('')
  // 成功提示与失败信息分开存放，写入成功后即使刷新失败也保留结果。
  const [notice,setNotice]=useState('')
  // 弹窗保留打开时的版本。选择特定规则时先允许未选状态，保存前必须完成选择。
  const [edit,setEdit]=useState<Repository>()
  const [custom,setCustom]=useState(false)

  // 读写串行执行。保存或同步成功后以服务端返回的最新策略和指标为准。
  async function update(action:'load'|'sync'|'save',row?:Repository) {
    setBusy(action)
    setError('')
    setNotice('')
    try {
      // 行内开关和弹窗保存共用一个版本校验接口。
      if(action!=='load') {
        const result=action==='sync'?await syncRepositories():await saveRepository(row!)
        setNotice(result.message)
        // 失败时保留草稿；仅在服务端确认保存之后关闭弹窗。
        setEdit(undefined)
      }
      // 写入成功后的读取失败需要单独提示，避免用户重复同步或反向切换开关。
      setData(await loadRepositories().catch(()=>{throw new Error('读取仓库列表失败，请刷新重试。')}))
    } catch(e) {
      setError(e instanceof Error?e.message:'仓库操作失败，请重试。')
    } finally {
      setBusy(undefined)
    }
  }
  // 进入页面只读取本地清单，不因反复切换导航向 GitHub 发请求。
  useEffect(()=>{void update('load')},[])
  // 分页和搜索只影响列表，已开启数与同步状态始终反映整个安装范围。
  const items=data?.items??[]
  const rows=items.filter(r=>matches(query,r.name))
  // 搜索结果数量变化时限制当前页，防止最后一页变空。
  const current=Math.min(page,Math.max(1,Math.ceil(rows.length/pageSize)))
  // 弹窗开启时错误在表单末尾显示，避免被遮罩挡住。
  const alert=error&&<Alert showIcon type="error" message={error}/>
  const rules=data?.rules??[]
  // 已停用或删除的绑定仍可取消，但不能再新增。切换自动审查不应丢失这些绑定。
  // 删除的规则只剩主键，不能误显示为未配置。
  const choices=rules.filter(r=>r.enabled).map(r=>({value:r.id,label:r.title}))
  // 无效 ID 只在当前草稿仍保留它时出现在选项中。
  for(const id of edit?.rule_ids??[]) {
    const rule=rules.find(r=>r.id===id)
    if(!rule?.enabled) choices.push({value:id,label:rule?rule.title+'（已停用）':'已删除规则 #'+id})
  }
  return <section className="panel repositories">
    <div className="heading">
      <div>
        <h2>GitHub 仓库{data&&<small>共 {items.length} 个 · 已开启 {items.filter(active).length} 个</small>}</h2>
        <p className="muted">{demo?'演示模式仅模拟同步':'每 15 分钟自动同步，新仓库默认关闭审查'}
          {data?.synced_at?' · 上次同步 '+stamp(data.synced_at):' · 尚未同步'}</p>
      </div>
      {/* 分离刷新统计和远端同步，避免意外消耗 GitHub API 配额。 */}
      <div className="row">
        <Button icon={<ArrowsClockwise size={18}/>} aria-label="刷新仓库统计" title="刷新仓库统计"
          loading={busy==='load'} disabled={!!busy} onClick={()=>update('load')}/>
        <Button type="primary" icon={<GithubLogo size={18}/>} loading={busy==='sync'}
          disabled={readOnly||!!busy} onClick={()=>update('sync')}>从 GitHub 同步</Button>
      </div>
    </div>
    {/* 同步失败时保留上次成功的仓库列表及质量统计。 */}
    {!edit&&alert}
    {notice&&<Alert showIcon type="success" message={notice}/>}
    {data?.error&&data.error!==error&&<Alert showIcon type="warning" message={data.error}/>}
    {!data&&busy&&<Skeleton active/>}
    {data&&<>
      {/* 搜索条件变更后从首页展示，保留各仓库累计口径。 */}
      <div className="filters">
        <Input allowClear prefix={<MagnifyingGlass size={17}/>} aria-label="搜索仓库名称" placeholder="搜索仓库名称"
          value={query} onChange={e=>{setQuery(e.target.value);setPage(1)}}/>
        <span className="muted">累计统计 · 点击仓库名查看 PR</span>
      </div>
      {/* 窄屏下通过同一组数据生成带标签的分组，避免左右滚动寻找配置按钮。 */}
      <div className="repo-grid repo-head">
        <span>仓库 / 审查量</span><span>自动审查</span><span>审查规范</span>
        {/* 完整审查率仅反映任务执行结果，问题误报和修复数量单列。 */}
        <Tooltip title="完整完成轮次 ÷（完整完成 + 部分完成 + 失败）。排队、执行中和过期轮次不计入。">
          <span tabIndex={0}>完整审查率 <Info size={15}/></span>
        </Tooltip>
        <span>问题处理</span>
        <Tooltip title="所有审查轮次记录的 Token 总量，未返回用量的请求不计入。">
          <span tabIndex={0}>Token 消耗 <Info size={15}/></span>
        </Tooltip>
        <span>操作</span>
      </div>
      {!rows.length&&<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={items.length?'未找到匹配的仓库':'请先在系统配置中设置 GitHub App，授权仓库后同步。'}/>}
      {/* 后端返回完整列表，分页在搜索之后执行。 */}
      {rows.slice((current-1)*pageSize,current*pageSize).map(r=><article key={r.id} className="repo-grid">
        <div className="repo-name">
          <button className="link" onClick={()=>open(r.name)}>{r.name}</button>
          <small>{count(r.prs)} 个 PR · {count(r.runs)} 轮审查</small>
        </div>
        {/* 已撤权和主动关闭都会阻止新任务，需明确区分原因。 */}
        <div className="repo-state">
          <Switch aria-label={r.name+' 自动审查'} checked={active(r)} disabled={readOnly||!!busy||!!blocked(r)}
            onChange={enabled=>update('save',{...r,enabled})}/>
          <small>{blocked(r)||(r.enabled?'已开启':'已关闭')}</small>
        </div>
        <div className="repo-policy">{ruleLabel(r.rule_ids,rules)}</div>
        <div>
          <b>{completion(r)}</b><span className="repo-caption"> 完整审查率</span>
          <small>{r.partial} 部分完成 · {r.failed} 失败</small>
        </div>
        {/* 总数还包括已接受风险的项，各子项之间可能重叠。 */}
        <div className="repo-issues">
          <button className="text-button" title={r.name+' · 查看全部问题'} onClick={()=>open(r.name,true)}>
            {r.issues} 个问题 · <span className={r.unresolved?'warn':''}>{r.unresolved} 未解决</span>
          </button>
          <small>{r.fixed} 修复 · {r.dismissed} 误报 · {r.risks} 未解决安全风险</small>
        </div>
        <div><b>{count(r.tokens)}</b><span className="repo-caption"> Token</span></div>
        <Button className="repo-config" title={r.name+' · 仓库配置'} disabled={readOnly||!!busy||!!blocked(r)} onClick={()=>{
          setEdit(r);setCustom(!!r.rule_ids?.length);setError('');setNotice('')
        }}>配置</Button>
      </article>)}
      <Pagination hideOnSinglePage showSizeChanger={false} current={current} pageSize={pageSize} total={rows.length} onChange={setPage}/>
    </>}
    {/* 弹窗使用本地草稿，取消和请求失败均不影响列表中已生效的配置。 */}
    {edit&&<Modal open title={'仓库配置 · '+edit.name} okText="保存配置" confirmLoading={busy==='save'}
      okButtonProps={{disabled:custom&&!edit.rule_ids?.length}} maskClosable={false}
      onCancel={()=>{if(!busy){setEdit(undefined);setError('')}}} onOk={()=>update('save',edit)}>
      <div className="repo-editor">
        <div className="row"><Switch disabled={!!busy} checked={edit.enabled} aria-label="自动审查" onChange={enabled=>setEdit({...edit,enabled})}/>自动审查</div>
        <strong>审查规范</strong>
        {/* 全局继承不复制规则 ID，以便新增规范自动生效。 */}
        <Radio.Group disabled={!!busy} aria-label="审查规范" value={custom?'custom':edit.rule_ids===null?'global':'builtin'} onChange={e=>{
          setCustom(e.target.value==='custom')
          setEdit({...edit,rule_ids:e.target.value==='global'?null:[]})
        }}>
          <Radio value="global">跟随全局</Radio><Radio value="custom">自选规范</Radio><Radio value="builtin">仅内置规范</Radio>
        </Radio.Group>
        {/* 仅以主键绑定，规则改名后不需要修改仓库策略。 */}
        {custom&&<Select disabled={!!busy} mode="multiple" aria-label="选择审查规范" placeholder="至少选择一条规范" optionFilterProp="label"
          options={choices} value={edit.rule_ids??[]} onChange={rule_ids=>setEdit({...edit,rule_ids})}/>}
        <p className="muted">全局已启用 {rules.filter(r=>r.enabled).length} 条规范。已停用或删除的规范不会参与审查。</p>
        {alert}
      </div>
    </Modal>}
  </section>
}
