#!/bin/bash
# 双击彻底卸载：容器、镜像、程序、资源库、Key 全删（二次确认 + 位置参数安全传参）
set -uo pipefail
cd "$(dirname "$0")" || exit 1
. ./remote_args.sh || exit 1
pause() { if [ -t 0 ]; then printf '\n按回车关闭窗口…'; read -r _; fi; }
NAS_USER=${QB_NAS_USER:-}
NAS_HOST=${QB_NAS_HOST:-}
if [ -z "$NAS_USER" ] && [ -t 0 ]; then read -r -p "请输入 NAS SSH 用户名: " NAS_USER; fi
if [ -z "$NAS_HOST" ] && [ -t 0 ]; then read -r -p "请输入 NAS 局域网 IP（如 192.0.2.10）: " NAS_HOST; fi
[ -n "$NAS_USER" ] && [ -n "$NAS_HOST" ] || { printf '请通过 QB_NAS_USER / QB_NAS_HOST 指定 NAS 连接信息\n' >&2; pause; exit 1; }
PREFIX=${QB_NAS_PREFIX:-/vol3/1000/qb-nas}
PROJECT=${QB_NAS_PROJECT:-}
CONTAINER=${QB_NAS_CONTAINER:-}
IMAGE=${QB_NAS_IMAGE:-}
printf '\n\033[33m这会删掉 NAS 上的资源库（%s/data）、日志和 API Key。\033[0m\n' "$PREFIX"
printf '输入 删除 再回车确认：'
read -r ans
[ "$ans" = "删除" ] || { printf '已取消。\n'; pause; exit 1; }
ssh -o BatchMode=yes -o ConnectTimeout=8 -- "$NAS_USER@$NAS_HOST" \
  "$(remote_bash "$PREFIX" "$PROJECT" "$CONTAINER" "$IMAGE")" <<'EOF' 2>&1 \
  || { printf '\n\033[31m✗ 卸载失败：NAS 连不上，或 %s/uninstall.sh 不存在\033[0m\n' "$PREFIX" >&2; pause; exit 1; }
set -euo pipefail
prefix=$1
project=$2
container=$3
image=$4
args=(--prefix "$prefix" --purge --yes)
[ -n "$project" ] && args+=(--project "$project")
[ -n "$container" ] && args+=(--container "$container")
[ -n "$image" ] && args+=(--image "$image")
bash "$prefix/uninstall.sh" "${args[@]}"
EOF
pause
