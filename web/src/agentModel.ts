// 阶段名和展示顺序都来自审查流程，批次数只衡量分析环节。
export const steps={preparing:'准备',fetching:'获取变更',analyzing:'代码分析',validating:'校验结果',publishing:'发布反馈'}

// 轮次编号标识并行任务，详情抽屉使用平台 PR 主键。
export type Job={
  id:number; pr_id:number; repo:string; number:number; title:string; head:string
  stage:keyof typeof steps|'deepening'; completed:number; total:number; files:string[]
  started_at:string; updated_at:string; rule_count:number
}
// 心跳由服务端判定是否超时，避免客户端时钟偏差导致误报。
export type Agent={
  online:boolean; heartbeat:string|null; demo:boolean; queued:number
  jobs:Job[]; latest_id:number|null
}

// 未收到首个快照前只显示连接状态。
// 接口不可达时无法据此判断审查进程是否在线。
export function agentState(data:Pick<Agent,'online'|'heartbeat'|'queued'> & {jobs:unknown[]}|undefined,failed:boolean) {
  if(failed) return '连接异常'
  if(!data) return '连接中'
  if(!data.online) return data.heartbeat?'心跳中断':'离线'
  if(data.jobs.length) return '审查中'
  return data.queued?'等待执行':'在线待命'
}

// 总览依赖轮次和排队数，批次明细由面板独立更新。
export function dashboardKey(data:Pick<Agent,'latest_id'|'queued'> & {jobs:{id:number}[]}) {
  // 排序只作用于新建的编号数组，避免改变面板中的任务顺序。
  const ids=data.jobs.map(job=>job.id).sort((a,b)=>a-b)
  return JSON.stringify([data.latest_id,data.queued,ids])
}

// 开始于前一天的审查也要保留完整耗时。
export function elapsed(start:string,end:number) {
  const seconds=Math.max(0,Math.floor((end-Date.parse(start))/1000))
  if(seconds<60) return seconds+' 秒'
  return Math.floor(seconds/60)+' 分 '+String(seconds%60).padStart(2,'0')+' 秒'
}
