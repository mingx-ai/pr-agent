import {useState} from 'react'
import {CheckCircle, GitPullRequest, Scan, WarningCircle, ShieldWarning, Bug} from '@phosphor-icons/react'
import {Segmented, Tooltip} from 'antd'
import {activity, daily, levels, unresolved, type Dashboard, type Issue, type Severity} from './model'

// 环图和图例共用等级色，顺序固定为严重到低危。
const colors = {critical:'#ed536b', high:'#ff944d', medium:'#f5c44d', low:'#62a2fa'}
const severities = Object.keys(levels) as Severity[]

/**
 * 横轴为连续自然日，纵轴为绝对次数，审查和新增问题分别计数。
 * 区间选择仅控制趋势图，顶部今日指标和风险分布维持原有含义。
 * 采用百分比坐标，避免屏幕尺寸变化时读取 DOM 并重新计算布局。
 */
function Trend({data}:{data:Dashboard}) {
  const [count,setCount] = useState(7)
  const days = activity(data.today,count,data.runs,data.issues)
  // 两条折线共享整数刻度，只有少量记录时也不会显示半次审查。
  const step = Math.ceil(Math.max(1,...days.flatMap(d => [d.runs,d.issues])) / 4)
  // 横轴两端分别是首日与今日，因此 n 个点之间只有 n-1 段。
  const x = (i:number) => 100*i/(count-1)
  // SVG 的原点在左上，数值越大，点相对顶部的偏移越小。
  const y = (n:number) => 100-25*n/step
  // 等距选择七个带标签的日期。首尾始终保留，不改变实际数据点的位置。
  const ticks=Array.from({length:7},(_,j)=>Math.round(j*(count-1)/6))
  return <section className="panel chart-panel">
    <div className="heading"><h2>审查趋势</h2>
      <Segmented aria-label="趋势范围" options={[7,14,30].map(value=>({value,label:value+' 天'}))}
        value={count} onChange={setCount}/>
    </div>
    <div className="legend"><span><i className="blue"/>审查次数</span><span><i className="teal"/>新增问题</span></div>
    <div className="plot">
      {[0,1,2,3,4].map(n=><div key={n} className="gridline" style={{bottom:n*25+'%'}}><span>{n*step}</span></div>)}
      {/* 只缩放坐标，保持线宽和文字大小不受容器宽度影响。 */}
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        {(['runs','issues'] as const).map(key=>{
          // 使用直线连接日汇总，避免平滑插值产生负数或凭空增加峰值。
          const points=days.map((d,i)=>x(i)+','+y(d[key])).join(' ')
          const color=key==='runs'?'#446bff':'#13b6a2'
          return <g key={key}>
            <defs><linearGradient id={key} x2="0" y2="100%">
              <stop stopColor={color} stopOpacity=".17"/><stop offset="1" stopColor={color} stopOpacity=".01"/>
            </linearGradient></defs>
            {/* 填充区域需要闭合到基线，折线只描绘原始点，避免显示两侧竖边。 */}
            <polygon points={'0,100 '+points+' 100,100'} fill={'url(#'+key+')'}/>
            <polyline points={points} vectorEffect="non-scaling-stroke" fill="none" stroke={color} strokeWidth="2.5" strokeLinejoin="round"/>
          </g>
        })}
      </svg>
      {/* 每日数据也可由键盘访问，较长区间只隐藏部分日期标签。 */}
      {days.map((d,i)=>{
        // 两组数据重合时仍可通过同一个提示框读到各自数值。
        const label = d.date+' 审查 '+d.runs+' 次，新增问题 '+d.issues+' 个'
        return <Tooltip trigger={['hover','focus','click']} title={label} key={d.date}>
          <div className="day" tabIndex={0} aria-label={label} style={{left:x(i)+'%',width:100/(count-1)+'%'}}>
            <i className="blue" style={{top:y(d.runs)+'%'}}/><i className="teal" style={{top:y(d.issues)+'%'}}/>
            {ticks.includes(i) &&
              <span>{d.date.slice(5).replace('-','/')}</span>}
          </div>
        </Tooltip>
      })}
    </div>
  </section>
}

/**
 * 风险分布包含所有未解决问题；安全类只是其中一种问题类型。
 * 使用累计百分比绘制相邻扇区，不对图形边界取整。
 * 图例保留零值，便于切换仓库时逐项对照。
 */
function Risks({issues,show}:{issues:Issue[];show:(s:Severity)=>void}) {
  // 按未处理问题计算扇区，零数据时显示灰环，避免 0/0。
  let offset=0
  const slices=severities.map(level=>{
    const n=issues.filter(issue=>issue.severity===level).length
    // 当前扇区的起点必须与前一个终点相同，避免色块间的空白。
    const start=offset
    offset+=100*n/(issues.length||1)
    return {level,n,stop:colors[level]+' '+start+'% '+offset+'%'}
  })
  return <section className="panel chart-panel">
    <div className="heading"><h2>风险分布</h2><span className="muted">未解决问题</span></div>
    <div className="risks">
      <div className="ring" style={{background:issues.length?'conic-gradient('+slices.map(s=>s.stop).join(',')+')':'#edf1f6'}}>
        <div><strong>{issues.length}</strong>未解决</div>
      </div>
      {/* 按数量计算展示比例，点击图例直接列出参与统计的问题。 */}
      <div className="slices">{slices.map(({level,n})=>
        <button key={level} onClick={()=>show(level)}><i style={{background:colors[level]}}/>
          {levels[level]}<b>{n}</b><span>{Math.round(100*n/(issues.length||1))}%</span></button>)}</div>
    </div>
  </section>
}

// 下钻使用结构化筛选项，不从中文标题反推查询条件。
export type Filter = {status?:string; severity?:Severity; type?:string; today?:boolean}
/**
 * 输入数据已由上层按仓库限制范围，页面内不再维护独立的仓库选择。
 * 今日按服务器日期划分；历史累计与趋势区间相互独立。
 * 统计和下钻共享状态定义，确保点击后的结果条数与卡片一致。
 */
export function Overview({data,toIssues}:{data:Dashboard;toIssues:(f:Filter)=>void}) {
  const open=data.issues.filter(i=>unresolved(i.status))
  const fixed=data.issues.filter(i=>i.status==='fixed')
  const stats=daily(data.today,data.runs,data.issues)
  // 当日审查按 PR 去重；待处理与风险为存量，不能用新增数替代。
  const metrics=[
    {title:'今日审查 PR',n:stats.prs,icon:GitPullRequest,note:'按 PR 去重'},
    {title:'今日执行轮次',n:stats.runs,icon:Scan,note:'含重复推送'},
    // 当天已修复的新增问题仍需计入，故此处不附加状态筛选。
    {title:'今日新增问题',n:stats.added,icon:Bug,note:'按发现时间',action:()=>toIssues({today:true})},
    {title:'待处理总数',n:open.length,icon:WarningCircle,note:'含待复核',action:()=>toIssues({status:'active'})},
    // 安全风险按类型筛选，不能将其他类型的高危问题一并计入。
    {title:'疑似安全风险',n:stats.risks,icon:ShieldWarning,note:'未解决',action:()=>toIssues({status:'active',type:'security'})},
    // 忽略或接受不代表修复，不计入修复数。
    {title:'已修复问题',n:fixed.length,icon:CheckCircle,note:'累计',action:()=>toIssues({status:'fixed'})}
  ]
  return <>
    <div className="metrics">{metrics.map(({title,n,icon:Icon,note,action})=>{
      // 仅可下钻的指标提供按钮和键盘焦点。
      const Tag=action?'button':'div'
      return <Tag className="panel metric" key={title} title={note} onClick={action}>
        <span className="symbol"><Icon size={23} weight="duotone"/></span>{title}
        <strong>{n.toLocaleString()}</strong>
      </Tag>
    })}</div>
    <div className="charts"><Trend data={data}/><Risks issues={open} show={severity=>toIssues({status:'active',severity})}/></div>
  </>
}
