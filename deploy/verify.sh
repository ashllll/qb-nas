#!/usr/bin/env bash
# ============================================================================
# 在 NAS 上检查容器状态、业务就绪、配置来源和挂载路径，
# 没有进程环境在抢配置、只监听局域网、崩了会自己回来、Key 与 /api/auth 生效。
#   用 QB_NAS_PREFIX 指定正式目录，测试档追加 --test。
#   --crash  额外做一次 kill -9 自愈测试（会短暂中断服务）
# 全部 PASS 才算立住；任何 FAIL 退出码非 0。
# ============================================================================
set -uo pipefail
SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PREFIX=${QB_NAS_PREFIX:-/opt/qb-nas}
CONTAINER=qb-nas-center
HOST_PORT=8899
ALLOW_ANY_DISK=0
TEST_PROFILE=0
CRASH=0
while [ $# -gt 0 ]; do
  case "$1" in
    --test) TEST_PROFILE=1; shift ;;
    --crash) CRASH=1; shift ;;
    --allow-any-disk) ALLOW_ANY_DISK=1; shift ;;
    *) echo "不认识的参数：$1" >&2; exit 2 ;;
  esac
done
if [ "$TEST_PROFILE" = 1 ]; then
  helper="$SELF_DIR/lib_env.py"
  [ -f "$helper" ] || helper="$SELF_DIR/deploy/lib_env.py"
  PREFIX=$(python3 "$helper" test-prefix "$PREFIX") || exit 1
  CONTAINER=qb-nas-center-test
  HOST_PORT=18999
fi
PREFIX=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$PREFIX") || exit 1
CONFIG_DIR="$PREFIX/config"
ENV_FILE="$CONFIG_DIR/.env"
PASS=0; FAIL=0
ok()   { printf '  \033[32mPASS\033[0m %s\n' "$*"; PASS=$((PASS+1)); }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAIL=$((FAIL+1)); }
note() { printf '       %s\n' "$*"; }

# 解码 .env 键：优先复用容器内 python-dotenv，次选同目录 lib_env.py（彻底规避 sed 误剥引号）
read_env_key() {
  local key=$1
  if docker exec "$CONTAINER" python -c 'from dotenv import dotenv_values; import sys; print(dotenv_values("/config/.env", interpolate=False).get(sys.argv[1]) or "", end="")' "$key" 2>/dev/null; then
    return 0
  fi
  if [ -f "$SELF_DIR/lib_env.py" ] && command -v python3 >/dev/null 2>&1; then
    python3 "$SELF_DIR/lib_env.py" get "$ENV_FILE" "$key" 2>/dev/null || true
    return 0
  fi
  if [ -f "$PREFIX/deploy/lib_env.py" ] && command -v python3 >/dev/null 2>&1; then
    python3 "$PREFIX/deploy/lib_env.py" get "$ENV_FILE" "$key" 2>/dev/null || true
    return 0
  fi
  grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//'
}

# 优先读取容器实际绑定的 HostIp，次选探测到的局域网 IP
LAN_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
BOUND_PAIR=$(docker inspect -f '{{range $p, $b := .NetworkSettings.Ports}}{{range $b}}{{.HostIp}}:{{.HostPort}}{{"\n"}}{{end}}{{end}}' "$CONTAINER" 2>/dev/null | grep -E ":${HOST_PORT}$" | head -1 || true)
PROBE_IP=${BOUND_PAIR%:*}
[ -z "$PROBE_IP" ] || [ "$PROBE_IP" = "0.0.0.0" ] && PROBE_IP=${LAN_IP:-127.0.0.1}
BASE_URL="http://${PROBE_IP}:${HOST_PORT}"

echo "== qb-nas 自检：${PREFIX}（容器 ${CONTAINER}，${BASE_URL}）=="

# 1. docker 权限
if docker info >/dev/null 2>&1; then ok "docker 可用（$(docker info --format '{{.ServerVersion}}')）"; else bad "docker 不可用，后面的检查没有意义"; exit 1; fi

# 2. 容器状态与重启策略
status=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo missing)
policy=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$CONTAINER" 2>/dev/null || echo '?')
[ "$status" = "running" ] && ok "容器 running" || bad "容器状态=$status"
[ "$policy" = "unless-stopped" ] && ok "重启策略 unless-stopped（崩了/开机都回来）" || bad "重启策略=$policy"

# 3. 健康与镜像内静态资源/元数据校验
hc=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER" 2>/dev/null || echo none)
[ "$hc" = "healthy" ] && ok "docker healthcheck=healthy" || note "healthcheck=${hc}（刚起时 starting 属正常）"
check_ready() {
  local helper="$SELF_DIR/lib_env.py"
  [ -f "$helper" ] || helper="$PREFIX/deploy/lib_env.py"
  curl -fsS --max-time "$1" -w '\n%{http_code}' "$BASE_URL/api/health" 2>/dev/null \
    | python3 "$helper" check-health
}
check_ready 6 && ok "服务、下载中心和分类器均已就绪" || bad "业务就绪检查未通过，请核对 /api/health"

# 4. Web UI
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 6 "$BASE_URL/" 2>/dev/null || echo 000)
[ "$code" = "200" ] && ok "Web UI / 返回 200" || bad "Web UI / 返回 $code"

# 5. API Key 鉴权契约：查 /api/auth 与受保护写接口（兼容 trusted 与 strict 双模式契约）
KEY=$(read_env_key API_KEY)
if [ -n "$KEY" ]; then
  auth_valid=$(curl -fsS --max-time 5 -H "X-API-Key: $KEY" "$BASE_URL/api/auth" 2>/dev/null || true)
  if printf '%s' "$auth_valid" | python3 -c 'import json,sys; d=json.load(sys.stdin); m=d.get("mode"); k=d.get("key"); ok=d.get("write") is True and ((m=="trusted" and k in ("valid","not_required")) or (m=="strict" and k=="valid")); sys.exit(0 if ok else 1)' 2>/dev/null; then
    ok "GET /api/auth（带 X-API-Key）返回 write=true（mode/key 契约匹配）"
  else
    bad "GET /api/auth（带 X-API-Key）校验失败：$auth_valid"
  fi
  bad_key_code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -X POST \
    -H "Content-Type: application/json" -H "X-API-Key: invalid-key-for-verify" \
    -d '{"hashes":["0000000000000000000000000000000000000000"]}' \
    "$BASE_URL/api/download" 2>/dev/null || echo 000)
  [ "$bad_key_code" = "401" ] && ok "错误 Key 访问受保护写接口被拒绝（401）" || note "错误 Key 写接口返回 ${bad_key_code}（若为 trusted 模式且无跨源 Origin 则放行）"
else
  bad "读不到 $ENV_FILE 里的 API_KEY"
fi

# 6. 用户明确指定其他存储时，仍须核对全部挂载来源。
mounts=$(docker inspect -f '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}' "$CONTAINER" 2>/dev/null | sed '/^$/d')
non_vol3=$(printf '%s\n' "$mounts" | grep -v '^/vol3/' || true)
if [ "$ALLOW_ANY_DISK" = 1 ]; then
  while IFS= read -r mount; do
    [[ "$mount" == "$PREFIX/"* ]] || bad "存在安装目录以外的挂载"
  done <<< "$mounts"
elif [ -n "$mounts" ] && [ -z "$non_vol3" ]; then
  ok "全部挂载均在 /vol3 下：$(printf '%s' "$mounts" | tr '\n' ' ')"
else
  bad "存在非 /vol3 挂载：${non_vol3:-（无挂载）}"
fi
grep -Fxq "${CONFIG_DIR} -> /config" <<< "$mounts" && ok "配置目录已挂载：${CONFIG_DIR} → /config" || bad "缺 /config 挂载"
grep -Fxq "${PREFIX}/data -> /data" <<< "$mounts" && ok "数据目录已挂载：${PREFIX}/data → /data" || bad "缺 /data 挂载"
grep -Fxq "${PREFIX}/logs -> /logs" <<< "$mounts" && ok "日志目录已挂载：${PREFIX}/logs → /logs" || bad "缺 /logs 挂载"
root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)
if [ "$ALLOW_ANY_DISK" = 1 ]; then
  [[ "$root" == /* ]] && ok "已确认 Docker 数据目录" || bad "无法读取 Docker 数据目录"
else
case "$root" in /vol3/*) ok "docker 根在 ${root}（镜像/容器层在存储空间 3）" ;; *) bad "docker 根在 $root" ;; esac
fi
db="$PREFIX/data/magnet_items.db"
if [ -f "$db" ]; then ok "SQLite 存在：${db}（$(du -h "$db" | cut -f1)）"; else note "还没有 ${db}（还没收到第一条数据时属正常）"; fi
# 镜像内必须带分类关键词规则、静态目录与版本元数据
kw_n=$(docker exec "$CONTAINER" python -c 'import json; from magnet_harvester.api.pages import STATIC_DIR; from magnet_harvester.classifier.keyword_recognizer import KEYWORD_FILE; from magnet_harvester.version import get_version; assert STATIC_DIR.exists() and KEYWORD_FILE.exists() and get_version(); print(len(json.load(open(KEYWORD_FILE))["keywords"]))' 2>/dev/null || echo 0)
if [ "${kw_n:-0}" -ge 1 ] 2>/dev/null; then
  ok "镜像内 STATIC_DIR、KEYWORD_FILE（${kw_n} 条）与版本元数据完整"
else
  bad "镜像内缺少静态页、关键词规则或版本元数据"
fi

# 7. 容器层只读：配置结构上不可能落进镜像层
ro=$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$CONTAINER" 2>/dev/null || echo false)
[ "$ro" = "true" ] && ok "容器根文件系统只读（配置只能写进 /config 卷）" || note "容器根文件系统可写（read_only 未开，仍建议 /config 挂载）"

# 8. 检查容器身份与配置的属主。
img_user=$(docker inspect -f '{{.Config.User}}' "$CONTAINER" 2>/dev/null || echo '?')
in_id=$(docker exec "$CONTAINER" id 2>/dev/null | head -1 || true)
[ -n "$in_id" ] && ok "容器内身份：${in_id}（镜像 User=${img_user}）" || note "读不到容器内 id"

# 9. 配置唯一事实源：文件权限/属主、容器内同一份、可写
if [ -f "$ENV_FILE" ]; then
  mode=$(stat -c %a "$ENV_FILE"); uid=$(stat -c %u "$ENV_FILE"); gid=$(stat -c %g "$ENV_FILE")
  [ "$mode" = "600" ] && ok "配置权限 600" || bad "配置权限 ${mode}（含 API Key/RPC 密钥，必须 600）"
  [ "$uid" = "1000" ] && [ "$gid" = "1001" ] && ok "配置属主 ${uid}:${gid}（= 容器运行用户）" || bad "配置属主 ${uid}:${gid}，容器运行 1000:1001（界面保存会 Permission denied）"
  dir_mode=$(stat -c %a "$CONFIG_DIR")
  [ "$dir_mode" = "700" ] && ok "配置目录 700" || note "配置目录 ${dir_mode}（建议 700）"
  inside=$(docker exec "$CONTAINER" printenv ENV_FILE 2>/dev/null || true)
  [ "$inside" = "/config/.env" ] && ok "容器内 ENV_FILE=/config/.env" || bad "容器内 ENV_FILE=${inside:-空}（应为 /config/.env）"
  if docker exec "$CONTAINER" test -w /config 2>/dev/null && docker exec "$CONTAINER" test -w /config/.env 2>/dev/null; then
    ok "容器内对 /config 与 .env 可写（界面保存不会 Permission denied）"
  else
    bad "容器内对 /config(.env) 不可写：界面保存必失败"
  fi
  # 事实源一致性：双空（尚未配置 Aria2 桥接）降为 note，不误报 FAIL
  if [ -n "$KEY" ] && command -v python3 >/dev/null; then
    api_host=$(curl -fsS --max-time 6 -H "X-API-Key: $KEY" "$BASE_URL/api/config" 2>/dev/null | python3 -c 'import json,sys;print(json.load(sys.stdin).get("aria2_rpc_url","") or "")' 2>/dev/null || true)
    file_host=$(read_env_key ARIA2_RPC_URL)
    if [ -z "$api_host" ] && [ -z "$file_host" ]; then
      note "Aria2 桥接尚未配置（ARIA2_RPC_URL 双方均为空，请在 Web UI 填写）"
    elif [ "$api_host" = "$file_host" ]; then
      ok "运行中的 桥接 RPC 地址 == 配置文件（界面读的就是这一份）"
    else
      bad "运行中的 桥接 RPC 地址(${api_host:-空}) ≠ 配置文件(${file_host:-空})：有第二个配置源在盖"
    fi
  fi
else
  bad "没有配置文件 ${ENV_FILE}"
fi

# 10. 没有任何配置值被注入进程环境（旧部署的 env_file 陷阱）
leaked=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$CONTAINER" 2>/dev/null \
  | cut -d= -f1 | grep -E '^(ARIA2_|API_KEY$|CRAWLER_|LOG_LEVEL$|STORE_BACKEND$)' | paste -sd' ' -)
[ -z "$leaked" ] && ok "容器进程环境里没有配置键（配置只来自 /config/.env）" || bad "进程环境里仍有配置键：${leaked}（会与文件形成双源）"
tz=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$CONTAINER" 2>/dev/null | grep '^TZ=' || echo 'TZ=(未设)')
note "容器时区：${tz}（只影响日志与本地钟；数据时间戳一律 UTC-aware）"

# 11. 监听：只绑局域网地址，不占 0.0.0.0 / [::]
host_ip="$LAN_IP"
if [ -n "$BOUND_PAIR" ]; then
  bind_ip=${BOUND_PAIR%:*}
  if [ "$bind_ip" = "$host_ip" ]; then
    ok "端口只绑局域网地址：${BOUND_PAIR}"
  elif [ "$bind_ip" = "0.0.0.0" ] || [ "$bind_ip" = "::" ]; then
    bad "端口绑在所有网卡（${BOUND_PAIR}）：应为局域网地址 ${host_ip}"
  else
    note "端口绑定 ${BOUND_PAIR}（本机局域网地址 ${host_ip}）"
  fi
else
  bad "没有 ${HOST_PORT} 的端口映射"
fi
listen=$(ss -ltn | awk -v p=":${HOST_PORT}\$" '$4 ~ p {print $4}' | paste -sd' ' -)
[ -n "$listen" ] && ok "监听：$listen" || bad "没在监听 ${HOST_PORT}"

# 12. 日志
n=$(docker logs --tail 5 "$CONTAINER" 2>&1 | wc -l)
[ "$n" -gt 0 ] && ok "docker logs 可看（最近 $n 行）" || bad "docker logs 空的"

# 13. 崩了会自己回来（--crash）
if [ "$CRASH" = "1" ] && [ "$FAIL" -ne 0 ]; then
  note "自检未通过，跳过故障模拟"
elif [ "$CRASH" = "1" ]; then
  before=$(docker inspect -f '{{.State.StartedAt}}' "$CONTAINER")
  t0=$(date +%s)
  docker exec "$CONTAINER" python -c '
import os, signal
for p in os.listdir("/proc"):
    if not p.isdigit() or p == "1":
        continue
    try:
        cmdline = open("/proc/" + p + "/cmdline", "rb").read()
    except OSError:
        continue
    if b"magnet_harvester.main" in cmdline:
        os.kill(int(p), signal.SIGKILL)
        break
' >/dev/null 2>&1
  back=0
  for _ in $(seq 1 60); do
    st=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null)
    now=$(docker inspect -f '{{.State.StartedAt}}' "$CONTAINER" 2>/dev/null)
    if [ "$st" = "running" ] && [ "$now" != "$before" ] && check_ready 2; then
      back=1; break
    fi
    sleep 1
  done
  t1=$(date +%s)
  [ "$back" = "1" ] && ok "kill -9 后 $((t1-t0))s 自动恢复并健康（前后 StartedAt ${before} → $(docker inspect -f '{{.State.StartedAt}}' "$CONTAINER" 2>/dev/null)）" || bad "kill -9 后 60s 没回来"
  hc=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER")
  note "恢复后 healthcheck=$hc"
  if [ -f "$ENV_FILE" ]; then
    after_host=$(read_env_key ARIA2_RPC_URL)
    if [ -n "$after_host" ]; then
      ok "崩溃自愈后配置仍在：ARIA2_RPC_URL=${after_host}"
    else
      note "崩溃自愈后 ARIA2_RPC_URL 为空（若尚未配置属正常）"
    fi
  fi
fi

printf '\n== 结果：%d PASS / %d FAIL ==\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
