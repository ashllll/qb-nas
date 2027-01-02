# NAS 部署（容器化常驻）

中心服务通过 Docker Compose 部署。用 `QB_NAS_PREFIX` 选择独立的安装目录，以下用 `<prefix>` 表示该目录。默认限制在存储空间 3 内，其他存储需要显式使用 `--allow-any-disk`。

- 服务入口：`python -m magnet_harvester.main`（FastAPI + uvicorn，容器内 8899）
- 数据：`<prefix>/data/magnet_items.db`（SQLite，持久；容器内挂到 `/data`）
- 镜像层和容器的位置由 Docker 数据目录决定。
- 日志：`docker logs qb-nas-center`（20MB × 5 轮转）
- 配置：`<prefix>/config/.env`（600）——**唯一事实源**：界面写它、install.sh 写它、容器读它
- 凭据：上面那个 `.env` 与 `api-key.txt`（600），只在这台 NAS 上

## 文件

| 文件                                                                              | 作用                                                                                                                          |
| --------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `install.sh`                                                                      | 在 **NAS 上**跑：用同步过去的源码 → 幂等合并 `config/.env` → 生成 `compose.yaml` → `docker compose build` → 起容器 → 健康检查 |
| `uninstall.sh`                                                                    | 在 **NAS 上**跑：停容器、删镜像与程序；默认留数据，`--purge --yes` 连数据删                                                   |
| `compose.yaml.tpl`                                                                | 生成到 `<prefix>/compose.yaml` 的模板（也可直接给 Docker 界面导入）                                                  |
| `verify.sh`                                                                       | 装完自检：容器/健康/Key/挂载/配置事实源/无环境注入/只监听局域网/kill -9 自愈                                                  |
| `docker/Dockerfile`                                                               | Multi-stage + `uv` 镜像：固定 digest `python:3.11-slim` + 锁定依赖 + 非 root(1000:1001) + HEALTHCHECK                         |
| `../.dockerignore`                                                                | 仓库根目录唯一构建上下文排除清单（放行 `pyproject.toml`、`uv.lock`、`README.md`、`LICENSE`、`config/category_keywords.json`） |
| `安装.command` / `卸载.command` / `卸载并删除数据.command` / `状态与日志.command` | Mac 上双击（本质是 ssh 到 NAS 执行上面的脚本）                                                                                |
| `打包-导入包.sh`                                                                  | 生成给 NAS Docker 界面手动导入的压缩包（没有 docker 权限时的备用路径）                                                        |

## 配置的唯一事实源（别绕开它）

只有一份配置文件：`<NAS_DATA_ROOT>/qb-nas/config/.env`（600，属主 `<NAS_USER>` `1000:1001`）。

| 谁                   | 怎么碰它                                                                                              |
| -------------------- | ----------------------------------------------------------------------------------------------------- |
| Web UI「保存并测试」 | 经 `/config` 目录挂载写它：同目录临时文件 + 原子 rename（单文件 bind mount 会 EBUSY，所以挂的是目录） |
| `install.sh`         | 幂等合并：只补缺、只改部署派生键；界面改过的值原样保留（整行保留，不重排引号/转义）                   |
| 容器启动             | `ENV_FILE=/config/.env` 读它；compose **不用** `env_file`，进程环境里没有 `ARIA2_*`/`API_KEY`         |

优先级（`magnet_harvester/config.py` 里是唯一实现，测试锁住）：
**文件 > 进程环境 > 内置默认**；例外是 `SERVICE_HOST` / `SERVICE_PORT` / `STORE_DB_PATH`
这三个部署键，由 compose 钉死（防止 `.env` 与端口映射对不上）。

为什么不能用 `env_file`：pydantic 默认「环境 > 文件」，一旦把 `.env` 注入进程环境，
启动时的旧值会盖回界面刚写入的值——表现就是「界面改了没用、一重启回滚」。

容器根文件系统是**只读**的（compose `read_only: true`），可写面只有 `/config`、`/data`、
`/logs` 和 tmpfs 的 `/tmp`：配置在结构上不可能再落进镜像层，重建也不会丢。

启动日志第一行会报事实源（路径/是否可写/uid/gid/每个键来自 file 还是 env），
出问题时先看它：`docker logs qb-nas-center | head -5`。

## 时区裁定

容器 `TZ=UTC` 只影响日志与容器内本地钟；**数据与接口时间戳一律 UTC-aware**（约定 §1），
与容器 TZ 无关。日志用 UTC，便于和宿主机 `date -u` 逐条对账。要本地时间看日志：
`docker logs -t ... | ...` 或在你自己机器上换算；不要靠改容器 TZ 来「修」界面时间。

## 装（推荐：Mac 上双击）

在 Mac 上设置 `QB_NAS_USER`、`QB_NAS_HOST` 和 `QB_NAS_PREFIX`，从仓库根目录运行 `bash deploy/安装.command`。两端都需要 SSH 和 tar，NAS 需要 rsync。每次传输都在安装目录旁建立独立的私有临时目录。传输失败会停止安装。退出时尝试清理本次创建的目录，连接中断时按提示检查残留目录。

在 NAS 上直接运行以下命令时，先将占位符换为正式目录。使用其他存储时，给安装和检查命令都追加 `--allow-any-disk`。

```bash
export QB_NAS_PREFIX='<NAS_DATA_ROOT>/qb-nas'
bash deploy/install.sh --prepare
```

`--prepare` 只准备安装文件。测试请在独立环境中执行以下命令，始终传入相同的正式根目录。脚本会自动在目录名后追加 `-test`，参数顺序不改变选中的目录。测试目录有内容时，必须具备测试安装标记，或具备旧安装标记和可确认的测试编排。遇到链接或用途不明的目录会停止。

```bash
bash deploy/install.sh --test
bash deploy/verify.sh --test
```

仅在确认可以删除测试数据时执行 `bash deploy/uninstall.sh --test --purge --yes`。清理会一并删除测试目录里的升级快照。

## 没有 docker 权限怎么办

安装脚本要求使用普通账号。需要启动容器时，请由管理员为受信任的部署账号配置 Docker 访问权限。也可以使用导入包。

- **交给 NAS 的 Docker 界面导入**：运行 `bash deploy/打包-导入包.sh`（在能跑 docker 的机器上会顺手 `docker save` 出镜像 tar；在 NAS 上没权限时只打代码+compose），然后在 fnOS Docker 界面：
   - 「镜像」→ 导入 `qb-nas-center-*.tar`（如果有）；
   - 「项目 / Compose」→ 新建，粘 `compose.yaml`（删掉 `build:` 段，`image:` 指向导入的镜像），数据目录选 `<prefix>/data`；
   - 端口映射 `8899:8899`（或只绑局域网 `192.0.2.10:8899:8899`），重启策略 `unless-stopped`；
     配置目录 `config/` 挂到 `/config`，`ENV_FILE=/config/.env`，**不要**加 `env_file`。
     界面不支持 compose 构建时，用导入的镜像跑，不依赖 `build`。

## 装完怎么确认

```bash
docker ps --filter name=qb-nas-center             # Up (healthy)，restart=unless-stopped
curl http://192.0.2.10:8899/api/health        # {"healthy":true,...}（端口只绑局域网 IP，不用 127.0.0.1）
curl http://192.0.2.10:8899/api/v1/health     # {"ok":true,...}
docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' qb-nas-center   # unless-stopped
bash "$QB_NAS_PREFIX/verify.sh"
ss -ltn | grep 8899                                # 监听面
docker logs --tail 50 qb-nas-center
```

## 坑

- **只监听局域网**：默认把端口绑在 NAS 的局域网地址上（`--bind-ip`，自动探测，如 `192.0.2.10:8899`），不占 `0.0.0.0`/`[::]`；`verify.sh` 会检查绑定地址。换 IP 后重跑 install.sh 即可。
- **IP 是 DHCP**：`192.0.2.10`（示例地址）由路由器分配（`dynamic`）。Mac 代理填的是这个地址，换 IP 就要改；建议在路由器上给它固定租约。
- **镜像拉取**：NAS 的 `/etc/docker/daemon.json` 已配镜像加速（`docker.fnnas.com` 等）；构建时 PyPI 自动走阿里云镜像，也可 `--pypi-index` 指定。
- **浏览器兜底**：默认只装 HTTP 依赖（`CRAWLER_HTTP_FIRST=true`）；确实需要跑 JS 时加 `--with-browser` 重建镜像（装 Chromium，镜像大 ~400MB）。
- **飞牛下载中心**：先在 NAS 安装 [aria2bridge FPK](https://github.com/jjsxjxj/fnos-aria2-bridge/releases/latest)（x86_64，需要 Python 3.12 应用）。桥接使用未开两步验证的专用低权限账号，主账号保留两步验证。网页连接设置填写 `http://<NAS-IP>:6800/jsonrpc`、RPC 密钥及可选 `/volN/...` 下载目录；密钥写入 `config/.env` 的 `ARIA2_SECRET`。只对可信局域网开放桥接，禁止公网映射：上游当前状态/设置页无鉴权，RPC 也接受缺省 token。
- **从旧下载器切换**：新版本只向 aria2 桥接提交，不回退旧客户端。旧下载器的容器/卷不在本仓库管理范围；升级前核对旧队列，由用户自行停用/删除，本版本不迁移、不删除、不停止。下载目录用 NAS 真实 `/volN/...` 路径，不沿用容器内 `/downloads`；GID 对应关系与资源库共用 `STORE_DB_PATH`，升级和备份需保留数据库。
- **fake-IP 必须放行**：这台局域网（Mac 与 NAS 都一样）DNS 把公开域名解析到 `198.18.x.x`（mihomo/Clash fake-IP）。`config/.env` 里 `CRAWLER_ALLOW_FAKE_IP=1` 不能删，否则所有网址都会被 SSRF 校验判成「不安全」。`install.sh` 会自动探测并写入。
- **docker logs 里的 Key 已脱敏**：WebSocket 认证走握手后第一帧且不进 URL；全部日志 Handler 统一挂载大小写不敏感的 `RedactingFormatter`，不会泄露 `api_key=` / `X-API-Key` / `Authorization` / `token`。
- **自检**会核对容器就绪、挂载、配置权限和监听。仅在允许中断时增加 `--crash`。前置检查失败会跳过故障模拟。
- **更新代码**：重跑 `install.sh`（幂等：保留 API Key、界面改过的配置、数据），会重新构建镜像并替换容器。
- **重建/重启不丢配置**：配置在 `<prefix>/config/.env`，容器层只读；`docker compose up -d --build --force-recreate`
  之后值不变。旧部署的 `<prefix>/.env` 会在第一次跑新版 install.sh 时自动迁到 `config/.env` 并归档旧文件。
- **健康检查**要求接口返回 HTTP 200，且 `healthy`、`qbittorrent`、`classifier` 都为布尔值 `true`。应用有响应但业务预热超时会返回退出码 4。此时请保留当前容器，检查依赖后重跑 `verify.sh`。
- **升级回退**使用安装目录内 `run/pre-upgrade.*` 下的文件快照。配置生成或构建失败时尝试恢复原文件。启动或存活检查失败时，还会尝试恢复旧镜像并确认业务就绪。仅准备文件、业务未就绪或回退后请妥善保管快照，内含私密配置。文件快照不含业务数据库，请在升级前单独备份。
- **卸载**要求存在项目安装标记或原有数据库。普通卸载保留升级前快照，`--purge` 会删除整个安装目录及其快照。
- **测试/正式隔离**：测试档用独立项目名、容器名、镜像名、端口、目录；收口用 `--test --purge --yes` 清干净。
