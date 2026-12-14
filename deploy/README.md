# 公网部署与访问示例

请将 pr.example.com 替换为自己的域名，按实际环境调整路径。

## 进入管理后台

直接访问 [https://pr.example.com](https://pr.example.com)。访客可以查看仓库名、PR 标题与提交人、问题标题与状态、统计、任务进度和规范名称。打开问题时实时核对 GitHub 仓库 ID 和公开状态。公开仓库的代码、建议、回复和处理历史免登录查看。私有仓库或无法确认公开状态时不向访客提供详情，修改状态和查看规范正文仍需登录。接入私有仓库前，请确认允许公开这些元数据，避免在标题写入机密。

点击「登录管理」或「系统配置」，使用 `admin` 和部署时生成的管理员密码。登录后可以管理配置、仓库、规范、问题和审查重试。登录后刷新或重开浏览器仍保持管理权限，连续 7 天无操作或主动退出后恢复只读。除本机回环地址外，登录 Cookie 仅通过 HTTPS 发送。修改 ADMIN_PASSWORD 后需重建 API，启动时会撤销旧密码签发的全部会话。轮换 SETTINGS_ENCRYPTION_KEY 也会使旧会话失效。服务器专用 Compose 配置为 API 开启 `PUBLIC_DASHBOARD=true`。移除此开关并重建 API 可恢复整站认证。

### 取回初始凭据及备用 SSH 通道

初次需要取回管理员密码或 Webhook Secret 时，在已信任服务器指纹的 Mac 上设置环境变量 PR_AGENT_SSH_HOST 为 SSH 主机别名，再执行 `zsh ./打开PR管理后台.command`。输入 SSH 密码，按 1 或 2 复制所需凭据，用完请清空剪贴板，按 q 退出。此脚本另开本地备用隧道，日常浏览与登录无需启动脚本。

## 首次接入

1. 在 GitHub 创建或编辑 App，回调地址填写 `https://pr.example.com/webhook`，开启 Active 和 SSL 校验。使用脚本选项 2 复制初始签名密钥。权限、事件和安装范围见项目 README。
2. 进入系统配置，填写 App ID、机器人登录名、PEM 私钥和回调地址。签名密钥留空会沿用生成值。如果后来在页面轮换过密钥，以数据库配置为准，脚本仍只能读取初始值。
3. 配置共用的模型服务并测试，保存后进入「代码仓库」，同步并开启测试仓库。提交一个非草稿 PR 验证 GitHub 的真实投递和行评。

## 运维

示例部署目录为 /opt/pr-agent。启动命令为 `bash deploy/start.sh`，会复用已有 .env。更新时只覆盖源码和构建文件。保留 .env 及数据库卷，不要将密钥放入发布包。独立备份 .env 以及 PostgreSQL 数据，尤其要保留 SETTINGS_ENCRYPTION_KEY。

```sh
cd /opt/pr-agent
docker compose -p pr-agent -f compose.yaml -f deploy/compose.server.yaml ps
docker compose -p pr-agent -f compose.yaml -f deploy/compose.server.yaml logs --tail=60 api worker dispatcher repository-worker beat
curl -fsS http://127.0.0.1:18472/health
```

Nginx 站点 /etc/nginx/conf.d/pr.example.com.conf 由本目录两个站点片段拼接，验证目录 /var/www/pr-agent-acme。Certbot 定时续期，部署钩子 /etc/letsencrypt/renewal-hooks/deploy/pr-agent-reload-nginx 仅在本证书更新后检查并重载 Nginx。另有其他站点共享 Nginx，请勿覆盖主配置或停掉服务。

## 架构与数据流

```mermaid
flowchart TD
  GH[GitHub App] -->|HTTPS POST /webhook| N[Nginx + TLS]
  N -->|仅回环 18472| API[FastAPI + React 管理后台]
  M[访客或管理员浏览器] -->|HTTPS 看板和管理接口| N
  API -->|签名校验后记录投递和待执行任务| DB[(PostgreSQL)]
  B[Celery Beat] -->|周期调度| R[(Redis)]
  API -->|仓库授权变化| R
  R -->|dispatch| D[调度 Worker]
  D -->|取排队任务与租约| DB
  D -->|审查编号| R
  R -->|repositories| S[仓库同步 Worker]
  S -->|读取授权清单| GH
  S -->|更新授权| DB
  R -->|reviews| W[审查 Worker]
  W -->|领取任务、记录进度与结果| DB
  W -->|按安装授权获取差异、发布行评与汇总| GH
  W -->|变更、规则、历史问题和按需查询的代码片段| AI[统一模型 API]
  AI -->|结构化审查结果| W
```

- API 和 Worker 使用同一个应用镜像，分别运行在独立容器。React 和 Ant Design 在构建时打包为静态文件，由 FastAPI 提供。后台状态通过轮询读取。
- 升级前备份数据库和密钥，等待旧审查完成并停掉旧版内嵌 Beat。首次启动会补建评论版本、分片指纹和投递租约表，为历史问题补充默认值为 `RIGHT` 的 `side` 列，并补建索引。大库应在低峰升级并预留建索引时间。
- 每套部署保持一个独立的 `beat`。它每 5 秒触发 `dispatcher` 扫描，每分钟唤醒 `repository-worker` 检查同步。审查服务 `worker` 默认并发 2，可独立扩容。数据库事务保证审查编号只被领取一次，未领取的投递租约 60 秒后可重新调度。检查排队问题时需同时核对 Beat、调度器、Redis 和审查进程，首页心跳仅代表审查进程。
- 首轮读取完整 PR 差异。后续优先增量分析，审查规则变化或基线不可用时回退到完整差异。发布前核验提交、行号和证据。回复及讨论状态由 Webhook 更新，后续提交再次复核历史问题。
- 同一 GitHub App 可以有多个安装。授权变更经独立队列同步，另有每 15 分钟的定时同步。**所有开启审查的仓库**遇到高风险或证据不足的变更时会自动深审。模型可能接收差异之外的文件路径和同一提交的相关代码片段。确认服务商获准处理这些内容后再启用仓库。范围和限额见[自动深审说明](../README.md#自动深审与代码范围)。
- 单机部署的数据库卷能跨容器重建保留数据，不能防范主机故障。数据库、部署密钥和恢复演练需要单独安排。
