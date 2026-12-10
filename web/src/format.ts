// 服务器统一返回北京时间。列表省略年份，详情保留年份方便追溯。
export const stamp=(iso:string)=>iso.slice(0,16).replace('T',' ')
// 提交值保留英文枚举，中文仅用于展示。
export const options=(dict:Record<string,string>)=>Object.entries(dict).map(([value,label])=>({value,label}))
