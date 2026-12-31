#!/usr/bin/env bash
# ============================================================================
# qb-nas 中心服务 · NAS 容器化安装（Docker / docker compose）
#
#   在 NAS 上以普通用户运行（需要能用 docker；见下面「没有 docker 权限怎么办」）。
#   · 代码 → <prefix>/app（构建上下文）
#   · 配置 → <prefix>/config/.env（600）——唯一事实源：界面写它、本脚本写它、容器读它
#   · 数据 → <prefix>/data，日志走 docker logs；两者都在 /vol3（存储空间 3）
#   · 容器 restart=unless-stopped：NAS 重启自己回来，崩了 docker 拉起
#   · 生成 <prefix>/config/.env（600，含随机 API Key）与 <prefix>/compose.yaml
#
#   仓库里直接跑：bash deploy/install.sh            （源码 = 本仓库）
#   测试档：      bash deploy/install.sh --test     （/vol3/1000/qb-nas-test + 18999）
#   指定 ref：    bash deploy/install.sh --git-ref stage/resident
#
#   没有 docker 权限怎么办（任选其一，装完即用）：
#     sudo usermod -aG docker "$USER"  # 然后重新登录 SSH（新会话才带新组）
#     fnOS 网页 → 用户与群组 → <NAS_USER> → 编辑 → 用户组勾选 docker → 保存 → 重新登录
#   两条都不想做：把 compose.yaml + 镜像 tar 交给用户在 fnOS Docker 界面导入（见 README）。
# ============================================================================
set -Eeuo pipefail

SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

# ── 默认值（生产）────────────────────────────────────────────────────────────
PREFIX=${QB_NAS_PREFIX:-/opt/qb-nas}
HOST_PORT=8899
PROJECT=qb-nas
CONTAINER=qb-nas-center
IMAGE=qb-nas-center:local
MODE_NAME=production
SOURCE=""
GIT_REF=""
GIT_COMMIT_ARG=""
GIT_REPO=${QB_NAS_REPO_DIR:-/opt/qb-nas-src}
API_KEY=""
ROTATE_KEY=0
START=1
WITH_BROWSER=0
PYPI_INDEX=""
PYPI_INDEX_SET=0
ARIA2_RPC_URL=""
ARIA2_SAVE_PATH=""
ARIA2_SECRET=""
ALLOW_ANY_DISK=0
ALLOW_FAKE_IP=""
LOG_LEVEL=INFO
BIND_IP=""       # 空=自动探测局域网地址；--bind-ip 可覆盖
CONTAINER_DNS="${QB_NAS_CONTAINER_DNS:-}"
CONTAINER_DNS_SET=0
if [ -n "${QB_NAS_CONTAINER_DNS+x}" ]; then
  CONTAINER_DNS_SET=1
fi

c_ok=$'\033[32m'; c_warn=$'\033[33m'; c_err=$'\033[31m'; c_dim=$'\033[2m'; c_0=$'\033[0m'
if [ ! -t 1 ]; then c_ok=""; c_warn=""; c_err=""; c_dim=""; c_0=""; fi
step() { printf '\n%s▶ %s%s\n' "$c_ok" "$*" "$c_0"; }
info() { printf '  %s\n' "$*"; }
dim()  { printf '  %s%s%s\n' "$c_dim" "$*" "$c_0"; }
warn() { printf '  %s! %s%s\n' "$c_warn" "$*" "$c_0" >&2; }
die()  { printf '\n%s✗ %s%s\n' "$c_err" "$*" "$c_0" >&2; exit 1; }
trap 'die "第 $LINENO 行失败（退出码 $?）。上面的输出是原因。"' ERR

lan_ip() { ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1; }
default_gw() { ip -4 route show default 2>/dev/null | sed -n 's/.* via \([0-9.]*\).*/\1/p' | head -1; }
host_resolves_fake_ip() {
  { getent ahostsv4 example.com 2>/dev/null || getent hosts example.com 2>/dev/null; } \
    | grep -E '^198\.1[89]\.' >/dev/null
}

# 跨平台路径规范化（GNU/BSD/macOS/fnOS 通用，防止 .. 穿越绕过 /vol3 校验）
canonical_path() {
  local raw=$1
  if command -v realpath >/dev/null 2>&1 && realpath -m / >/dev/null 2>&1; then
    realpath -m -- "$raw"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$raw"
  else
    die "缺少 realpath -m 或 python3，无法安全校验路径：$raw"
  fi
}

reject_ctrl_chars() {
  local name=$1 val=$2
  [ -z "$val" ] && return 0
  python3 "$SELF_DIR/lib_env.py" validate "$name" "$val" \
    || die "参数 ${name} 包含非法换行或控制字符"
}

usage() {
  sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  cat <<'USAGE'

参数：
  --prefix DIR        安装根目录（默认 /vol3/1000/qb-nas；必须在 /vol3 下）
  --port N            对外端口（默认 8899，容器内固定 8899）
  --bind-ip ADDR      只在这个局域网地址上监听（默认自动探测，如 192.0.2.10）
  --project NAME      compose 项目名（默认 qb-nas）
  --container NAME    容器名（默认 qb-nas-center）
  --image TAG         镜像标签（默认 qb-nas-center:local）
  --source DIR        用这个目录的代码（默认=本脚本所在仓库）
  --git-ref REF       从 --git-repo 的 git 对象取代码
  --commit SHA        记录本次构建对应的 commit（--source 时用，写进镜像标签）
  --git-repo DIR      NAS 上的代码仓库（默认 /vol1/1000/github/qb-nas）
  --api-key KEY       指定 API Key（默认首次随机生成，之后保留）
  --rotate-key        重新生成 API Key
  --pypi-index URL    构建时用的 PyPI 源（默认自动探测阿里云镜像）
  --aria2-url URL     Aria2 桥接 RPC 地址（也可之后在 Web UI 填）
  --aria2-secret KEY  RPC 密钥（建议在 Web UI 填，避免进入 shell 历史）
  --aria2-path DIR    NAS 下载根目录（留空使用桥接默认目录）
  --allow-fake-ip 0|1 局域网走 mihomo/Clash fake-IP 时设 1（默认自动探测）
  --dns ADDR[,ADDR]   显式指定容器 DNS（如 192.0.2.1,192.0.2.10；宿主机启用双栈分流 DNS 时自动补齐）
  --with-browser      镜像内装 Chromium（HTTP 优先，通常不需要）
  --test              测试档：prefix=/vol3/1000/qb-nas-test，port=18999，名字都带 -test
  --allow-any-disk    允许装到 /vol3 以外（默认拒绝，用户要求数据只在存储空间 3）
  --no-start          只准备、不构建不启动
  --prepare           只摆文件（代码/.env/compose），不要求 docker
  -h, --help          这份说明
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX=${2:?}; shift 2 ;;
    --port) HOST_PORT=${2:?}; shift 2 ;;
    --bind-ip) BIND_IP=${2:?}; shift 2 ;;
    --project) PROJECT=${2:?}; shift 2 ;;
    --container) CONTAINER=${2:?}; shift 2 ;;
    --image) IMAGE=${2:?}; shift 2 ;;
    --source) SOURCE=${2:?}; shift 2 ;;
    --git-ref) GIT_REF=${2:?}; shift 2 ;;
    --commit) GIT_COMMIT_ARG=${2:?}; shift 2 ;;
    --git-repo) GIT_REPO=${2:?}; shift 2 ;;
    --api-key) API_KEY=${2:?}; shift 2 ;;
    --rotate-key) ROTATE_KEY=1; shift ;;
    --pypi-index) PYPI_INDEX=${2?}; PYPI_INDEX_SET=1; shift 2 ;;
    --aria2-url) ARIA2_RPC_URL=${2:?}; shift 2 ;;
    --aria2-path) ARIA2_SAVE_PATH=${2:?}; shift 2 ;;
    --aria2-secret) ARIA2_SECRET=${2:?}; shift 2 ;;
    --allow-fake-ip) ALLOW_FAKE_IP=${2:?}; shift 2 ;;
    --dns) CONTAINER_DNS=${2?}; CONTAINER_DNS_SET=1; shift 2 ;;
    --with-browser) WITH_BROWSER=1; shift ;;
    --allow-any-disk) ALLOW_ANY_DISK=1; shift ;;
    --test) PREFIX=${QB_NAS_PREFIX:-/opt/qb-nas-test}; HOST_PORT=18999; PROJECT=qb-nas-test; \
            CONTAINER=qb-nas-center-test; IMAGE=qb-nas-center:test; MODE_NAME="test"; shift ;;
    --no-start) START=0; shift ;;
    --prepare) START=0; shift ;;   # 只摆文件，不构建/不起容器
    -h|--help) usage; exit 0 ;;
    *) die "不认识的参数：${1}（--help 看用法）" ;;
  esac
done

command -v python3 >/dev/null || die "没有 python3"
[ -f "$SELF_DIR/lib_env.py" ] || die "缺少部署辅助脚本：$SELF_DIR/lib_env.py"

# 前置严格字符集与路径规范化校验（阻断换行注入与 .. 路径穿越）
reject_ctrl_chars "--prefix" "$PREFIX"
reject_ctrl_chars "--project" "$PROJECT"
reject_ctrl_chars "--container" "$CONTAINER"
reject_ctrl_chars "--image" "$IMAGE"
reject_ctrl_chars "--api-key" "$API_KEY"
reject_ctrl_chars "--pypi-index" "$PYPI_INDEX"
reject_ctrl_chars "--aria2-url" "$ARIA2_RPC_URL"
reject_ctrl_chars "--aria2-path" "$ARIA2_SAVE_PATH"
reject_ctrl_chars "--aria2-secret" "$ARIA2_SECRET"
reject_ctrl_chars "--bind-ip" "$BIND_IP"
reject_ctrl_chars "--dns" "$CONTAINER_DNS"
if [ "$CONTAINER_DNS_SET" = "1" ] && [ -n "$CONTAINER_DNS" ]; then
  SANITIZED_DNS=""
  SANITIZED_DNS=$(python3 "$SELF_DIR/lib_env.py" sanitize-dns "$CONTAINER_DNS") \
    || die "--dns / QB_NAS_CONTAINER_DNS 包含非法或不可用 DNS 地址（禁止域名、CIDR、127.0.0.1 与 0.0.0.0）：$CONTAINER_DNS"
  [ -n "$SANITIZED_DNS" ] || die "--dns / QB_NAS_CONTAINER_DNS 解析后为空：$CONTAINER_DNS"
  CONTAINER_DNS=$SANITIZED_DNS
fi
case "$HOST_PORT" in
  ''|*[!0-9]*) die "非法的 --port：$HOST_PORT" ;;
esac
[ "$HOST_PORT" -ge 1 ] && [ "$HOST_PORT" -le 65535 ] || die "--port 超出范围：$HOST_PORT"

while [ "$PREFIX" != "/" ]; do
  case "$PREFIX" in
    */) PREFIX=${PREFIX%/} ;;
    */.) PREFIX=${PREFIX%/.} ;;
    *) break ;;
  esac
done
[ ! -L "$PREFIX" ] || die "安装目录不能是链接"
PREFIX=$(canonical_path "$PREFIX")
[ -n "$PREFIX" ] && [ "$PREFIX" != / ] || die "需要独立安装目录"

APP="$PREFIX/app"
DATA="$PREFIX/data"
LOGS="$PREFIX/logs"
RUN="$PREFIX/run"
CONFIG_DIR="$PREFIX/config"
ENV_FILE="$CONFIG_DIR/.env"
COMPOSE="$PREFIX/compose.yaml"
CONTAINER_UID=1000   # 与 Dockerfile 的 USER 1000:1001 一致
CONTAINER_GID=1001
STAGE=""
OLD_ENV=""
NEW_ENV=""
LIVE=("$APP" "$PREFIX/deploy" "$ENV_FILE" "$PREFIX/api-key.txt" "$COMPOSE"
      "$PREFIX/compose.nobuild.yaml" "$PREFIX/verify.sh" "$PREFIX/uninstall.sh" "$PREFIX/.qb-nas-managed")
NAMES=(app deploy env key compose nobuild verify uninstall marker)
SAVED=()
PRE_UPGRADE_ROOT=""
CHECK_HELPER=""
RESTORE_ON_ERROR=0
BUSINESS_PENDING=0

snapshot_files() {
  local i src
  for i in "${!LIVE[@]}"; do
    src=${LIVE[$i]}
    SAVED[i]=""
    [ -e "$src" ] || continue
    if [ -z "$PRE_UPGRADE_ROOT" ]; then
      PRE_UPGRADE_ROOT=$(mktemp -d "$RUN/pre-upgrade.XXXXXX")
    fi
    SAVED[i]="$PRE_UPGRADE_ROOT/${NAMES[$i]}"
    cp -a "$src" "${SAVED[$i]}" || die "备份未完成，停止升级 $src"
    case "${NAMES[$i]}" in
      env|key|compose|nobuild) chmod 600 "${SAVED[$i]}" ;;
    esac
  done
}

restore_files() {
  [ -n "$PRE_UPGRADE_ROOT" ] || return 1
  local restore i j src dst failed=-1
  # 先检查整个清单，避免缺件时在安装目录遗留私密副本。
  for i in "${!LIVE[@]}"; do
    src=${SAVED[$i]}
    [ -n "$src" ] || continue
    case "${NAMES[$i]}" in
      app|deploy) [ -d "$src" ] || return 1 ;;
      *) [ -f "$src" ] || return 1 ;;
    esac
    [ ! -L "$src" ] || return 1
  done
  restore=$(mktemp -d "$PREFIX/.restore.XXXXXX") || return 1
  for i in "${!LIVE[@]}"; do
    src=${SAVED[$i]}
    [ -n "$src" ] || continue
    if ! cp -a "$src" "$restore/ready-$i"; then
      rm -rf -- "$restore"
      return 1
    fi
  done
  for i in "${!LIVE[@]}"; do
    dst=${LIVE[$i]}
    if [ -e "$dst" ] || [ -L "$dst" ]; then
      mv "$dst" "$restore/current-$i" || { failed=$i; break; }
    fi
    # 升级前不存在的文件只移出，不生成替代品。
    [ -n "${SAVED[$i]}" ] || continue
    mv "$restore/ready-$i" "$dst" || { failed=$i; break; }
  done
  if [ "$failed" -ge 0 ]; then
    for ((j=failed; j>=0; j--)); do
      dst=${LIVE[$j]}
      if [ -n "${SAVED[$j]}" ] && [ ! -e "$restore/ready-$j" ]; then
        mv "$dst" "$restore/ready-$j" || { warn "无法撤销 $dst"; continue; }
      fi
      if [ -e "$restore/current-$j" ] || [ -L "$restore/current-$j" ]; then
        mv "$restore/current-$j" "$dst" || warn "无法恢复 $dst"
      fi
    done
    warn "回退未完成，保留暂存目录 $restore"
    return 1
  fi
  rm -rf -- "$restore" || warn "未清理回退暂存目录 $restore"
}

cleanup() {
  local status=$?
  if [ "$status" -ne 0 ] && [ "$RESTORE_ON_ERROR" = 1 ] && [ -n "$PRE_UPGRADE_ROOT" ]; then
    restore_files || warn "未能确认升级前文件恢复完整"
  fi
  rm -rf -- ${STAGE:+"$STAGE"}
  rm -f -- ${OLD_ENV:+"$OLD_ENV"} ${NEW_ENV:+"$NEW_ENV"} ${CHECK_HELPER:+"$CHECK_HELPER"}
  if [ -n "$PRE_UPGRADE_ROOT" ] && [ -d "$PRE_UPGRADE_ROOT" ]; then
    warn "升级前文件保留在 ${PRE_UPGRADE_ROOT}，含私密配置，请勿对外分享"
  fi
}
trap cleanup EXIT

for target in "$RUN" "$DATA" "$LOGS" "$CONFIG_DIR" "$PREFIX/backup" "$PREFIX/venv" "${LIVE[@]:0:2}"; do
  if [ -L "$target" ] || { [ -e "$target" ] && [ ! -d "$target" ]; }; then
    die "目录为链接或类型异常，停止安装 $target"
  fi
done
for target in "${LIVE[@]:2}" "$DATA/.env" "$PREFIX/.env" "$RUN"/{build,up,rollback}.log "$PREFIX/部署信息.txt"; do
  if [ -L "$target" ] || { [ -e "$target" ] && [ ! -f "$target" ]; }; then
    die "文件为链接或类型异常，停止安装 $target"
  fi
done

if [ -z "$BIND_IP" ]; then BIND_IP=$(lan_ip || true); fi
if [ -z "$BIND_IP" ]; then
  BIND_IP=0.0.0.0
  warn "没探测到局域网 IP，退回 0.0.0.0（所有网卡）；可用 --bind-ip 指定"
fi
case "$BIND_IP" in
  *[!0-9.]*) die "非法的 --bind-ip：${BIND_IP}（要 IPv4 字面量，如 192.0.2.10）" ;;
esac
# 端口只绑在局域网地址上（verify.sh 会检查），所以主机侧探活也必须走这个地址，
# 不能用 127.0.0.1（那样自检会假失败）。
URL_HOST=$BIND_IP
[ "$URL_HOST" = "0.0.0.0" ] && URL_HOST=127.0.0.1
HEALTH_URL="http://$URL_HOST:$HOST_PORT/api/health"

printf '%s\n' "${c_dim}qb-nas 中心服务 · 容器化安装（${MODE_NAME}）${c_0}"
dim "根目录 ${PREFIX}（数据只在 /vol3）"
dim "配置   ${ENV_FILE}（唯一事实源，600）"
dim "端口   ${BIND_IP}:${HOST_PORT} → 容器 8899（只绑局域网）"
dim "项目   $PROJECT · 容器 $CONTAINER · 镜像 $IMAGE"

# ── 0. 现场检查 ──────────────────────────────────────────────────────────────
step "0/8 检查现场"
[ "$(id -u)" -ne 0 ] || die "请用普通用户（如 ${SUDO_USER:-<NAS_USER>}）运行，不要用 root"
command -v curl >/dev/null || die "没有 curl"
case "$PREFIX" in
  /vol3/*) : ;;
  *) [ "$ALLOW_ANY_DISK" = "1" ] || die "安装目录必须在 /vol3（存储空间 3）下；确有需要加 --allow-any-disk" ;;
esac
[ "$ALLOW_ANY_DISK" = "1" ] || [ -d /vol3 ] || die "没有 /vol3"
mkdir -p "$PREFIX" 2>/dev/null || die "/vol3 下不可写：$PREFIX"
[ -w "$PREFIX" ] || die "/vol3 下不可写：$PREFIX"
FREE_GB=$(df -Pk "$PREFIX" | awk 'NR==2{printf "%d", $4/1048576}')
[ "$FREE_GB" -ge 4 ] || die "存储空间 3 剩余 ${FREE_GB}GB，不够（镜像 + 数据至少 4GB）"
info "存储空间 3 剩余 ${FREE_GB}GB · $(df -Pk "$PREFIX" | awk 'NR==2{print $6}')"

DOCKER_OK=1
if ! command -v docker >/dev/null 2>&1; then
  DOCKER_OK=0
  if [ "$START" = "1" ]; then
    die "没有 docker 命令"
  fi
  warn "未检测到 docker 命令（--prepare/--no-start 模式仅准备文件）"
elif ! docker info >/dev/null 2>&1; then
  DOCKER_OK=0
  printf '\n%s! 当前用户 %s 用不了 docker（socket 属 root:docker，660）%s\n' "$c_warn" "${USER:-current}" "$c_0" >&2
  printf '  先把代码/配置/compose 摆到 %s，容器这一步等权限或界面导入。\n' "$PREFIX" >&2
fi
if command -v docker >/dev/null 2>&1; then
  DOCKER_VER=$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo '?')
  COMPOSE_VER=$(docker compose version --short 2>/dev/null || echo '?')
  info "docker $DOCKER_VER · compose $COMPOSE_VER"
  info "docker 根：$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo '?')"
  ROOT_DIR=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo "")
  case "$ROOT_DIR" in
    /vol3/*) : ;;
    "") warn "读不到 docker 根目录" ;;
    *) warn "docker 根在 ${ROOT_DIR}（不在 /vol3），镜像层可能落在别的存储空间" ;;
  esac
fi

# 端口占用（同端口被别的容器/进程占了先停；严格锚定容器名与端口映射，避免前缀误判）
if [ "$START" = "1" ] && ss -ltn 2>/dev/null | awk '{print $4}' | grep -E "[:.]$HOST_PORT\$" >/dev/null; then
  if [ "$DOCKER_OK" = "1" ] \
    && docker ps --filter "name=^/${CONTAINER}\$" --format '{{.Ports}}' 2>/dev/null \
      | grep -E "[:.]${HOST_PORT}->" >/dev/null; then
    info "端口 $HOST_PORT 由本服务旧容器占用，稍后会重建"
  else
    die "端口 $HOST_PORT 已被占用：$(ss -ltnp 2>/dev/null | grep -E "[:.]$HOST_PORT\b" || true)"
  fi
fi

# ── 1. 取代码（先落临时目录，验完再换）──────────────────────────────────────
step "1/8 取代码"
mkdir -p "$RUN"   # 这一步就要用 run/（临时目录必须落 /vol3）
# 临时目录放在 /vol3 的 run/ 下：这台 NAS（fnOS）的 /tmp 对普通用户不可用
# （mktemp 建得出来，但 rsync 往里写会 Permission denied），run/ 是 700 且同盘，
# 构建上下文也不跨文件系统。
STAGE=$(mktemp -d "$RUN/qb-nas-stage.XXXXXX")
COMMIT=local
if [ -n "$GIT_REF" ]; then
  command -v git >/dev/null || die "没有 git"
  [ -d "$GIT_REPO/.git" ] || die "不是 git 仓库：$GIT_REPO"
  git -C "$GIT_REPO" rev-parse --verify --quiet "$GIT_REF^{commit}" >/dev/null \
    || die "仓库 $GIT_REPO 里没有这个 ref：$GIT_REF"
  COMMIT=$(git -C "$GIT_REPO" rev-parse --short "$GIT_REF")
  git -C "$GIT_REPO" archive "$GIT_REF" | tar -C "$STAGE" -xf -
  info "来源：$GIT_REPO @ ${GIT_REF}（${COMMIT}）"
else
  if [ -z "$SOURCE" ]; then
    if [ -f "$SELF_DIR/../magnet_harvester/main.py" ]; then SOURCE=$(cd "$SELF_DIR/.." && pwd)
    else die "没有代码来源：给 --source DIR 或 --git-ref REF"; fi
  fi
  [ -f "$SOURCE/magnet_harvester/main.py" ] || die "$SOURCE 里没有 magnet_harvester/main.py"
  command -v rsync >/dev/null || die "没有 rsync"
  SRC_RO=$(cd "$SOURCE" && pwd)
  # 只传运行所需内容：本地工作树（qb-nas/ 副本、.agents/ worktrees、.planning/）动辄几百 MB，
  # rsync 会把它们一起搬上 NAS；research/、scripts/factory/ 也是本机草稿
  rsync -a --exclude '.git/' --exclude '.venv/' --exclude 'node_modules/' --exclude '__pycache__/' \
    --exclude '.pytest_cache/' --exclude '.ruff_cache/' --exclude 'tests/' --exclude '.env' --exclude '.env.*' \
    --exclude '*.log' --exclude 'logs/' --exclude 'data/' --exclude 'docs/' --exclude 'doc/' \
    --exclude '.husky/' --exclude '.claude/' --exclude '.codegraph/' --exclude '.context/' \
    --exclude '.codebase-memory/' --exclude '.DS_Store' \
    --exclude '.agents/' --exclude '.planning/' --exclude '.reasonix/' --exclude 'qb-nas/' \
    --exclude 'deploy/导入包/' --exclude 'research/' --exclude 'scripts/factory/' "$SRC_RO/" "$STAGE/"
  info "来源：本地目录 $SRC_RO"
fi
# 这台 NAS（fnOS/btrfs）新建文件默认 700，从 tar 解出来的甚至会是 000：
# 这样的构建上下文 COPY 进镜像后，容器里的 uid1000 读不了 → 容器崩溃循环
# （实测：PermissionError: '/app/magnet_harvester/__init__.py'）。
# 构建上下文统一归一化成「目录 755 / 文件 644 / 脚本 755」。
find "$STAGE" -type d -exec chmod 755 {} +
find "$STAGE" -type f -exec chmod 644 {} +
find "$STAGE" -type f -name '*.sh' -exec chmod 755 {} +

[ -f "$STAGE/magnet_harvester/main.py" ] || die "代码里没有 magnet_harvester/main.py"
[ -f "$STAGE/pyproject.toml" ] || die "代码里没有 pyproject.toml"
[ -f "$STAGE/uv.lock" ] || die "代码里没有 uv.lock"
[ -f "$STAGE/requirements.txt" ] || die "代码里没有 requirements.txt"

# --source 默认记 local；要给镜像留下可追溯的 commit 就显式 --commit（或用 --git-ref 自动取）
if [ -n "$GIT_COMMIT_ARG" ]; then
  [[ "$GIT_COMMIT_ARG" =~ ^[0-9a-f]{7,40}$ ]] \
    || die "--commit 需要 7–40 位十六进制 commit SHA，收到：$GIT_COMMIT_ARG"
  COMMIT=$GIT_COMMIT_ARG
fi
rm -f -- "$STAGE/COMMIT"
printf '%s\n' "$COMMIT" > "$STAGE/COMMIT"

# ── 2. 落地目录与代码 ────────────────────────────────────────────────────────
step "2/8 落地代码与目录"
# fnOS 上有些目录 stat 出来是 000（实际可写）：先把根目录放开，再往下建
chmod 700 "$PREFIX" "$RUN"
# 从受管目录运行安装器时，回退会同时换回旧版检查工具。
CHECK_HELPER=$(mktemp "$RUN/check-health.XXXXXX")
cp "$SELF_DIR/lib_env.py" "$CHECK_HELPER"
snapshot_files
RESTORE_ON_ERROR=1
mkdir -p "$APP" "$CONFIG_DIR" "$DATA" "$LOGS" "$RUN" "$PREFIX/backup" "$PREFIX/venv"
# 给容器 uid1000 一个明确的 700（配置目录必须：界面保存要在里面建临时文件）
chmod 700 "$PREFIX" "$PREFIX/venv" "$CONFIG_DIR" "$PREFIX/data" "$PREFIX/logs" "$PREFIX/run" 2>/dev/null || true
chmod 700 "$DATA" "$RUN"; chmod 750 "$LOGS"
# 写入托管标记供 uninstall.sh 校验，防止误删非本服务目录
printf 'managed-by=qb-nas-install\n' > "$PREFIX/.qb-nas-managed"
chmod 644 "$PREFIX/.qb-nas-managed" 2>/dev/null || true
rm -f "$APP/Dockerfile"
cp -p "$SELF_DIR/docker/Dockerfile" "$APP/Dockerfile"
# 把安装器本身也放到 $PREFIX/deploy（之后重跑不用再从 Mac 传）
rsync -a --delete --exclude '导入包/' "$SELF_DIR/" "$PREFIX/deploy/"
chmod +x "$PREFIX/deploy/"*.sh "$PREFIX/deploy/"*.command "$PREFIX/deploy/lib_env.py" 2>/dev/null || true
for helper in uninstall.sh verify.sh; do
  [ -f "$SELF_DIR/$helper" ] && install -m 0755 "$SELF_DIR/$helper" "$PREFIX/$helper"
done
# 仓库根 .dockerignore 随代码直达 $APP/.dockerignore，不再单独复制已删除的 deploy/docker/dockerignore
rsync -a --delete --exclude '.git/' --exclude '.venv/' --exclude 'Dockerfile' \
  --exclude 'data/' --exclude 'logs/' --exclude '.env' "$STAGE/" "$APP/"
info "构建上下文 ${APP}（${COMMIT}）"

# ── 3. 配置：唯一事实源 <prefix>/config/.env（600）───────────────────────────
step "3/8 写配置（唯一事实源 ${ENV_FILE}，600）"
mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR" 2>/dev/null || true

# 旧部署有两处 .env（现实为准，两处都要收进来）：
#   · $PREFIX/.env     —— install.sh 写的，被 compose 的 env_file 注入进程环境
#   · $DATA/.env       —— 上一版 compose 的 ENV_FILE=/data/.env，界面「保存并测试」写这里
# 于是「界面写一份、进程读另一份」，重启就被盖回。迁移时三处按优先级合并：
#   已在 config/.env 的 > 界面写过的 /data/.env > install.sh 写的 $PREFIX/.env
# 最后把两处旧文件归档，避免再出现第二个事实源。
LEGACY_ENV="$PREFIX/.env"
LEGACY_DATA_ENV="$DATA/.env"
OLD_ENV=$(mktemp "$CONFIG_DIR/.env.old.XXXXXX")
{
  if [ -f "$ENV_FILE" ]; then cat "$ENV_FILE"; printf '\n'; fi
  if [ -f "$LEGACY_DATA_ENV" ]; then cat "$LEGACY_DATA_ENV"; printf '\n'; fi
  if [ -f "$LEGACY_ENV" ]; then cat "$LEGACY_ENV"; printf '\n'; fi
} > "$OLD_ENV"
chmod 600 "$OLD_ENV"
[ -s "$OLD_ENV" ] || : > "$OLD_ENV"
if [ -f "$LEGACY_DATA_ENV" ] || [ -f "$LEGACY_ENV" ]; then
  info "迁移旧配置：$([ -f "$LEGACY_DATA_ENV" ] && echo "$LEGACY_DATA_ENV ") $([ -f "$LEGACY_ENV" ] && echo "$LEGACY_ENV ")→ ${ENV_FILE}（值原样保留）"
fi

[ -f "$ENV_FILE" ] || : > "$ENV_FILE"
chmod 600 "$ENV_FILE"

# 老值一律「原样保留整行」：按候选文件优先级取第一个包含该键的文件中的最后一条匹配行，
# 严格遵循 dotenv 同文件末行覆盖语义，避免旧备份或首行空值覆盖最新值。
old_line() {
  local key=$1 candidate match
  for candidate in "$ENV_FILE" "$LEGACY_DATA_ENV" "$LEGACY_ENV"; do
    [ -f "$candidate" ] || continue
    match=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$candidate" 2>/dev/null | tail -n 1 || true)
    if [ -n "$match" ]; then
      printf '%s\n' "$match"
      return 0
    fi
  done
}
# 取第一个「非空」值：按 config/.env > /data/.env > $PREFIX/.env 顺序解析，避免空行触发轮换
old_value() {
  python3 "$SELF_DIR/lib_env.py" get-first-nonempty "$1" \
    "$ENV_FILE" "$LEGACY_DATA_ENV" "$LEGACY_ENV" 2>/dev/null || true
}
keep_or() { # $1=键 $2=文件里没有时的默认行
  local line
  line=$(old_line "$1")
  if [ -n "$line" ]; then printf '%s\n' "$line"; else printf '%s\n' "$2"; fi
}
managed_or() { # $1=键 $2=显式值（空=沿用旧值）$3=默认行
  if [ -n "$2" ]; then
    python3 "$SELF_DIR/lib_env.py" format "$1" "$2"
  else
    keep_or "$1" "$3"
  fi
}

# API Key：显式给了才换；只有首次生成或 --rotate-key 才生成并回显一次（幂等重装绝不轮换也不再打印明文）
OLD_KEY=$(old_value API_KEY)
KEY_GENERATED=0
[ -n "$API_KEY" ] || API_KEY="$OLD_KEY"
if [ -z "$API_KEY" ] || [ "$ROTATE_KEY" = "1" ]; then
  API_KEY=$(python3 -c 'import secrets;print(secrets.token_hex(24))')
  KEY_GENERATED=1
  [ "$ROTATE_KEY" = "1" ] && info "已按要求重新生成 API Key"
fi
[ ${#API_KEY} -ge 24 ] || die "API Key 太短（至少 24 字符）"

# fake-IP（mihomo/Clash）：域名解析到 198.18.0.0/15，SSRF 校验必须放行这一段，
# 否则所有公开网址都会被判「不安全」。显式 > 旧值 > 现场探测。
if [ -z "$ALLOW_FAKE_IP" ]; then ALLOW_FAKE_IP=$(old_value CRAWLER_ALLOW_FAKE_IP); fi
if [ -z "$ALLOW_FAKE_IP" ]; then
  if host_resolves_fake_ip; then
    ALLOW_FAKE_IP=1
    info "探测到 fake-IP（example.com → 198.18.0.0/15）：CRAWLER_ALLOW_FAKE_IP=1"
  else
    ALLOW_FAKE_IP=0
  fi
fi

NEW_ENV=$(mktemp "$CONFIG_DIR/.env.new.XXXXXX")
umask 077
{
  cat <<ENV_HEAD
# qb-nas 中心服务 · 配置唯一事实源（${MODE_NAME}）
#
# 位置    ${ENV_FILE}（600；容器内 /config/.env）
# 谁写    Web UI「保存并测试」；deploy/install.sh（幂等合并：只补缺，不改已有值）
# 谁读    容器启动（ENV_FILE=/config/.env；compose 把 config/ 目录挂到 /config）
# 优先级  本文件 > 进程环境 > 内置默认
#         例外：SERVICE_HOST / SERVICE_PORT / STORE_DB_PATH 由 compose 钉死（部署键）
# 别用 compose 的 env_file / -e 注入这里的键：那会让启动值盖回界面写入（重启回滚）。
# 改完生效：docker compose -f ${COMPOSE} --project-name ${PROJECT} up -d
ENV_HEAD
  printf '\n# 鉴权（Mac 代理用；不轮换）\n'
  python3 "$SELF_DIR/lib_env.py" format API_KEY "$API_KEY"
  printf '\n# 存储：容器内 /data ← %s（/vol3，持久）\n' "$DATA"
  keep_or STORE_BACKEND 'STORE_BACKEND=sqlite'
  printf '\n# 取页：公开页 HTTP 优先；只收 4K（2160p/4K/UHD）；旧空值由代码回落到 4K\n'
  keep_or CRAWLER_HTTP_FIRST 'CRAWLER_HTTP_FIRST=true'
  keep_or CRAWLER_ALLOWED_RESOLUTIONS 'CRAWLER_ALLOWED_RESOLUTIONS=2160p,4k,uhd'
  printf 'CRAWLER_ALLOW_FAKE_IP=%s\n' "$ALLOW_FAKE_IP"
  keep_or CRAWLER_MAX_DEPTH 'CRAWLER_MAX_DEPTH=2'
  keep_or CRAWLER_TIMEOUT 'CRAWLER_TIMEOUT=30'
  keep_or CRAWLER_PER_HOST_CONCURRENCY 'CRAWLER_PER_HOST_CONCURRENCY=4'
  printf '\n# 日志：统一 stdout → docker logs（compose 里 20MB×5 轮转）\n'
  keep_or LOG_FILE 'LOG_FILE='
  keep_or LOG_LEVEL "LOG_LEVEL=${LOG_LEVEL}"
  printf '\n# 飞牛下载中心 Aria2 桥接（可空：只影响下载，不影响入库）\n'
  managed_or ARIA2_RPC_URL "$ARIA2_RPC_URL" 'ARIA2_RPC_URL='
  managed_or ARIA2_SAVE_PATH "$ARIA2_SAVE_PATH" 'ARIA2_SAVE_PATH='
  managed_or ARIA2_SECRET "$ARIA2_SECRET" 'ARIA2_SECRET='

  # 模板之外的键：原样保留（用户手加的实验开关不该被重装吃掉）
  EXTRA_KEYS=""
  while IFS= read -r key; do
    [ -n "$key" ] || continue
    # 旧版键（2026-11 清理）：QBIT_* 与 CRAWLER_CONCURRENCY 已从 Settings 移除；
    # 写回会触发 extra=forbid 启动失败。
    case "$key" in
      QBIT_*|CRAWLER_CONCURRENCY) continue ;;
    esac
    case "$key" in
      API_KEY|STORE_BACKEND|CRAWLER_HTTP_FIRST|CRAWLER_ALLOWED_RESOLUTIONS|CRAWLER_ALLOW_FAKE_IP|CRAWLER_MAX_DEPTH|CRAWLER_TIMEOUT|CRAWLER_PER_HOST_CONCURRENCY|LOG_FILE|LOG_LEVEL|ARIA2_RPC_URL|ARIA2_SAVE_PATH|ARIA2_SECRET|SERVICE_HOST|SERVICE_PORT|STORE_DB_PATH|ENV_FILE)
        continue ;;
    esac
    [ -z "$EXTRA_KEYS" ] && printf '\n# 以下键不在模板里：安装脚本原样保留\n'
    EXTRA_KEYS=1
    if [ "$key" = "TRUSTED_PROXY_IPS" ]; then
      old_proxy_val=$(old_value TRUSTED_PROXY_IPS)
      sanitized_proxy_val=""
      if ! sanitized_proxy_val=$(python3 "$SELF_DIR/lib_env.py" sanitize-trusted-proxies "$old_proxy_val"); then
        warn "旧配置 TRUSTED_PROXY_IPS=${old_proxy_val} 包含不安全或非法条目，升级已自动清洗为：${sanitized_proxy_val:-（空）}"
        python3 "$SELF_DIR/lib_env.py" format TRUSTED_PROXY_IPS "$sanitized_proxy_val"
        continue
      fi
    fi
    old_line "$key"
  done < <(python3 "$SELF_DIR/lib_env.py" list-keys "$OLD_ENV" 2>/dev/null || true)
} > "$NEW_ENV"
umask 022
chmod 600 "$NEW_ENV"

if cmp -s "$NEW_ENV" "$ENV_FILE"; then
  info "配置未变：$ENV_FILE"
  rm -f "$NEW_ENV"
else
  # 只轮换自动备份，保留迁移归档。路径中的空格不可拆分。
  python3 - "$ENV_FILE" "$PREFIX/backup" <<'PY'
import shutil, sys, tempfile, time
from pathlib import Path

folder = Path(sys.argv[2])
with tempfile.NamedTemporaryFile(dir=folder, prefix=time.strftime("env-%Y%m%d-%H%M%S-"), suffix=".bak", delete=False) as out:
    with open(sys.argv[1], "rb") as current:
        shutil.copyfileobj(current, out)
archives = sorted(p for p in folder.glob("env-[0-9]*.bak") if not p.is_symlink() and p.is_file())
for old in archives[:-3]:
    old.unlink()
PY
  mv -f "$NEW_ENV" "$ENV_FILE"
  info "配置已更新：$ENV_FILE"
fi
rm -f "$OLD_ENV"

# 落盘自检：用容器运行用户的身份，在这块盘上做一次 tmp + rename
PROBE=$(mktemp -d "$CONFIG_DIR/.write-probe.XXXXXX")
if : > "$PROBE/start" && mv "$PROBE/start" "$PROBE/done"; then
  info "落盘自检：config/ 可写"
else
  rm -rf -- "$PROBE"
  die "config/ 目录不可写"
fi
rm -rf -- "$PROBE"
umask 077
printf '%s\n' "$API_KEY" > "$PREFIX/api-key.txt"; chmod 600 "$PREFIX/api-key.txt"
umask 022

# 权限/属主：容器以 1000:1001 写这个目录，对不上就是当初那条 Permission denied
CFG_MODE=$(stat -c %a "$ENV_FILE"); CFG_UID=$(stat -c %u "$ENV_FILE"); CFG_GID=$(stat -c %g "$ENV_FILE")
DIR_MODE=$(stat -c %a "$CONFIG_DIR")
[ "$CFG_MODE" = "600" ] || die "配置文件权限 ${CFG_MODE}，必须是 600（里面有 API Key 与 RPC 密钥）"
if [ "$CFG_UID" != "$CONTAINER_UID" ] || [ "$CFG_GID" != "$CONTAINER_GID" ]; then
  warn "配置属主 ${CFG_UID}:${CFG_GID}，容器运行用户 ${CONTAINER_UID}:${CONTAINER_GID}：界面保存会 Permission denied"
  warn "修：sudo chown -R ${CONTAINER_UID}:${CONTAINER_GID} ${CONFIG_DIR}"
fi
info "配置 ${ENV_FILE} · ${CFG_MODE} ${CFG_UID}:${CFG_GID} · 目录 ${DIR_MODE} · Key 存 $PREFIX/api-key.txt"

archive_legacy_envs() {
  local legacy archive
  for legacy in "$LEGACY_ENV" "$LEGACY_DATA_ENV"; do
    [ -f "$legacy" ] || continue
    archive="$PREFIX/backup/env-legacy-$(basename "$(dirname "$legacy")")-$(date +%Y%m%d-%H%M%S).bak"
    mv -f "$legacy" "$archive" 2>/dev/null || continue
    chmod 600 "$archive" 2>/dev/null || true
    info "旧配置已归档：$legacy → ${archive}（不再参与运行）"
  done
}

# ── 4. compose.yaml ──────────────────────────────────────────────────────────
step "4/8 生成 compose.yaml"
# 构建源要「粘住」：--build-arg 变化会让 RUN pip install 整层缓存失效，
# 每次重建都重下 ~200MB（实测在这台 NAS 上多花 10–20 分钟）。
# 优先级：显式参数（含 --pypi-index ""）> 上次生成的 compose 里那个值 > 环境变量 > 阿里云默认。
if [ "$PYPI_INDEX_SET" = "0" ]; then
  if [ -z "$PYPI_INDEX" ] && [ -f "$COMPOSE" ]; then
    PYPI_INDEX=$(sed -n 's/^ *PYPI_INDEX: "\(.*\)"$/\1/p' "$COMPOSE" 2>/dev/null | head -1)
  fi
  [ -n "${PYPI_INDEX:-}" ] || PYPI_INDEX=${QB_NAS_PYPI_INDEX:-https://mirrors.aliyun.com/pypi/simple/}
fi
[ -n "$PYPI_INDEX" ] && dim "构建源 $PYPI_INDEX" || dim "构建源 PyPI 官方直连（PYPI_INDEX 为空）"
# 容器 DNS 优先级：显式 --dns / QB_NAS_CONTAINER_DNS（前置已校验，含显式空串清空）> 上次 compose 已钉死的 dns >
# 宿主机启用分流 DNS（宿主机自身 IPv4 解析不返回 fake-IP，但 CRAWLER_ALLOW_FAKE_IP=1 期望走透明网关 fake-IP）时自动探测默认网关。
if [ "$CONTAINER_DNS_SET" = "0" ]; then
  if [ -f "$COMPOSE" ]; then
    CONTAINER_DNS=$(python3 "$SELF_DIR/lib_env.py" extract-compose-dns "$COMPOSE" 2>/dev/null || true)
  fi
  if [ -z "$CONTAINER_DNS" ] && [ "$ALLOW_FAKE_IP" = "1" ] && ! host_resolves_fake_ip; then
    GW_IP=$(default_gw || true)
    if [ -n "$GW_IP" ]; then
      CONTAINER_DNS=$(python3 "$SELF_DIR/lib_env.py" sanitize-dns "$GW_IP" 2>/dev/null || true)
    fi
  fi
fi
[ -n "$CONTAINER_DNS" ] && dim "容器 DNS $CONTAINER_DNS"
python3 "$SELF_DIR/lib_env.py" render-compose "$SELF_DIR/compose.yaml.tpl" "$COMPOSE" \
  "PROJECT=$PROJECT" \
  "APP=$APP" \
  "IMAGE=$IMAGE" \
  "CONTAINER=$CONTAINER" \
  "CONFIG_DIR=$CONFIG_DIR" \
  "PREFIX=$PREFIX" \
  "BIND_IP=$BIND_IP" \
  "HOST_PORT=$HOST_PORT" \
  "DATA_DIR=$DATA" \
  "LOG_DIR=$LOGS" \
  "PYPI_INDEX=$PYPI_INDEX" \
  "WITH_BROWSER=$WITH_BROWSER" \
  "GIT_COMMIT=$COMMIT" \
  "CONTAINER_DNS=$CONTAINER_DNS"
chmod 640 "$COMPOSE"
# 备用 compose（界面不能构建时用）：官方镜像 + 首次启动装依赖
python3 "$SELF_DIR/lib_env.py" render-compose "$SELF_DIR/docker/compose.nobuild.yaml" "$PREFIX/compose.nobuild.yaml" \
  "PREFIX=$PREFIX" \
  "APP=$APP" \
  "CONFIG_DIR=$CONFIG_DIR" \
  "DATA_DIR=$DATA" \
  "LOG_DIR=$LOGS" \
  "BIND_IP=$BIND_IP" \
  "HOST_PORT=$HOST_PORT" \
  "PROJECT=$PROJECT" \
  "CONTAINER=$CONTAINER" \
  "PYPI_INDEX=$PYPI_INDEX" \
  "CONTAINER_DNS=$CONTAINER_DNS"
chmod 640 "$PREFIX/compose.nobuild.yaml"
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  docker compose -f "$COMPOSE" --project-name "$PROJECT" config >/dev/null \
    || die "生成的 compose.yaml 不合法（${COMPOSE}）"
else
  warn "跳过 docker compose config 校验（宿主机未安装 docker compose）"
fi
info "$COMPOSE"

clear_upgrade_backups() {
  if [ -n "$PRE_UPGRADE_ROOT" ]; then
    rm -rf -- "$PRE_UPGRADE_ROOT"
    PRE_UPGRADE_ROOT=""
  fi
}

compose_health_base() {
  local compose_file=$1
  [ -f "$compose_file" ] || return 1
  python3 -c '
import re, sys
text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
m = re.search(r"^\s*-\s*[\"\x27]?([0-9.]+):([0-9]+):8899[\"\x27]?\s*$", text, re.M)
if m:
    ip, port = m.group(1), m.group(2)
    host = "127.0.0.1" if ip == "0.0.0.0" else ip
    print(f"http://{host}:{port}")
    sys.exit(0)
m2 = re.search(r"^\s*-\s*[\"\x27]?([0-9]+):8899[\"\x27]?\s*$", text, re.M)
if m2:
    print(f"http://127.0.0.1:{m2.group(1)}")
    sys.exit(0)
sys.exit(1)
' "$compose_file" 2>/dev/null
}

wait_for_business() {
  local url="$1" limit="$2" deadline=$((SECONDS + $2)) i remaining
  for ((i=0; i<limit; i++)); do
    remaining=$((deadline - SECONDS))
    (( remaining > 0 )) || break
    if curl -fsS --max-time "$((remaining < 3 ? remaining : 3))" -w '\n%{http_code}' "$url" 2>/dev/null \
        | python3 "${CHECK_HELPER:-$SELF_DIR/lib_env.py}" check-health; then
      return 0
    fi
    (( i+1 < limit && SECONDS < deadline )) || break
    sleep 1
  done
  return 1
}

rollback_upgrade() {
  local reason=$1
  local mode=${2:-full}
  [ -n "$PRE_UPGRADE_ROOT" ] || return 1
  if [ "$mode" = "files-only" ]; then
    warn "${reason}：仅回滚升级前的代码、配置与 compose（保留仍在服务的旧容器）"
  else
    warn "${reason}：尝试成套回滚升级前的代码、配置、compose 与镜像${OLD_IMAGE_ID:+（${OLD_IMAGE_ID:7:12}）}"
  fi
  restore_files || return 1
  if [ "$mode" = "files-only" ]; then
    info "已恢复升级前的代码、配置与 compose（旧容器未重启）"
    return 0
  fi
  if [ -n "$OLD_IMAGE_ID" ] && [ -f "$COMPOSE" ]; then
    local rolled=0 rollback_base rollback_health_url
    rollback_base=$(compose_health_base "$COMPOSE" || true)
    if [ -n "$rollback_base" ]; then
      rollback_health_url="${rollback_base}/api/health"
    else
      rollback_health_url="$HEALTH_URL"
    fi
    if docker tag "$OLD_IMAGE_ID" "$IMAGE" >>"$RUN/rollback.log" 2>&1 \
      && docker compose -f "$COMPOSE" --project-name "$PROJECT" up -d --force-recreate >>"$RUN/rollback.log" 2>&1; then
      if wait_for_business "$rollback_health_url" 60; then
        rolled=1
      fi
    fi
    if [ "$rolled" = "1" ]; then
      info "已成套回滚至升级前镜像与配置（${rollback_health_url} 已恢复）"
      return 0
    fi
    warn "回滚后未确认业务就绪。旧镜像 ID ${OLD_IMAGE_ID} 还在，手动回切：docker tag ${OLD_IMAGE_ID} ${IMAGE} && docker compose -f ${COMPOSE} --project-name ${PROJECT} up -d --force-recreate"
    return 1
  fi
  return 1
}

# ── 5. 构建 + 启动 ──────────────────────────────────────────────────────────
step "5/8 构建镜像并启动（首次 3–8 分钟，取决于拉基础镜像）"
RESTORE_ON_ERROR=0
OLD_IMAGE_ID=""
if [ "$START" = "1" ] && [ "$DOCKER_OK" = "1" ]; then
  BUILD_LOG="$RUN/build.log"
  UP_LOG="$RUN/up.log"
  # 升级前记下镜像 ID：新 tag 会覆盖旧 tag，但旧镜像层还在，构建/启动/健康检查失败时回切
  OLD_IMAGE_ID=$(docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true)
  if docker compose -f "$COMPOSE" --project-name "$PROJECT" build --progress plain >"$BUILD_LOG" 2>&1; then
    tail -n 6 "$BUILD_LOG" | sed 's/^/  /'
  else
    tail -n 40 "$BUILD_LOG" | sed 's/^/  /'
    rollback_upgrade "镜像构建失败" "files-only" || warn "未能确认升级前文件恢复完整"
    die "镜像构建失败，完整日志 $BUILD_LOG"
  fi
  if docker compose -f "$COMPOSE" --project-name "$PROJECT" up -d --remove-orphans >"$UP_LOG" 2>&1; then
    sed 's/^/  /' "$UP_LOG"
  else
    sed 's/^/  /' "$UP_LOG" >&2
    rollback_upgrade "容器启动失败" "full" || warn "未能确认原服务恢复"
    die "容器启动失败，完整日志 $UP_LOG"
  fi
else
  info "跳过构建/启动（$([ "$DOCKER_OK" = "1" ] && echo "--no-start" || echo "没有 docker 权限")）"
fi

# ── 6. 健康检查 ─────────────────────────────────────────────────────────────
step "6/8 健康检查"
if [ "$START" = "1" ] && [ "$DOCKER_OK" = "1" ]; then
  ok=0
  for _ in $(seq 1 90); do
    if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1 \
      || curl -fsS --max-time 3 "http://$URL_HOST:$HOST_PORT/api/v1/health" >/dev/null 2>&1; then
      ok=1; break
    fi
    st=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo missing)
    [ "$st" = "exited" ] || [ "$st" = "missing" ] && break
    sleep 1
  done
  if [ "$ok" != "1" ]; then
    printf '\n%s✗ 容器没起来。最近日志：%s\n' "$c_err" "$c_0" >&2
    docker logs --tail 80 "$CONTAINER" 2>&1 | sed 's/^/  /' >&2 || true
    if rollback_upgrade "新镜像健康检查未通过" "full" && [ -n "$OLD_IMAGE_ID" ]; then
      die "新镜像健康检查未通过，已回滚到升级前的镜像与配置（旧服务已恢复）。新版本排查：docker logs ${CONTAINER}（回滚日志 $RUN/rollback.log）"
    fi
    die "排查：docker logs ${CONTAINER}；构建日志 $RUN/build.log"
  fi
  if wait_for_business "$HEALTH_URL" 15; then
    clear_upgrade_backups
    info "服务、下载中心和分类器均已就绪"
  else
    BUSINESS_PENDING=1
    warn "服务已响应，未确认下载中心和分类器就绪，请复查 $HEALTH_URL"
  fi
  HC=$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || echo unknown)
  info "容器 $CONTAINER · $(docker inspect -f '{{.State.Status}}' "$CONTAINER") · health=$HC"
  archive_legacy_envs
else
  info "跳过健康检查（构建/启动未执行）"
  archive_legacy_envs
fi

# ── 7. 结果 ─────────────────────────────────────────────────────────────────
step "7/8 结果"
DISPLAY_HOST="$BIND_IP"
if [ "$DISPLAY_HOST" = "0.0.0.0" ]; then
  DISPLAY_HOST=$(lan_ip || echo "127.0.0.1")
fi
if [ "$DOCKER_OK" = "1" ]; then
  IS_LIVE=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo 'not-running')
  RESTART_POLICY=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$CONTAINER" 2>/dev/null || echo '?')
else
  IS_LIVE='未启动（没有 docker 权限）'; RESTART_POLICY='unless-stopped（配置已写好）'
fi
DB_SIZE=$(du -h "$DATA/magnet_items.db" 2>/dev/null | cut -f1 || true)
umask 077
cat > "$PREFIX/部署信息.txt" <<INFO_EOF
qb-nas 中心服务 · 部署信息（$MODE_NAME · $(date '+%Y-%m-%d %H:%M:%S')）
------------------------------------------------------------
Web UI    http://$DISPLAY_HOST:$HOST_PORT/
健康      http://$DISPLAY_HOST:$HOST_PORT/api/health
API Key   见 $PREFIX/api-key.txt（600），Mac 代理第一次配置时粘贴
根目录    ${PREFIX}（存储空间 3 /vol3）
配置      ${ENV_FILE}（600 · 唯一事实源：界面写/脚本写/容器读都是这一份）
代码      ${APP}（${COMMIT}）
数据      $DATA/magnet_items.db（容器内 /data）
镜像      ${IMAGE}（层在 /vol3/docker）
容器      ${CONTAINER}（restart=${RESTART_POLICY}）
日志      docker logs -f ${CONTAINER}（20MB×5 轮转）
compose   $COMPOSE

常用命令（在 NAS 上）：
  docker ps --filter name=$CONTAINER         # 看容器
  docker logs --tail 100 -f $CONTAINER       # 跟日志
  docker compose -f $COMPOSE --project-name $PROJECT restart
  bash $PREFIX/uninstall.sh                  # 卸载（保留数据）
  bash $PREFIX/uninstall.sh --purge --yes    # 卸载并删数据

以后更新代码：重跑 $PREFIX/deploy/install.sh（幂等，保留 Key 和数据）
INFO_EOF
chmod 600 "$PREFIX/部署信息.txt"
umask 022
if [ "$BUSINESS_PENDING" = "1" ]; then
  warn "部署尚未通过业务校验，保留当前容器供排查"
  exit 4
fi

printf '\n%s┌────────────────────────────────────────────────────────────┐%s\n' "$c_ok" "$c_0"
if [ "$START" = "1" ] && [ "$DOCKER_OK" = "1" ]; then
  printf '%s│%s 装好了：%s\n' "$c_ok" "$c_0" "$MODE_NAME"
else
  printf '%s│%s 文件已摆好（容器未启动）：%s\n' "$c_ok" "$c_0" "$MODE_NAME"
fi
printf '%s│%s 地址    http://%s:%s/\n' "$c_ok" "$c_0" "$DISPLAY_HOST" "$HOST_PORT"
printf '%s│%s 健康    %s\n' "$c_ok" "$c_0" "$HEALTH_URL"
printf '%s│%s 容器    %s（status=%s · restart=%s）\n' "$c_ok" "$c_0" "$CONTAINER" "$IS_LIVE" "$RESTART_POLICY"
printf '%s│%s 配置    %s（600，重建/重启都不丢）\n' "$c_ok" "$c_0" "$ENV_FILE"
printf '%s│%s 数据    %s/magnet_items.db%s\n' "$c_ok" "$c_0" "$DATA" "${DB_SIZE:+（${DB_SIZE}）}"
printf '%s│%s 日志    docker logs -f %s\n' "$c_ok" "$c_0" "$CONTAINER"
printf '%s│%s Key     %s/api-key.txt（600）\n' "$c_ok" "$c_0" "$PREFIX"
printf '%s└────────────────────────────────────────────────────────────┘%s\n' "$c_ok" "$c_0"
if [ "$KEY_GENERATED" = "1" ]; then
  printf '\n  %s这次生成的 API Key（仅首次生成或 --rotate-key 时显示一次，已存 api-key.txt）：%s\n  %s%s%s\n' "$c_dim" "$c_0" "$c_ok" "$API_KEY" "$c_0"
else
  printf '\n  %s沿用已有 API Key（见 %s/api-key.txt，幂等升级不回显明文）%s\n' "$c_dim" "$PREFIX" "$c_0"
fi
if [ "$DOCKER_OK" != "1" ]; then
  cat >&2 <<EOF

  文件都摆好了，还差容器这一步。二选一：

  A. 给权限后一条命令（会构建镜像并起容器）：
       sudo usermod -aG docker "$USER"     # 或 fnOS 网页把当前用户勾进 docker 组
       # 重新登录 SSH 后：
       bash $PREFIX/deploy/install.sh

  B. 不动权限，去 fnOS 的 Docker 界面导入：
       · 项目/Compose 新建，粘贴 $PREFIX/compose.yaml（能构建时直接构建）
       · 界面不能构建时，改用 $PREFIX/compose.nobuild.yaml（官方 python 镜像 + 首次启动装依赖）
       · 数据目录 ${DATA}，端口 $HOST_PORT:8899，重启策略 unless-stopped
       · API Key 在 $PREFIX/api-key.txt
EOF
  exit 3
fi

printf '\n  部署信息 ${PREFIX}/部署信息.txt\n\n'
