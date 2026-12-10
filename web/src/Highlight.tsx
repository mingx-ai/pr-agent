import {common, createLowlight} from 'lowlight'
import type {RootContent} from 'hast'
import type {ReactNode} from 'react'

const syntax=createLowlight(common)
syntax.registerAlias({typescript:['tsx'],javascript:['jsx']})

// 只映射高亮节点的样式与文本，不把仓库源码作为 HTML 插入页面。
function render(nodes:RootContent[]):ReactNode {
  return nodes.map((node,i)=>node.type==='text'?node.value:node.type==='element'?
    <span key={i} className={Array.isArray(node.properties.className)?node.properties.className.join(' '):undefined}>{render(node.children)}</span>:null)
}

export default function Highlight({path,text}:{path:string;text:string}) {
  const language=path.split('.').pop()!.toLowerCase()
  if(text.length>2000||!syntax.registered(language)) return text
  return render(syntax.highlight(language,text).children)
}
