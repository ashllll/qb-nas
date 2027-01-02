#!/bin/bash
# ============================================================================
# 使用 Docker 在指定的 NAS 目录安装中心服务。
#
#   Mac 需要 ssh 和 tar，NAS 登录用户需要 Docker 权限。
#   通过 SSH 将当前工作副本传到单独的临时目录。
# ============================================================================
set -uo pipefail
DIR=$(cd "$(dirname "$0")" && pwd)
cd "$DIR" || exit 1
. ./remote_args.sh || exit 1
pause() { if [ -t 0 ]; then printf '\n按回车关闭窗口…'; read -r _; fi; }
DISK=${1:-}
if [ "$#" -gt 1 ] || { [ -n "$DISK" ] && [ "$DISK" != --allow-any-disk ]; }; then
  printf '仅支持 --allow-any-disk 选项\n' >&2
  exit 2
fi
NAS_USER=${QB_NAS_USER:-}
NAS_HOST=${QB_NAS_HOST:-}
if [ -z "$NAS_USER" ] && [ -t 0 ]; then read -r -p "请输入 NAS SSH 用户名: " NAS_USER; fi
if [ -z "$NAS_HOST" ] && [ -t 0 ]; then read -r -p "请输入 NAS 局域网 IP（如 192.0.2.10）: " NAS_HOST; fi
[ -n "$NAS_USER" ] && [ -n "$NAS_HOST" ] || { printf '请通过 QB_NAS_USER / QB_NAS_HOST 指定 NAS 连接信息\n' >&2; pause; exit 1; }
PREFIX=${QB_NAS_PREFIX:-/vol3/1000/qb-nas}
PORT=${QB_NAS_PORT:-8899}
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=8 -- "$NAS_USER@$NAS_HOST")
banner() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
fail() { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; pause; exit 1; }

banner "1/3 连 NAS（$NAS_USER@${NAS_HOST}）"
if ! "${SSH[@]}" true 2>/dev/null; then
  cat <<EOF
连不上 NAS。常见原因：
  · NAS 关机/睡眠，或不在同一个局域网
  · 这台 Mac 的 SSH 公钥没装到 NAS：ssh-copy-id $NAS_USER@$NAS_HOST
  · 地址不对：QB_NAS_HOST=192.168.x.x 重新运行
EOF
  pause; exit 1
fi
printf '  NAS 在线\n'

banner "2/3 安装到 NAS（Docker，首次 3–8 分钟）"
DOCKER_OK=$("${SSH[@]}" bash -s <<'EOF'
docker info >/dev/null 2>&1 && echo yes || echo no
EOF
)
if [ "$DOCKER_OK" != "yes" ]; then
  printf '\n\033[33m! %s 现在用不了 docker（NAS 的 docker 组里没有这个用户）。\033[0m\n' "$NAS_USER"
  printf '  先做一次（二选一，之后就不用再管）：\n\n'
  printf '  A. 在 NAS 终端执行：sudo usermod -aG docker %s   然后重连 SSH\n' "$NAS_USER"
  printf '  B. fnOS 网页 → 用户与群组 → %s → 编辑 → 用户组勾选 docker → 保存 → 重连 SSH\n\n' "$NAS_USER"
  printf '  不想动权限：用 deploy/打包-导入包.sh 生成导入包，在 fnOS Docker 界面导入。\n'
  pause; exit 3
fi
printf '  docker 可用\n'

SRC=${QB_NAS_SRC:-$(git -C "$DIR/.." rev-parse --show-toplevel 2>/dev/null || echo "$DIR/..")}
[ -f "$SRC/magnet_harvester/main.py" ] || fail "请选择中心服务源码目录"
COMMIT=$(git -C "$SRC" rev-parse --short=12 HEAD 2>/dev/null || echo "")
printf '  源码：%s\n  构建标记：%s\n' "$SRC" "${COMMIT:-local}"
while [[ "$PREFIX" != / && "$PREFIX" == */ ]]; do PREFIX=${PREFIX%/}; done
[[ "$PREFIX" == /*/* && "$PREFIX" != *[[:cntrl:]]* && "$PREFIX/" != */../* && "$PREFIX/" != */./* ]] \
  || fail "请指定独立的绝对安装路径"
parent=${PREFIX%/*}
prepare_upload() {
  "${SSH[@]}" "$(remote_bash "$parent")" <<'EOF'
set -eu
umask 077
mkdir -p -- "$1"
cd -- "$1"
mktemp -d .qb-nas-upload.XXXXXXXXXX
EOF
}
batch=$(prepare_upload) || fail "NAS 上建临时目录失败"
[[ "$batch" =~ ^\.qb-nas-upload\.[a-zA-Z0-9]{10}$ ]] || fail "无法确认 NAS 返回的临时目录"
UPLOAD="$parent/$batch"
cleanup_upload() {
  "${SSH[@]}" "$(remote_bash "$UPLOAD")" <<'EOF' || printf '临时目录清理失败，请核对 %s\n' "$UPLOAD" >&2
rm -rf -- "$1"
EOF
}
trap cleanup_upload EXIT
upload_tree() {
  local source=$1 target
  target=$(remote_quote "$2") || return 1
  shift 2
  COPYFILE_DISABLE=1 tar -C "$source" -cf - \
    --exclude=.git --exclude=.venv --exclude=node_modules --exclude=__pycache__ \
    --exclude=.pytest_cache --exclude=.ruff_cache --exclude=.env --exclude='.env.*' \
    --exclude=.agents --exclude=.planning --exclude=.reasonix --exclude=.codegraph \
    --exclude=.context --exclude=.codebase-memory --exclude=导入包 --exclude=api-key.txt \
    --exclude=./logs --exclude=./data --exclude=./docs --exclude=./tests "$@" . |
    "${SSH[@]}" "mkdir -- $target && tar -C $target -xf -"
}
upload_tree "$SRC" "$UPLOAD/src" --exclude=./deploy --exclude=qb-nas --exclude=research \
  --exclude=./scripts/factory || fail "传代码失败"
upload_tree "$DIR" "$UPLOAD/src/deploy" || fail "传安装脚本失败"
"${SSH[@]}" "$(remote_bash "$COMMIT" "$PREFIX" "$PORT" "$UPLOAD" "$DISK")" <<'EOF' 2>&1
set -euo pipefail
commit=$1
prefix=$2
port=$3
install_args=(
  --source "$4/src"
  --prefix "$prefix"
  --port "$port"
)
if [ "$5" = --allow-any-disk ]; then
  install_args+=(--allow-any-disk)
fi
if [ -n "$commit" ]; then
  install_args+=(--commit "$commit")
fi
bash "$4/src/deploy/install.sh" "${install_args[@]}"
EOF
rc=$?
if [ "$rc" = 4 ]; then
  printf '应用已响应，下载中心或分类器仍未就绪。请先检查服务状态和升级前快照。\n' >&2
  pause
  exit 4
fi
[ "${rc:-1}" -eq 0 ] || fail "安装没成功，上面是要排查的输出（NAS 上：docker logs 查看容器日志；构建日志 $PREFIX/run/build.log）"

banner "3/3 完成"
cat <<EOF
  Web UI     http://$NAS_HOST:$PORT/
  健康检查   http://$NAS_HOST:$PORT/api/health
  API Key    仅保存在 NAS $PREFIX/api-key.txt（600，首次生成或 --rotate-key 时已打印）

  接下来（Mac 菜单栏代理第一次运行时）：
    1. NAS 地址填 http://$NAS_HOST:$PORT
    2. API Key 从 NAS 上 $PREFIX/api-key.txt 复制
  容器 restart=unless-stopped：NAS 重启、进程崩了都会自己回来。
EOF
pause
