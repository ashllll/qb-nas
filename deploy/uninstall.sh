#!/usr/bin/env bash
# ============================================================================
# qb-nas 中心服务 · 容器化卸载
#
#   默认：停容器、删 compose 项目与镜像、删程序；保留 数据/日志/API Key。
#   --purge --yes：连 /vol3/1000/qb-nas 整个目录一起删。
#
#   NAS： bash /vol3/1000/qb-nas/uninstall.sh [--purge --yes]
#   Mac： 双击 deploy/卸载.command / 卸载并删除数据.command
# ============================================================================
set -Eeuo pipefail
PREFIX=${QB_NAS_PREFIX:-/opt/qb-nas}
PROJECT=qb-nas
CONTAINER=qb-nas-center
IMAGE=qb-nas-center:local
PURGE=0
YES=0
ALLOW_ANY_DISK=0
c_ok=$'\033[32m'; c_warn=$'\033[33m'; c_err=$'\033[31m'; c_0=$'\033[0m'
[ -t 1 ] || { c_ok=""; c_warn=""; c_err=""; c_0=""; }
step() { printf '\n%s▶ %s%s\n' "$c_ok" "$*" "$c_0"; }
info() { printf '  %s\n' "$*"; }
warn() { printf '  %s! %s%s\n' "$c_warn" "$*" "$c_0" >&2; }
die()  { printf '\n%s✗ %s%s\n' "$c_err" "$*" "$c_0" >&2; exit 1; }
canonical_path() {
  local raw="$1"
  if command -v realpath >/dev/null 2>&1 && realpath -m / >/dev/null 2>&1; then
    realpath -m -- "$raw"
    return
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$raw"
    return
  fi
  if command -v python >/dev/null 2>&1; then
    python -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$raw"
    return
  fi
  # 无 realpath -m 且无 python 时用纯字符串折叠多重斜杠与尾斜杠
  local collapsed="$raw"
  while [[ "$collapsed" == *"//"* ]]; do collapsed="${collapsed//\/\//\/}"; done
  [ "$collapsed" != "/" ] && collapsed="${collapsed%/}"
  printf '%s\n' "$collapsed"
}
is_managed_dir() {
  local dir="$1"
  [ -f "$dir/.qb-nas-managed" ] || [ -f "$dir/compose.yaml" ] || [ -f "$dir/data/magnet_items.db" ]
}
while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX=${2:?}; shift 2 ;;
    --project) PROJECT=${2:?}; shift 2 ;;
    --container) CONTAINER=${2:?}; shift 2 ;;
    --image) IMAGE=${2:?}; shift 2 ;;
    --purge) PURGE=1; shift ;;
    --yes) YES=1; shift ;;
    --allow-any-disk) ALLOW_ANY_DISK=1; shift ;;
    --test) PREFIX=${QB_NAS_PREFIX:-/opt/qb-nas-test}; PROJECT=qb-nas-test; CONTAINER=qb-nas-center-test; IMAGE=qb-nas-center:test; shift ;;
    -h|--help) sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "不认识的参数：$1" ;;
  esac
done
# 删除前先规范化并校验根目录：下面会 rm -rf "$PREFIX/app" 和（--purge 时）整个 "$PREFIX"，
# --prefix /、//、///、/vol3、/vol3/1000、/etc/nginx 或带 .. 的路径都必须在任何 rm 之前拦下。
RAW_PREFIX="$PREFIX"
case "$RAW_PREFIX" in
  /*) : ;;
  *) die "--prefix 要指向具体安装目录（至少两级绝对路径，如 /vol3/1000/qb-nas），收到：$RAW_PREFIX" ;;
esac
case "$RAW_PREFIX" in
  */../*|*/..|../*|..) die "--prefix 不能包含 ..：$RAW_PREFIX" ;;
esac
PREFIX=$(canonical_path "$RAW_PREFIX")
# 必须规范化后仍为至少两级非空路径段（拦截 /、//、///、/vol3 等）
if ! printf '%s\n' "$PREFIX" | grep -Eq '^/[^/]+/[^/]+'; then
  die "--prefix 要指向具体安装目录（至少两级绝对路径，如 /vol3/1000/qb-nas），收到：$RAW_PREFIX"
fi
# 拦截 /volN/<uid> 卷根以及系统根/一级关键系统目录（放行测试临时根 /tmp/*、/var/tmp/*、/private/tmp/*、/private/var/folders/*）
if printf '%s\n' "$PREFIX" | grep -Eq '^/vol[0-9]+/[^/]+$'; then
  die "--prefix 不能指向存储卷用户根目录，收到：$RAW_PREFIX"
fi
case "$PREFIX" in
  /tmp/*|/var/tmp/*|/private/tmp/*|/private/var/tmp/*|/private/var/folders/*/*/*) : ;;
  /tmp|/private|/private/*|/etc|/etc/*|/usr|/usr/*|/bin|/bin/*|/sbin|/sbin/*|/lib|/lib/*|/lib64|/lib64/*|/root|/root/*|/opt|/opt/*|/boot|/boot/*|/dev|/dev/*|/proc|/proc/*|/sys|/sys/*|/var|/var/*|/System|/System/*|/Library|/Library/*|/Applications|/Applications/*|/home|/Users)
    die "--prefix 不能指向系统目录：$RAW_PREFIX" ;;
  /home/*|/Users/*)
    # 拒绝 /home/<user> 或 /Users/<user> 主目录根，仅在至少三级且通过托管校验时放行
    if ! printf '%s\n' "$PREFIX" | grep -Eq '^/(home|Users)/[^/]+/[^/]+'; then
      die "--prefix 不能指向用户主目录根：$RAW_PREFIX"
    fi ;;
esac
if ! printf '%s\n' "$PREFIX" | grep -Eq '^/vol[0-9]+/[^/]+/[^/]+'; then
  if [ "$ALLOW_ANY_DISK" != "1" ] && ! is_managed_dir "$PREFIX"; then
    die "--prefix 不在 /volN/<uid>/<dir> 下且缺少托管标记（.qb-nas-managed），请确认路径或加 --allow-any-disk：$RAW_PREFIX"
  fi
fi
if [ "$PURGE" = "1" ] && [ -d "$PREFIX" ] && ! is_managed_dir "$PREFIX"; then
  die "目标目录缺少 qb-nas 托管标记（.qb-nas-managed / compose.yaml / data/magnet_items.db），拒绝 --purge：$RAW_PREFIX"
fi
COMPOSE="$PREFIX/compose.yaml"
printf 'qb-nas 中心服务 · 卸载\n  根目录 %s\n  容器   %s\n' "$PREFIX" "$CONTAINER"
if [ "$PURGE" = "1" ]; then
  printf '  范围   连数据一起删（%s/data 的资源库会没）\n' "$PREFIX"
  if [ "$YES" != "1" ]; then
    [ -t 0 ] || die "非交互环境请加 --yes"
    printf '\n  确认删除数据？输入 删除 再回车：'
    read -r ans
    [ "$ans" = "删除" ] || { printf '  已取消。\n'; exit 1; }
  fi
else
  printf '  范围   只删容器/镜像/程序，保留数据、日志、API Key\n'
fi
command -v docker >/dev/null || warn "没有 docker 命令，只能删文件"
if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
  step "1/4 停容器、删 compose 项目"
  if [ -f "$COMPOSE" ]; then
    docker compose -f "$COMPOSE" --project-name "$PROJECT" down --remove-orphans 2>&1 | sed 's/^/  /' || warn "compose down 没成功"
  else
    docker rm -f "$CONTAINER" 2>/dev/null | sed 's/^/  /' || true
  fi
  step "2/4 删镜像"
  docker rmi "$IMAGE" 2>&1 | sed 's/^/  /' || warn "镜像没删掉（可能被别的容器用着）"
else
  warn "跳过 docker 操作（当前用户用不了 docker）"
fi
step "3/4 删程序"
rm -rf "$PREFIX/app" "$PREFIX/run"
rm -f "$COMPOSE" "$PREFIX/compose.nobuild.yaml"
info "已删 $PREFIX/app、compose.yaml、compose.nobuild.yaml"
step "4/4 结果"
if [ "$PURGE" = "1" ]; then
  rm -rf "$PREFIX"
  info "已删除整个 ${PREFIX}（含容器数据目录）"
else
  cat <<EOF
  已卸载，留下的东西：
    数据    $PREFIX/data/magnet_items.db
    日志    $PREFIX/logs（容器日志在 docker logs，重建后用同名容器继续看）
    配置    $PREFIX/config/.env（600）· $PREFIX/api-key.txt
  重装会继续用同一个 API Key 和同一份资源库。
  要彻底删干净：bash $PREFIX/uninstall.sh --purge --yes
EOF
fi
printf '\n完成。\n'
