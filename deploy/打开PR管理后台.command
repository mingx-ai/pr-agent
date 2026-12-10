#!/bin/zsh
# 在本机建立专用 SSH 隧道。密码由 ssh 读取，脚本不记录任何服务器凭据。
set -euo pipefail
host="${PR_AGENT_SSH_HOST:?请设置 PR_AGENT_SSH_HOST 为 SSH 主机别名}"
dir=$(mktemp -d /private/tmp/pr-agent-admin.XXXXXXXX)
socket="$dir/control"
cleanup() {
    ssh -S "$socket" -O exit "$host" >/dev/null 2>&1 || true
    rmdir "$dir" 2>/dev/null || true
}
trap cleanup EXIT
echo '请输入服务器 SSH 密码，输入时不会显示字符。'
ssh -M -S "$socket" -fNT -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
    -o ServerAliveCountMax=3 -L 127.0.0.1:18472:127.0.0.1:18472 "$host"
echo 'PR Agent 管理后台 http://127.0.0.1:18472/ ，账号 admin。请保持此窗口打开。'
open 'http://127.0.0.1:18472/'
# 用户主动选择时才复制到本机剪贴板，避免把密码显示在滚屏和日志里。
while true; do
    echo '1 复制管理员密码    2 复制初始 Webhook Secret    q 关闭隧道并退出'
    read -r choice
    case "$choice" in
        1) key=ADMIN_PASSWORD ;;
        2) key=WEBHOOK_SECRET ;;
        q|Q) break ;;
        *) continue ;;
    esac
    # 只提取所选字段；系统配置中轮换过的 Webhook Secret 不可在这里取回。
    ssh -o BatchMode=yes -S "$socket" "$host" "sed -n 's/^$key=//p' /opt/pr-agent/.env" | tr -d '\n' | pbcopy
    echo '已复制，请及时粘贴，使用后请清空剪贴板。'
done
