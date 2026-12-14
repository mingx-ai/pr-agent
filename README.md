# PR Agent

面向 GitHub.com 的 PR 自动审查和中文管理后台。所有代码都在此目录内，可单独复制。不会执行 PR 中的程序，也不会自动批准、拒绝或合并 PR。

## 公网部署示例

参见[服务器部署与 GitHub 接入](deploy/README.md)。请将示例域名和路径替换为实际值。开启访客模式前，请确认允许公开仓库和 PR 元数据，以及公开仓库的问题详情、源码片段、讨论和处理记录。

## 先在本机看效果

在本目录执行以下命令。需要 Python 3.12、Node.js 22 和 npm。如果已经有 .venv 和 web/dist，可直接执行最后一行。

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
(cd web && npm ci && npm run build)
.venv/bin/python -m app.demo
```

打开 [演示后台](http://127.0.0.1:18471)。点击「最近更新的 PR」里的标题，切换「问题与评论」与「审查记录」。点击「处理详情」，选择新状态、填写理由并保存。返回概览可查看计数变化。演示只绑定本机，看板免登录。「系统配置」使用演示账号 `admin` 和密码 `demo-only`，仅模拟连接与同步，请勿输入真实密钥。演示禁用了 Webhook，使用临时 SQLite 和虚构数据，重启后重置。请勿将演示端口发布到公网。

## 首页状态与审查规范

首页每 3 秒读取一次所有仓库的 Agent 状态。心跳灯仅代表审查 Worker。超过 30 秒未收到心跳会显示中断，接口请求失败则显示连接异常。仓库同步或调度进程在线不会点亮审查心跳。点击任务中的 PR 可查看详情。进度条按已完成的初审批次计数，同一批的多轮查询显示为「深度审查」。

演示环境每 48 秒回放一次准备、获取变更、代码分析、深度审查、校验结果、发布反馈和空闲状态。演示中的规则可修改，重启后重置。回放使用样例记录的历史规则，不发起模型请求。

在「审查规范」点击「新增规则」，输入名称和具体要求，打开启用开关后保存。例如「日志脱敏」可以要求检查新增日志是否直接输出授权令牌，命中时指出位置和脱敏方式。正式环境初始没有自定义规则。默认跟随全部已启用规则，可在「代码仓库」为各仓库单独选择。标题最长 80 字符，正文最长 2,000 字符，启用项标题与正文合计最多 12,000 字符。不要填写密钥，启用内容会传给模型。

- Worker 领取任务时固定当时启用的版本。修改不会打断正在执行的任务，也不会自动触发历史 PR。规范变化后，该 PR 下一轮会重新检查整个 PR 差异，仍受可审查文件、行号和模型输入上限约束。
- 同一轮的初审、失败重试和多轮深审都复用这份快照。进入「拉取请求 → PR 标题 → 审查记录 → 本轮审查规范」查看当时的版本和全文。停用或删除规则不会改写旧记录。
- 升级前备份 PostgreSQL 和配置密钥，保留原 Compose 项目名、数据卷和评论标记。先让旧 Worker 完成在途任务，停掉旧版内嵌 Beat，再用 `docker compose up --build -d --wait` 同步升级。首次启动会补建表和索引，为已有 `issues` 表补上 `side` 列。历史行评默认在新侧，原行号保持不变。建索引和加列可能短暂阻塞写入，大库宜在低峰期操作。旧记录缺少目标分支信息时，首次收到包含目标分支的事件后会全量检查一次。

## 使用 GitHub.com

1. 准备可接收 HTTPS 请求的地址。将公网的 `POST /webhook` 反向代理到这台机器的 `http://127.0.0.1:8000/webhook`，保留原始请求体和签名头。后台保留在内网或受控的 HTTPS 域名下。GitHub 无法直接访问你的 localhost。
2. 在 [GitHub Apps](https://github.com/settings/apps/new) 创建应用。填应用名、主页及上述 Webhook URL，勾选 Active 和 SSL 校验。用 `openssl rand -hex 32` 生成独立的 Webhook secret，稍后在系统配置中输入相同的值。
3. Repository permissions 开启 **Pull requests · Read and write** 及 **Contents · Read-only**，保留默认的 Metadata 读取权限。订阅 **Pull request**、**Pull request review comment**、**Pull request review thread**。无需额外配置仓库级 Webhook，也无需个人访问令牌。参考 [注册 GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)、[事件说明](https://docs.github.com/en/webhooks/webhook-events-and-payloads)、[PR Review API](https://docs.github.com/en/rest/pulls/reviews)。
4. 记录 **App ID**，生成并下载 PEM 私钥。妥善保管私钥，稍后在系统配置中粘贴完整 PEM。在 Install App 中只选择准备用于联调的仓库。组织仓库可能需要管理员批准。
5. 复制配置模板，新部署只需填写下面三项。不要把密钥贴进聊天、提交到 Git 或写入前端文件。

```sh
cp .env.example .env
```

| 变量 | 填写说明 |
| --- | --- |
| POSTGRES_PASSWORD | 用 `openssl rand -hex 24` 生成，使用十六进制可避免数据库 URL 转义问题 |
| ADMIN_PASSWORD | 后台的独立强密码，用户名固定为 admin |
| SETTINGS_ENCRYPTION_KEY | 独立执行 `openssl rand -hex 32` 生成。API 和 Worker 共用，须与数据库分开安全备份，丢失后无法解密已保存配置 |

6. 在本目录启动 Docker Compose。首次构建会下载依赖。若数据库已存在，修改 .env 中的数据库密码不会重置库内已有账户。

```sh
docker compose config -q
docker compose up --build -d --wait
docker compose ps
docker compose logs --tail=60 worker dispatcher repository-worker beat
```

访问 [正式后台](http://127.0.0.1:8000)，用 admin 和 ADMIN_PASSWORD 登录。使用浏览器 Basic 认证，远程访问务必使用 HTTPS。停止用 `docker compose down`，数据保留在 PostgreSQL 卷里。

### 调度、超时与恢复

- API 读取原始请求体后在线程池验签、去重和提交数据库事务。202 表示事件已受理。审查任务保存在数据库里，消息只传任务编号。授权变更提交后再通知仓库同步队列，Redis 不可用时由定期检查补拉。未配置 `REDIS_URL` 的单进程环境沿用后台线程同步。
- 每套部署只运行一个 `beat`。它每 5 秒通知 `dispatcher` 扫描，每分钟通知 `repository-worker` 检查授权同步。两者与 `worker` 分别消费 `dispatch`、`repositories` 和 `reviews` 队列。审查默认并发 2，每进程预取 1，可单独扩容 `worker`。队列路由见 [Celery 文档](https://docs.celeryq.dev/en/stable/userguide/routing.html)。
- 一次最多保留 20 个已投递、未领取的审查任务。投递租约和消息 60 秒过期，丢失后重新扫描。重复消息通过数据库条件更新去重。领取后开始计时，模型、工具、GitHub 鉴权和分页共享单调时钟。先留 90 秒给发布和状态写回，[Celery 软硬超时](https://docs.celeryq.dev/en/stable/userguide/workers.html#time-limits)分别为 19 分 30 秒和 20 分钟。异常退出后，调度器会把运行超过 22 分钟的任务标为失败。

### 系统配置

进入「系统配置」，使用 admin 和 ADMIN_PASSWORD 登录。Portal 使用数据库会话和 HttpOnly Cookie，在同一浏览器下跨标签页、刷新和重启保留登录。连续 7 天无操作后过期，正常访问会续期，后台轮询不续期。退出登录会撤销当前浏览器会话。未启用访客模式的部署仍要求浏览器 Basic 认证。请仅授权可信管理员，能更改模型地址的用户可决定后续 PR 代码发送到哪里。

1. **GitHub 仓库**填写数字 App ID、机器人账号（应用 slug 后跟 `[bot]`）和完整 RSA PEM 私钥。仓库每行一个 `owner/repo`，这里是允许范围，留空表示不额外限制，仍须在「代码仓库」打开自动审查。测试会验证 App 身份、指定仓库的安装和权限。新增仓库需先在 GitHub 为 App 授权。
2. **Webhook**填写公网 HTTPS 回调地址和签名密钥。保存后本机立即使用新密钥验签。需要修改 GitHub 时，再点「同步到 GitHub」并确认，影响该 App 的全部仓库。切换期间验签失败的事件需手动重投。测试会比对远端地址、JSON 格式、SSL 校验及是否设有密钥。GitHub 隐藏密钥，须用真实投递确认公网可达性和签名一致性。
3. **大模型**填写获准接收代码的公网 HTTPS 地址（通常以 `/v1` 结束）、API Key 和模型名称。系统追加 `/chat/completions`。测试会发起一次可能计费的 JSON 对话，不传仓库代码。更换地址必须重填 API Key。页面配置不支持内网、代理或重定向。**开启仓库审查后，自动深审可能把 Diff 之外的文件路径和源码片段发送至该模型。**
4. **保存配置**将整份配置加密写入数据库。测试只使用表单，不会保存。已保存的密钥不会回显，留空沿用旧值。新事件和新领取的任务使用最新配置，已运行的任务沿用原值。正式环境无需重启。

升级已有部署时，保留旧环境变量及 `APP_KEY_FILE` 路径，补充加密密钥后重新部署。首次保存前仍使用原有配置，保存后以数据库为准。API 为执行连接测试也需要访问原有凭据。确认迁移成功后可清空旧 GitHub、Webhook 和模型变量，移除旧密钥挂载并重建服务。未提供私钥文件时 Compose 挂载随项目提供的空文件 `.empty-key`。

### 同步并开启代码仓库

1. 保存系统配置后，管理员在「代码仓库」点击「从 GitHub 刷新」，同步授权清单并更新统计。访客只能刷新已同步的统计。收到 GitHub 的 `installation_repositories` 新增或移除授权事件后，服务会立即在后台重新拉取清单。Webhook 日志中的 `sync_requested` 表示已请求同步，结果以仓库页的上次同步时间和错误提示为准。Worker 每分钟检查一次，首次启动和系统配置变化后会提前同步，平时每 15 分钟同步一次。同步使用 [GitHub App 安装列表](https://docs.github.com/en/rest/apps/apps#list-installations-for-the-authenticated-app) 和 [每个安装的授权仓库](https://docs.github.com/en/rest/apps/installations#list-repositories-accessible-to-the-app-installation)，不需要为每个项目创建应用。
2. **新发现的仓库默认关闭自动审查**，没有 PR 的仓库也会显示。找到测试仓库，点「配置」选择审查规范，开启自动审查并保存。首次升级时保留有历史 PR 的仓库原有行为。同步失败会保留上次成功清单，取消授权会停用审查并保留历史。重新授权后需手动开启。
3. 规范可选「跟随全局」「自选规范」「仅内置规范」。自选项只应用仍存在且已启用的规则，停用后不再用于新轮次。所有仓库统一使用「系统配置 → 大模型」中的 API 地址、API Key 和模型名称。升级前保存的仓库模型名称不再生效，无需逐个清除。
4. 关闭仓库或撤销授权后，待领取的审查会过期。正在执行的任务在下一次权限检查时停止，已发出的请求无法撤回。关闭期间仍会更新已授权范围内的 PR 和讨论状态。再次开启不会补跑旧 PR，可推送新提交触发审查。

仓库页统计全部历史。完整审查率为完整完成轮次除以完整完成、部分完成和失败轮次之和，排队、运行和过期轮次排除在分母外。该比例衡量流程完成情况。结合已修复、误报、未解决问题及其中的安全风险评估发现质量。点击仓库名或问题数可以查看明细。Token 按模型返回的 `usage.total_tokens` 累计，包含已报告用量的失败批次及重试，未返回用量的请求不作估算。升级前缺失的用量无法补回。

### 自动深审与代码范围

所有已启用仓库都按需深审。初审报告高危、严重、安全类问题，发现鉴权、支付、事务、并发等高风险修改，或通过 `needs_context`、待核实历史结论和校验缺口表明证据不足时，会额外调用同一个模型。普通变更只做初审。管理员可以在审查记录里看到深审轮数、查询次数和已验证的文件行号。

1. 固定本轮 PR 的提交，读取 [Git 树](https://docs.github.com/en/rest/git/trees)，从候选源码路径中选取最多 60 个。模型只能按已经出现过的标识符查询，或按候选文件的确切路径读取指定行附近的代码。搜索优先查关联文件，每次最多检查 5 个文件，最多返回 3 个片段、合计 2,400 个源码字符。
2. 只按树中的 [Blob](https://docs.github.com/en/rest/git/blobs) 标识读取普通源码文件。每轮任务最多读取 16 个不同对象，单文件不超过 256 KiB。跳过隐藏路径、敏感文件、构建产物、软链接、子模块、二进制及非 UTF-8 内容。工具不执行仓库代码，不接收任意 URL 或分支。路径和敏感行过滤不能保证识别全部秘密。
3. 每批最多追加 3 次模型调用，其中前两次各可请求至多 2 次工具查询。一次任务最多追加 8 次模型调用、12 次查询。每次深审输出上限 4,096 tokens。已报告的深审用量达到 32,000 tokens 后不再发起新深审请求，最后一次响应可能使累计量超过该值。服务商未返回用量时，调用次数和时间限制仍生效。
4. 模型必须引用工具实际返回的文件、行号、整行原文和与变更共有的标识符。排除初审发现须明确指定编号和证据，新增发现仍需通过 PR 坐标校验。历史问题判为已修复仍需局部修改证据。查询有限，无法证明仓库中不存在其他调用方。工具失败、达到限额或证据无效时保留初审发现，并将相关文件列为待补审。工具原始响应不写入审查断点。

### 验收第一条真实 PR

- 在测试仓库创建非草稿 PR。在应用的 Advanced → Recent Deliveries 查找 `pull_request`，应返回 202。后台 Webhook 日志显示接收结果，任务执行结果在 PR 详情里查看。
- 调度器每 5 秒扫描排队任务。首轮处理完整 PR 差异。有效问题会出现在 Files changed 的新增行或删除行，Conversation 中有一条可更新的汇总。没有发现问题时仍有汇总。
- 回复某条机器人行评，再点 Resolve conversation。讨论关闭和问题修复独立记录。评论与讨论分别按来源时间排序，删除后仅保留版本，延迟创建或编辑不会恢复正文。同秒编辑优先检查事件中的修改前正文。缺少可比较时间或前文时，无法可靠还原所有同秒操作。
- 推送修复提交。基线取最近已保存分析结果的提交，跳过中间未完成分析的轮次。新推送抵达后，旧轮停止发起后续批次。即使退回全量审查，也单独比较两次提交，核对原问题是否修复。未触及的旧问题保留状态，代码移动不算修复。模型需要引用实际修改证据，证据不足标记待复核。人工可标记误报、接受风险、修复或重新打开。不会代替开发者在 GitHub 关闭讨论。
- 重投同一 delivery 不会新增轮次。模型输出截断、JSON 无效或整批结构错误时，系统仅对该批自动重试一次。若重试后模型正常结束但正文无法解析为 JSON，该批列为待补审。连续两批如此则停止本轮后续请求。有可用批次时保留结果并标记部分完成，整轮无可用结果时报告失败。服务商明确报告截断时仍支持按断点重试。单条问题校验失败也会保留其他有效结果，管理员摘要按批次显示过滤总数和前 3 条原因。无效的可选深审提示会被忽略，不会用来读取额外文件。
- 部分完成时可在「拉取请求 → 审查记录」展开未覆盖文件，并点击「补审未覆盖文件」对当前开放版本另起一轮。接口为 `POST /api/runs/{run_id}/supplement`，并发点击只接受一次。也可等下次推送自动补审，新变更优先。补审按当前 PR 完整文件差异核验，仅复用文件补丁、片段、模型和规则匹配的成功分片指纹。改名、内容变化或全量回退时重新核验。无法解析或超过单行上限的内容仍会标为未覆盖。
- 当批次数不足时，先送审尚未处理的分片，再重试深审或校验未通过的分片。补审需要撤回代码或历史问题证据时，按原提交重新读取 GitHub 比较结果。无法取回时保留未覆盖状态。补审记录只保存指纹、进度、提交号和问题坐标，不保存补丁正文。
- 审查失败时从 PR → 审查记录重试当前版本。同一轮复用输入、规则和模型一致的已校验批次。全轮结果保存后清除断点，发布失败可单独续发评论。过期提交不再发布。漏发事件可在 GitHub Recent Deliveries 手动重投。
- 改目标分支后，即使提交号相同，也会发起全量审查，原目标的失败任务不能重试。草稿期间发生的目标变更会保留到转为待审。编辑标题事件先带来新提交时也会排队，避免漏掉晚到的推送。
- 同时在两个页面处理一条问题时，后提交的旧表单会提示冲突。升级后请刷新已打开的页面。调用 `POST /api/issues/{issue_id}/status` 时需带上问题详情中的 `updated_at` 原值。收到 409 后先重新读取详情、核对状态，再决定是否提交。

## 怎么读源码

建议先读 [完整流程测试](tests/test_flow.py)，再按照下面的顺序读。正常路径为 Webhook → 数据库排队 → Worker → GitHub 差异 → 模型 → 校验 → 行评和汇总。

| 文件 | 负责的事情 |
| --- | --- |
| [main.py](app/main.py) | HTTP 验签、后台认证、人工处理和失败重试 |
| [dashboard.py](app/dashboard.py) | 看板统计、分页筛选与 PR 详情 |
| [run_state.py](app/run_state.py) | 跟踪目标分支，按当前提交和目标变更确定有效审查轮次 |
| [settings.py](app/settings.py) | 管理配置读写、加密、版本冲突、连接测试及同步入口 |
| [hooks.py](app/hooks.py) | 识别事件、同一版本去重、记录回复及讨论状态 |
| [db.py](app/db.py) | PR、审查轮次、问题、评论、历史和投递记录 |
| [activity.py](app/activity.py) | Worker 心跳、审查阶段和各轮规范快照 |
| [repositories.py](app/repositories.py) | 授权同步、旧仓库迁移与仓库级审查配置 |
| [repo_metrics.py](app/repo_metrics.py) | 按仓库汇总审查轮次、问题和 Token 用量 |
| [rules.py](app/rules.py) | 全局规范、启用预算和编辑冲突检测 |
| [worker.py](app/worker.py) | Celery 调度、Redis 传输和超时回收 |
| [pipeline.py](app/pipeline.py) | 从 process 开始，串起 analyze、reconcile 和 publish |
| [github.py](app/github.py) | App 签名、安装令牌、文件分页、比较提交和发布评论 |
| [reviewer.py](app/reviewer.py) | 初审、重试、深审、断点与计费汇总 |
| [diff.py](app/review/diff.py) 和 [batching.py](app/review/batching.py) | 新旧坐标、历史证据、拆分补丁和跨轮分片 |
| [model.py](app/review/model.py)、[prompts.py](app/review/prompts.py) 和 [validation.py](app/review/validation.py) | 模型传输、输出协议和证据校验 |
| [agent.py](app/review/agent.py) 和 [context.py](app/review/context.py) | 深审触发、只读工具、多轮判断与失败降级 |
| [budget.py](app/budget.py) | 审查请求和发布共享的时间预算 |
| [web/src](web/src) | main.tsx 负责页面，Overview 是看板，Details 是抽屉，model.ts 定义数据类型与查询参数 |

## 指标和边界

- 按北京时间和任务创建时间统计。当天同一 PR 产生三轮任务，计 1 个 PR、3 轮。失败重试沿用原任务。新增问题按首次发现日期统计，回复数不增加问题数。
- 待处理包括待复核。疑似安全风险按未解决的 security 问题计数，属于模型判断，尚未接入独立漏洞扫描器。已修复是当前状态，包含有证据的模型复核和人工决定。
- 增量中单独删除保护逻辑时，会重新检查该文件在当前 PR 中的可评论行。上轮新增、此轮撤回的代码只作为上下文。行评坐标来自完整 PR，使用 [GitHub 的左右侧约定](https://docs.github.com/en/rest/pulls/comments#create-a-review-comment-for-a-pull-request)，新增使用 `RIGHT`，删除使用 `LEFT`。同一侧的唯一整行原文才可用于纠正行号。
- 初审按序列化的差异和历史问题计量，每批最多 24,000 个字符，最多 12 批。优先保留完整变更块，过大的单侧代码按整行分片，大段替换按两侧原始坐标分段。单文件补丁超过 200 万字符或 10 万个换行、缺失、截断、敏感路径、历史复核不完整或人工处理冲突等会标为部分完成。提交比较不可用、目标分支或规则变化、旧版部分完成记录缺少明细时回退全量。
- 代码变更与相关历史问题会发到所配置的模型服务。路径过滤不能保证删除业务代码中的所有秘密。数据库保存问题片段和评论，需限制访问、定期备份。只对授权仓库和可信模型启用。
- 当前是单管理员后台。看板通过 `/api/dashboard/view` 加载汇总或当前页，每页 12 条，投递日志限最近 300 条。PR 列表按页查询对应的审查轮次，按审查状态筛选时先过滤再分页。仓库列表使用 `/api/repositories?page=1&q=...`，只聚合当前页的审查和问题统计，开启数仍按全部仓库计算。省略 page 时兼容旧版完整清单。评论同步依赖 Webhook，不回填接入前的历史 PR。
- 访客按文件名搜索需先选定公开仓库。页面按仓库分批查询可见问题的位置，每次最多带 100 个问题 ID，同时最多发出 3 个请求。无法确认仓库公开时隐藏位置。
- 401 先核对签名密钥、请求体是否被代理重写或后台登录密码。任务长期排队检查 Worker 和 Redis。鉴权失败核对 App ID、安装范围和 PEM 可读性；发布失败核对机器人登录名及 PR 写权限。模型阶段失败核对地址、JSON 输出支持和模型授权。

## 运行测试

```sh
.venv/bin/pip install pytest
.venv/bin/python -m pytest -q
(cd web && npm test && npm run build)
```

[两轮集成测试](tests/test_integration.py) 使用临时 RSA 密钥、真实签名、SQLite 和模拟 HTTP 传输，覆盖初审、跨文件查询、行评发布、增量复核和摘要更新。[深审测试](tests/test_deep_review.py) 验证工具边界及失败路径，[分片测试](tests/test_fragments.py) 逐行核对大文件补审。测试不会调用真实模型或写入远端仓库。

如需运行 [PostgreSQL 并发测试](tests/test_postgres_worker.py)，在测试环境中将 `PR_AGENT_TEST_DB` 设为专用 PostgreSQL 测试库的 SQLAlchemy 连接地址。测试账号需有创建 schema 的权限。每个用例独立建表并在结束时删除对应 schema，Celery Worker 使用内存队列。未设置时跳过这些用例。

运行依赖范围维护在 `requirements.in`，部署使用锁定版本的 `requirements.txt`。修改范围后执行 `uv pip compile requirements.in --python-version 3.12 --universal --no-header --no-annotate -o requirements.txt`，重新安装依赖并运行测试。

进度展示参考 [celery-progress](https://github.com/czue/celery-progress)，审查要求的注入方式参考 [PR-Agent 配置](https://github.com/The-PR-Agent/pr-agent/blob/main/pr_agent/settings/configuration.toml)。开发时参考了 [PR-Agent 的 GitHub 事件处理](https://github.com/The-PR-Agent/pr-agent/blob/main/pr_agent/servers/github_app.py)、[reviewdog 的 GitHub 评论适配](https://github.com/reviewdog/reviewdog/blob/master/service/github/github.go) 和 [FastAPI 全栈模板](https://github.com/fastapi/full-stack-fastapi-template)。本项目独立实现，无需安装这些项目。
