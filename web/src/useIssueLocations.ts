import {useEffect,useState} from 'react'
import {locationPaths,type IssueRow} from './model'
import {apiFetch} from './session'

// 只为当前可见的问题补位置。每个请求都要实时核验仓库公开性，限制同时访问 GitHub 的数量。
export function useIssueLocations(rows?:IssueRow[]) {
  const [locations,setLocations]=useState<Record<number,Pick<IssueRow,'path'|'line'|'side'>>>({})
  useEffect(()=>{
    setLocations({})
    if(!rows?.length) return
    const controller=new AbortController()
    const {signal}=controller
    const paths=locationPaths(rows)
    async function load(){
      while(!signal.aborted&&paths.length){
        try{
          const res=await apiFetch(paths.shift()!,{signal})
          if(!res.ok) continue
          const result=await res.json()
          if(!signal.aborted) setLocations(previous=>({...previous,...result}))
        }catch{/* 未确认公开时保留空位置，仍可在详情重试。 */}
      }
    }
    for(let i=0;i<3;i++) void load()
    return ()=>controller.abort()
  },[rows])
  return locations
}
