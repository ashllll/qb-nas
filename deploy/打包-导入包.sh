#!/usr/bin/env bash
# ============================================================================
# 生成「给 NAS Docker 界面导入」的压缩包（没有 docker 权限时的备用路径）
#
#   用法：QB_NAS_BIND_IP=192.0.2.10 bash deploy/打包-导入包.sh
#   产出：deploy/导入包/qb-nas-import-<日期>.tar.gz
#   特性（P1-23 / P1-27）：
#     · 用 git archive HEAD 取干净源码（天然排除 291MB qb-nas/ 与私密目录）
#     · 复用仓库根 .dockerignore 与独立 compose.prebuilt.yaml.tpl（告别 awk 删行与 0.0.0.0）
#     · 使用 docker buildx --platform linux/amd64 --load 产出兼容 x86_64 NAS 的镜像 tar
# ============================================================================
set -Eeuo pipefail
SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
APP_ROOT=$(cd "$SELF_DIR/.." && pwd)
OUT="${QB_NAS_PACK_OUT:-$SELF_DIR/导入包}"
BIND_IP="${QB_NAS_BIND_IP:-}"
HOST_PORT="${QB_NAS_PORT:-8899}"
PLATFORM="${QB_NAS_DOCKER_PLATFORM:-linux/amd64}"
if [ -n "${PYPI_INDEX+x}" ]; then
  :
elif [ -n "${QB_NAS_PYPI_INDEX+x}" ]; then
  PYPI_INDEX="$QB_NAS_PYPI_INDEX"
else
  PYPI_INDEX="https://mirrors.aliyun.com/pypi/simple/"
fi
STAMP=$(date +%Y%m%d-%H%M)
WORK=$(mktemp -d "${TMPDIR:-/tmp}/qb-nas-import.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

case "$BIND_IP" in
  ""|"0.0.0.0"|*[!0-9.]*)
    echo "✗ 请通过 QB_NAS_BIND_IP 指定 NAS 局域网 IPv4 地址（禁止 0.0.0.0），收到：${BIND_IP:-空}" >&2
    exit 1
    ;;
esac

case "$HOST_PORT" in
  ''|*[!0-9]*)
    echo "✗ 非法的 QB_NAS_PORT：${HOST_PORT:-空}（必须为 1–65535 整数）" >&2
    exit 1
    ;;
esac
if [ "$HOST_PORT" -lt 1 ] || [ "$HOST_PORT" -gt 65535 ]; then
  echo "✗ QB_NAS_PORT 超出范围：${HOST_PORT}（必须为 1–65535 整数）" >&2
  exit 1
fi

B="$WORK/qb-nas"
mkdir -p "$B/app" "$B/config" "$B/data" "$B/logs" "$B/backup" "$B/venv"
chmod 755 "$B/venv"
printf 'managed-by=qb-nas-import\n' > "$B/.qb-nas-managed"
chmod 644 "$B/.qb-nas-managed"

echo "▶ 收代码（git archive HEAD）"
if command -v git >/dev/null 2>&1 && git -C "$APP_ROOT" rev-parse --verify HEAD >/dev/null 2>&1; then
  git -C "$APP_ROOT" archive HEAD | tar -C "$B/app" -xf -
else
  rsync -a --exclude '.git/' --exclude '.venv/' --exclude 'node_modules/' --exclude '__pycache__/' \
    --exclude '.pytest_cache/' --exclude '.ruff_cache/' --exclude 'tests/' --exclude 'mac_agent/' \
    --exclude 'docs/' --exclude 'doc/' --exclude '.env' --exclude '.env.*' --exclude 'data/' \
    --exclude 'logs/' --exclude 'qb-nas/' --exclude 'deploy/导入包/' --exclude '.agents/' --exclude '.planning/' \
    "$APP_ROOT/" "$B/app/"
fi
cp "$SELF_DIR/docker/Dockerfile" "$B/app/Dockerfile"
cp "$APP_ROOT/.dockerignore" "$B/app/.dockerignore"
find "$B/app" -type d -exec chmod 755 {} +
find "$B/app" -type f -exec chmod 644 {} +
find "$B/app" -type f \( -name '*.sh' -o -name '*.command' \) -exec chmod 755 {} +

DEPLOY_PREFIX=${QB_NAS_PREFIX:-/opt/qb-nas}
CONTAINER_DNS=${QB_NAS_CONTAINER_DNS:-}
echo "▶ 生成预构建 compose（绑定局域网 ${BIND_IP}:${HOST_PORT}）"
python3 "$SELF_DIR/lib_env.py" render-compose "$SELF_DIR/compose.prebuilt.yaml.tpl" "$B/compose.yaml" \
  "PROJECT=qb-nas" \
  "IMAGE=qb-nas-center:local" \
  "CONTAINER=qb-nas-center" \
  "CONFIG_DIR=${DEPLOY_PREFIX}/config" \
  "DATA_DIR=${DEPLOY_PREFIX}/data" \
  "LOG_DIR=${DEPLOY_PREFIX}/logs" \
  "BIND_IP=$BIND_IP" \
  "HOST_PORT=$HOST_PORT" \
  "CONTAINER_DNS=$CONTAINER_DNS"

python3 "$SELF_DIR/lib_env.py" render-compose "$SELF_DIR/docker/compose.nobuild.yaml" "$B/compose.nobuild.yaml" \
  "PREFIX=${DEPLOY_PREFIX}" \
  "APP=${DEPLOY_PREFIX}/app" \
  "CONFIG_DIR=${DEPLOY_PREFIX}/config" \
  "DATA_DIR=${DEPLOY_PREFIX}/data" \
  "LOG_DIR=${DEPLOY_PREFIX}/logs" \
  "BIND_IP=$BIND_IP" \
  "HOST_PORT=$HOST_PORT" \
  "PROJECT=qb-nas" \
  "CONTAINER=qb-nas-center" \
  "PYPI_INDEX=$PYPI_INDEX" \
  "CONTAINER_DNS=$CONTAINER_DNS"

cat > "$B/config/.env.template" <<ENVT
# 配置唯一事实源：${DEPLOY_PREFIX}/config/.env（600）
# 界面写它、容器读它；SERVICE_HOST/SERVICE_PORT/STORE_DB_PATH 由 compose 钉死，不在这里。
API_KEY=在这里填一个随机串（至少 24 位，例如 openssl rand -hex 24 的结果）
STORE_BACKEND=sqlite
CRAWLER_HTTP_FIRST=true
CRAWLER_ALLOWED_RESOLUTIONS=2160p,4k,uhd
CRAWLER_MAX_DEPTH=2
CRAWLER_TIMEOUT=30
CRAWLER_PER_HOST_CONCURRENCY=4
# 局域网 DNS 走 mihomo/Clash fake-IP（域名→198.18.0.0/15）时必须为 1，
# 否则所有公开网址都会被判「不安全」。没有 fake-IP 就填 0。
CRAWLER_ALLOW_FAKE_IP=1
LOG_FILE=
LOG_LEVEL=INFO
# 飞牛下载中心 Aria2 桥接：密钥仅保存在服务端
ARIA2_RPC_URL=http://${BIND_IP}:6800/jsonrpc
ARIA2_SECRET=
ARIA2_SAVE_PATH=
ENVT

cat > "$B/导入说明.md" <<'DOC'
# 在 NAS 的 Docker 界面导入（无 SSH/docker 权限时）

1. 把这个目录整个放到 NAS 的数据目录（环境变量 `QB_NAS_PREFIX`，默认 `/opt/qb-nas`）：
   `<QB_NAS_PREFIX>/`（`app/`、`config/`、`data/`、`logs/`、`compose.yaml` 都在这一层）。
2. 复制 `config/.env.template` 为 `config/.env`，`chmod 600`；并修正持久目录属主与容器运行用户（`1000:1001`）一致：
   ```bash
   sudo chown -R 1000:1001 <QB_NAS_PREFIX>/config <QB_NAS_PREFIX>/data <QB_NAS_PREFIX>/logs <QB_NAS_PREFIX>/venv
   ```
   把 `API_KEY=` 填成一个随机串（24 位以上），`ARIA2_SECRET=` 填 aria2bridge 的 RPC 密钥。
   **如果 `<QB_NAS_PREFIX>/config/.env` 已经存在，直接用现有的，不要覆盖。**
3. 打开 fnOS 的 Docker 管理界面：
   - 有 `qb-nas-center-image.tar`：先在「镜像 → 导入」里导入它（linux/amd64 架构）；
   - 「项目 / Compose」→ 新建项目，名称 `qb-nas`，粘贴 `compose.yaml`（预构建版，无 `build:` 段）；
   - 若只能用官方 python 镜像：先 `mkdir -p <NAS_DATA_ROOT>/qb-nas/venv`（属主 <NAS_USER>），再用 `compose.nobuild.yaml`。
4. 启动后访问 `http://<NAS-LAN-IP>:8899/api/health`（返回 `{"healthy":true,...}`）或 `/api/v1/health`（返回 `{"ok":true,...}`）就成。
DOC

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  echo "▶ 构建并导出 ${PLATFORM} 镜像（docker buildx）"
  COMMIT=$(git -C "$APP_ROOT" rev-parse --short=12 HEAD 2>/dev/null || echo unknown)
  docker buildx build \
    --platform "$PLATFORM" \
    --load \
    --build-arg "PYPI_INDEX=$PYPI_INDEX" \
    --build-arg "GIT_COMMIT=$COMMIT" \
    -t qb-nas-center:local \
    "$B/app"
  docker save qb-nas-center:local -o "$B/qb-nas-center-image.tar"
else
  echo "  （本机没有可用的 docker，跳过镜像导出：推荐直接使用 GHCR 预构建多架构镜像或在 NAS 构建）"
fi

mkdir -p "$OUT"
TAR="$OUT/qb-nas-import-$STAMP.tar.gz"
tar -C "$WORK" -czf "$TAR" qb-nas
echo
echo "✓ 导入包：$TAR"
ls -lh "$TAR"
