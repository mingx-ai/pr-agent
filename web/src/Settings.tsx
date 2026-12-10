import {logout} from './session'
import {useRef,useState} from 'react'
import {Alert,Button,Form,Input,Popconfirm,type FormInstance} from 'antd'
import {GithubLogo,LockKey,PlugsConnected,Robot,WebhooksLogo} from '@phosphor-icons/react'
import {authHeader,requestSettings,writeFields,type Fields,type Snapshot} from './settingsApi'
import './settings.css'

// 保存、登录和各连接测试共享忙碌状态，反馈按所属区域显示。
type Action='login'|'github'|'webhook'|'model'|'sync'|'save'
// 只有首次配置需要输入密钥。已保存的密钥不会进入表单初始值。
const hint=(saved:boolean)=>saved?'已配置，留空保留原值':'尚未配置'

// 登录后跨页面保留已脱敏的配置快照，输入框中尚未提交的凭据仍只属于此表单。
export type Session={auth:string;data:Snapshot}
export function Settings({demo,session,setSession}:{demo:boolean;session?:Session;setSession:(s:Session)=>void}) {
  const [busy,setBusy]=useState<Action>()
  const [feedback,setFeedback]=useState<{action:Action;text:string;error?:boolean}>()
  // 任意未保存的编辑都会暂时禁用外部同步。
  const [dirty,setDirty]=useState(false)
  // 通过 ref 读取当前控件，避免将输入的密钥再复制到组件状态。
  const form=useRef<FormInstance<Fields>>(null)
  // 请求串行执行，避免旧的连接测试结果覆盖新配置的反馈。
  async function run(action:Action,auth=session!.auth) {
    // 测试开始后先撤下历史结果，网络耗时时不显示旧状态。
    setBusy(action)
    setFeedback(undefined)
    try {
      if(action==='login'||action==='save') {
        // 登录时只读取配置，不发送浏览器自动填充的其他字段。
        const body=action==='save'?writeFields(form.current!.getFieldsValue(),session!.data.version):undefined
        const data=await requestSettings<Snapshot>(auth,'',body)
        // 服务端可能会标准化输入，下一次编辑以返回的快照为准。
        setSession({auth,data})
        setDirty(false)
        if(action==='save') setFeedback({action,text:'已保存配置。修改 Webhook 后，请同步到 GitHub。'})
      } else {
        // 测试读取当前输入，外部写入则只使用服务器已保存的指定版本。
        // 版本取自登录或上次成功保存，不能用当前时间代替。
        const version=session!.data.version
        const sync=action==='sync'
        const result=await requestSettings<{message:string}>(auth,sync?'/sync':'/test/'+action,
          sync?{version}:writeFields(form.current!.getFieldsValue(),version))
        setFeedback({action,text:result.message})
      }
    } catch(e) {
      const err=e as Error
      if(err.name==='Unauthorized') {
        // 管理员修改密码后，下一次请求会回到登录页。
        if(session) logout()
        action='login'
      }
      setFeedback({action,text:err.message,error:true})
    } finally {
      setBusy(undefined)
    }
  }
  // 就近展示结果，尤其是手机上测试时无需滚回页首。
  function result(action:Action) {
    return feedback?.action===action&&<Alert showIcon role="status" type={feedback.error?'error':'success'} message={feedback.text}/>
  }
  // 账号固定为已有的管理员账号，浏览器可使用当前密码自动填充。
  if(!session) return <section className="panel settings-login">
    <h2 className="row"><LockKey size={23}/>管理员登录</h2>
    <p className="muted">登录后可管理系统配置、仓库和审查任务。刷新页面或退出后需重新登录。</p>
    {/* 演示提示来自后端模式，生产登录页不展示示例密码。 */}
    {demo&&<Alert showIcon type="info" message="演示密码为 demo-only。请勿输入真实密钥。"/>}
    <Form layout="vertical" initialValues={{user:'admin'}} onFinish={({user,password})=>run('login',authHeader(user,password))}>
      <Form.Item name="user" label="管理员账号"><Input autoComplete="username" readOnly/></Form.Item>
      <Form.Item name="password" label="密码" rules={[{required:true,message:'请输入管理员密码'}]}>
        <Input.Password autoComplete="current-password" placeholder="请输入管理员密码"/>
      </Form.Item>
      {result('login')}
      <Button type="primary" block htmlType="submit" loading={busy==='login'}>登录系统配置</Button>
    </Form>
  </section>

  const {repositories,app_id,bot_login,webhook_url,base_url,model,has_private_key,has_api_key,has_webhook_secret,version}=session.data
  // 只回填可见字段。保存后按版本重新挂载表单，销毁所有已提交的明文。
  // 环境变量导入时版本为零，先保存到数据库后才能对外同步。
  const initialValues={repositories:repositories.join('\n'),app_id,bot_login,webhook_url,base_url,model}
  // 测试不会触发整个表单的保存操作。
  function test(action:'github'|'webhook'|'model') {
    return <Button icon={<PlugsConnected size={17}/>} loading={busy===action} onClick={()=>run(action)}>测试连接</Button>
  }
  // 编辑后清除旧结果，避免将上一次测试成功误认为当前值已通过。
  return <Form<Fields> key={version} ref={form} className="settings" layout="vertical"
    initialValues={initialValues} disabled={!!busy} onFinish={()=>run('save')}
    onValuesChange={()=>{setDirty(true);setFeedback(undefined)}}>
    {/* 仓库范围、签名和模型构成一次更新，整页只提供一个保存入口。 */}
    <div className="row settings-tools">
      <span className="muted">{demo?'仅模拟连接和同步，请勿输入真实密钥。':'配置对整个服务生效。测试连接使用当前表单，不会保存。'}</span>
      <span className="spacer"/>
      <Button type="primary" htmlType="submit" loading={busy==='save'} disabled={(!dirty&&!!version)||!!busy}>保存配置</Button>
    </div>
    {result('save')}
    <div className="settings-grid">
      <section className="panel">
        <div className="heading"><h2 className="row"><GithubLogo size={22}/>GitHub 仓库</h2>{test('github')}</div>
        <p className="muted">请先安装 GitHub App。此列表限定可审查范围，留空允许全部授权仓库。新仓库默认关闭，请在「代码仓库」开启。</p>
        {result('github')}
        {/* 列表留空会扩大授权范围，说明放在输入框上方，输入后仍可见。 */}
        <Form.Item name="repositories" label="仓库列表（每行一个）"><Input.TextArea rows={3} placeholder="owner/repository" spellCheck={false}/></Form.Item>
        <Form.Item name="app_id" label="GitHub App ID"><Input inputMode="numeric" placeholder="例如 123456"/></Form.Item>
        <Form.Item name="bot_login" label="机器人账号"><Input placeholder="例如 pr-agent[bot]"/></Form.Item>
        {/* PEM 需要保留原始换行，使用多行输入并关闭拼写检查。 */}
        <Form.Item name="private_key" label="App 私钥（PEM）"><Input.TextArea rows={4} spellCheck={false} autoComplete="off" placeholder={hint(has_private_key)}/></Form.Item>
      </section>
      <section className="panel">
        <div className="heading"><h2 className="row"><WebhooksLogo size={22}/>Webhook</h2>{test('webhook')}</div>
        <p className="muted">保存后可将回调地址和签名密钥同步到 GitHub App，影响该应用的所有仓库。</p>
        {result('webhook')}
        <Form.Item name="webhook_url" label="公网回调地址"><Input placeholder="https://review.example.com/webhook"/></Form.Item>
        {/* 签名密钥与模型令牌分开，关闭管理员密码的自动填充。 */}
        <Form.Item name="webhook_secret" label="签名密钥（Secret）"><Input.Password autoComplete="new-password" placeholder={hint(has_webhook_secret)}/></Form.Item>
        {/* 本地保存与远端写入分开，需要显式确认变更范围。 */}
        <Popconfirm title="同步到 GitHub App？" description="将覆盖此应用所有仓库的 Webhook 回调地址和密钥。"
          okText="确认同步" cancelText="取消" onConfirm={()=>run('sync')} disabled={dirty||!!busy}>
          {/* 未完成初始化或缺少回调信息时，不允许覆盖现有远程设置。 */}
          <Button disabled={!version||dirty||!!busy||!webhook_url||!has_webhook_secret} loading={busy==='sync'}>同步到 GitHub</Button>
        </Popconfirm>
        {result('sync')}
      </section>
      <section className="panel">
        <div className="heading"><h2 className="row"><Robot size={22}/>大模型</h2>{test('model')}</div>
        <p className="muted">所有仓库共用此模型，请使用兼容 OpenAI 的接口。修改 API 地址时需重新输入 API Key。</p>
        {result('model')}
        {/* 模型地址只填写 API 前缀，后端负责追加聊天接口路径。 */}
        <Form.Item name="base_url" label="API 地址"><Input placeholder="https://api.openai.com/v1"/></Form.Item>
        <Form.Item name="api_key" label="API Key"><Input.Password autoComplete="new-password" placeholder={hint(has_api_key)}/></Form.Item>
        <Form.Item name="model" label="模型名称"><Input placeholder="填写服务商提供的模型 ID"/></Form.Item>
      </section>
    </div>
  </Form>
}
