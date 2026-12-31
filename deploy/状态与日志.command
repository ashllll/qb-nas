#!/bin/bash
# 双击看一眼：容器状态、健康检查、最近日志（位置参数安全传参，探活实际绑定 IP 或容器内探测）
set -uo pipefail
cd "$(dirname "$0")" || exit 1
. ./remote_args.sh || exit 1
pause() { if [ -t 0 ]; then printf '\n按回车关闭窗口…'; read -r _; fi; }
NAS_USER=${QB_NAS_USER:-}
NAS_HOST=${QB_NAS_HOST:-}
if [ -z "$NAS_USER" ] && [ -t 0 ]; then read -r -p "请输入 NAS SSH 用户名: " NAS_USER; fi
if [ -z "$NAS_HOST" ] && [ -t 0 ]; then read -r -p "请输入 NAS 局域网 IP（如 192.0.2.10）: " NAS_HOST; fi
[ -n "$NAS_USER" ] && [ -n "$NAS_HOST" ] || { printf '请通过 QB_NAS_USER / QB_NAS_HOST 指定 NAS 连接信息\n' >&2; pause; exit 1; }
CONTAINER=${QB_NAS_CONTAINER:-qb-nas-center}
PORT=${QB_NAS_PORT:-8899}
ssh -o BatchMode=yes -o ConnectTimeout=8 -- "$NAS_USER@$NAS_HOST" \
  "$(remote_bash "$CONTAINER" "$PORT")" <<'EOF' 2>&1
set -uo pipefail
container=$1
port=$2
echo '--- 容器 ---'
docker ps -a --filter "name=^/${container}$" --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
echo '--- 健康 ---'
bound_ip=$(docker inspect -f '{{range $p, $b := .NetworkSettings.Ports}}{{range $b}}{{.HostIp}}:{{.HostPort}}{{"\n"}}{{end}}{{end}}' "$container" 2>/dev/null | awk -F: -v p="$port" '$NF == p { sub(":" p "$", ""); print; exit }')
probe_host=${bound_ip:-127.0.0.1}
[ "$probe_host" = "0.0.0.0" ] && probe_host=127.0.0.1
if ! curl -fsS --max-time 5 "http://${probe_host}:${port}/api/health" 2>/dev/null; then
  docker exec "$container" python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8899/api/health', timeout=4).read().decode())" 2>/dev/null || echo '（无响应）'
fi
echo
echo '--- 最近日志 ---'
docker logs --tail 40 "$container" 2>&1 | tail -40
EOF
pause
