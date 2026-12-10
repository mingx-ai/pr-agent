#!/usr/bin/env bash
# 从工程目录启动正式服务。只在首次部署时创建凭据，升级不能覆盖数据库密钥。
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
if [[ ! -e .env ]]; then
    # 在同一个文件系统写完后再链接，防止并发启动覆盖已生成的密钥。
    tmp=$(mktemp .env.XXXXXXXX)
    trap 'rm -f "$tmp"' EXIT
    {
        echo 'PORT=18472'
        printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)"
        printf 'ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)"
        printf 'SETTINGS_ENCRYPTION_KEY=%s\n' "$(openssl rand -hex 32)"
        printf 'WEBHOOK_SECRET=%s\n' "$(openssl rand -hex 32)"
    } > "$tmp"
    ln "$tmp" .env
fi
# 固定服务端口，避免反向代理误连其他站点。运行前确认环境变量齐全。
export PORT=18472
compose=(docker compose -p pr-agent -f compose.yaml -f deploy/compose.server.yaml)
"${compose[@]}" config -q
"${compose[@]}" up -d --build --wait
"${compose[@]}" ps
