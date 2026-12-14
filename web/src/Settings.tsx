import {login} from './session'
import {useEffect,useRef,useState} from 'react'
import {Alert,Button,Form,Input,Popconfirm,type FormInstance} from 'antd'
import {GithubLogo,LockKey,PlugsConnected,Robot,WebhooksLogo} from '@phosphor-icons/react'
import {requestSettings,writeFields,type Fields,type Snapshot} from './settingsApi'
import './settings.css'

// 保存、登录和各连接测试共享忙碌状态，反馈按所属区域显示。
type Action='login'|'load'|'github'|'webhook'|'model'|'sync'|'save'
// 只有首次配置需要输入密钥。已保存的密钥不会进入表单初始值。
const hint=(saved:boolean)=>saved?'已配置，留空保留原值':'尚未配置'

export function Settings({demo,authenticated,signedIn}:{demo:boolean;authenticated:boolean;signedIn:()=>void}) {
  const [snapshot,setSnapshot]=useState<Snapshot>()
  const [busy,setBusy]=useState<Action>()
  const [feedback,setFeedback]=useState<{action:Action;text:string;error?:boolean}>()
  // 任意未保存的编辑都会暂时禁用外部同步。
  const [dirty,setDirty]=useState(false)
  // 通过 ref 读取当前控件，避免将输入的密钥再复制到组件状态。
  const form=useRef<FormInstance<Fields>>(null)
  // 请求串行执行，避免旧的连接测试结果覆盖新配置的反馈。
  useEffect(()=>{if(authenticated) void run('load')},[authenticated])
  async function run(action:Action,credentials?:{user:string;password:string}) {
    // 测试开始后先撤下历史结果，网络耗时时不显示旧状态。
    setBusy(action)
    setFeedback(undefined)
    try {
      if(action==='login') {
        await login(credentials!.user,credentials!.password)
        signedIn()
      } else if(action==='load'||action==='save') {
        const body=action==='save'?writeFields(form.current!.getFieldsValue(),snapshot!.version):undefined
        const data=await requestSettings<Snapshot>('',body)
        // 服务端可能会标准化输入，下一次编辑以返回的快照为准。
        setSnapshot(data)
        setDirty(false)
        if(action==='save') setFeedback({action,text:'已保存配置。修改 Webhook 后，请同步到 GitHub。'})
      } else {
        // 测试读取当前输入，外部写入则只使用服务器已保存的指定版本。
        // 版本取自登录或上次成功保存，不能用当前时间代替。
        const version=snapshot!.version
        const sync=action==='sync'
        const result=await requestSettings<{message:string}>(sync?'/sync':'/test/'+action,
          sync?{version}:writeFields(form.current!.getFieldsValue(),version))
        setFeedback({action,text:result.message})
      }
    } catch(e) {
      const err=e as Error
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
  if(!authenticated) return <section className="panel settings-login">
    <h2 className="row"><LockKey size={23}/>管理员登录</h2>
    <p className="muted">登录后可管理系统配置、仓库和审查任务。登录有效期为 7 天，使用期间自动续期。</p>
    {/* 演示提示来自后端模式，生产登录页不展示示例密码。 */}
    {demo&&<Alert showIcon type="info" message="演示密码为 demo-only。请勿输入真实密钥。"/>}
    <Form layout="vertical" initialValues={{user:'admin'}} onFinish={values=>run('login',values)}>
      <Form.Item name="user" label="管理员账号"><Input autoComplete="username" readOnly/></Form.Item>
      <Form.Item name="password" label="密码" rules={[{required:true,message:'请输入管理员密码'}]}>
        <Input.Password autoComplete="current-password" placeholder="请输入管理员密码"/>
      </Form.Item>
      {result('login')}
      <Button type="primary" block htmlType="submit" loading={busy==='login'}>登录系统配置</Button>
    </Form>
  </section>

  if(!snapshot) return <section className="panel">
    {feedback?.action==='load'?<Alert type="error" message={feedback.text}
      action={<Button onClick={()=>run('load')}>重新加载配置</Button>}/>:'正在加载系统配置…'}
  </section>
  const {repositories,app_id,bot_login,webhook_url,base_url,model,has_private_key,has_api_key,has_webhook_secret,version}=snapshot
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
        <p className="muted">已开启审查的仓库遇到高风险或证据不足的变更时，会自动深审。除差异外，相关文件路径和代码片段也可能发送给此模型。</p>
        {result('model')}
        {/* 模型地址只填写 API 前缀，后端负责追加聊天接口路径。 */}
        <Form.Item name="base_url" label="API 地址"><Input placeholder="https://api.openai.com/v1"/></Form.Item>
        <Form.Item name="api_key" label="API Key"><Input.Password autoComplete="new-password" placeholder={hint(has_api_key)}/></Form.Item>
        <Form.Item name="model" label="模型名称"><Input placeholder="填写服务商提供的模型 ID"/></Form.Item>
      </section>
    </div>
  </Form>
}
