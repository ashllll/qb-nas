# 验证层次与验收边界

本文档明确区分两层验证：**自动化测试通过** 与 **生产链路已验证**。
两者不能互相替代 —— “pytest 全绿”只说明代码逻辑符合预期，不证明
真实站点、真实飞牛下载中心、NAS 下载链路可用。

## 1. 自动化测试（pytest，默认门禁）

覆盖范围：

- HTTP MockTransport / FakeQbit、模拟爬虫、NullBus/RecordingBus 下的单元与集成测试
- URL 校验 / SSRF 防护、分类规则链、状态转换与事件、aria2 桥接提交与 GID 持久化、状态同步，以及旧 qB 辅助模块
- API 认证与路由、WebSocket 广播/反压与首帧认证、Mac Agent ingest

**能证明**：逻辑正确性、边界处理、并发与回滚语义、协议字段完整性。

**不能证明**：真实站点可抓、桥接能登录飞牛、动态页面渲染、Cookie 注入
生效、NAS 磁盘与下载链路可用、网络延迟/超时下的真实表现。

运行方式：

```bash
python -m pytest tests -q        # 全量
ruff check magnet_harvester tests
```

## 2. 生产链路 smoke 验证（可选，真实环境）

`scripts/smoke_production.py` 针对真实环境执行受控检查：

| 步骤         | 验证内容                                     | 是否写副作用                                                      |
| ------------ | -------------------------------------------- | ----------------------------------------------------------------- |
| 下载中心连通 | 桥接版本标记与真实下载中心任务统计查询       | 否                                                                |
| 站点抓取     | Scrapling 抓取真实页面并提取 magnet          | 否（仅浏览器访问）                                                |
| 本地分类     | 对抓取到的名称跑真实规则链                   | 否                                                                |
| 提交链路     | add_magnet + 状态轮询（仅 `SMOKE_SUBMIT=1`） | **是**：提交 smoke_test 占位 magnet；任务留在下载中心，需手动清理 |

用法：

```bash
SMOKE_CRAWL_URL="https://example-site/page" \
SMOKE_ARIA2_RPC_URL="http://192.168.20.193:6800/jsonrpc" \
SMOKE_ARIA2_SECRET="****" \
  python scripts/smoke_production.py

# 如需同时验证真实提交（谨慎：会向下载中心添加占位 magnet，验证后需手动清理）
SMOKE_SUBMIT=1 python scripts/smoke_production.py  # 其余变量同上，需先 export
```

可选变量：`SMOKE_SITE_COOKIES='{"domain": "cookie-string"}'` 注入 Cookie；
`SMOKE_CRAWL_TIMEOUT=120` 调整抓取超时（默认 60s）；`SMOKE_ARIA2_SAVE_PATH` 指定 NAS `/volN/...` 下载根目录。
`SMOKE_STATE_DB` 默认 `data/smoke-aria2.db`，持久化占位任务的哈希/GID 对应关系，重跑时沿用。

注意：smoke 使用的 magnet 是占位 hash（仅验证提交与轮询机制，无真实对等体）。
此脚本只验证提交与状态同步，不证明真实内容可下载。下载落盘验收应另选有权下载的有效资源，并在 NAS 下载中心核对文件与路径。

### 提交结果未知时的人工恢复

提交超时、取消或断电后，`aria2_bindings` 中可能留下 `gid IS NULL` 的未决记录。此时自动重试会被拒绝：桥接的任务列表可能没有原磁力/hash，不能凭文件名认领一个任务。先在 NAS 下载中心核对这条**完整磁力**是否已创建，再决定恢复方式。

> 若已人工确认下载中心**没有**创建该任务，可直接调用 `POST /api/items/{hash_key}/unlock-pending`（走写接口鉴权）在线清除该条 `gid IS NULL` 占位行，无需停容器；若已存在并需要绑定精确 GID，按下方步骤在停服后操作 SQLite。

1. 停止采集中心服务（标准部署为 `docker stop qb-nas-center`），保持下载中心运行。
2. 在 NAS 上运行 `python3`，按实际部署修改下列路径、RPC 地址和完整哈希。先用 SQLite 的备份接口保存数据库，包含仍在 WAL 中的数据；不要只复制主 `.db` 文件。

```python
import sqlite3
from datetime import datetime
from pathlib import Path

path = Path("/vol3/1000/qb-nas/data/magnet_items.db")
endpoint = "http://NAS-IP:6800/jsonrpc"  # 必须与数据库中的实际端点完全一致
hash_key = "完整的40位磁力哈希".lower()
conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True)
backup_path = path.with_name(path.name + "." + datetime.now().strftime("%Y%m%d-%H%M%S") + ".bak")
backup = sqlite3.connect(backup_path)
conn.backup(backup)
backup.close()
print(conn.execute(
    "SELECT endpoint, hash, gid FROM aria2_bindings WHERE endpoint=? AND hash=? AND gid IS NULL",
    (endpoint, hash_key),
).fetchall())
```

3. 只有查到这一条未决记录、且已在 NAS 核对其身份后，选择下面**一种**操作。在同一个 Python 会话内执行；禁止清空整张表或按名称模糊匹配。若不能确认任务身份，保留未决记录。

已确认任务存在并取得对应的精确 GID：

```python
gid = "经核对属于该磁力的16位十六进制GID"
assert len(gid) == 16 and all(c in "0123456789abcdefABCDEF" for c in gid)
with conn:
    result = conn.execute(
        "UPDATE aria2_bindings SET gid=?, complete=0 WHERE endpoint=? AND hash=? AND gid IS NULL",
        (gid.lower(), endpoint, hash_key),
    )
    assert result.rowcount == 1  # 不匹配则事务回滚
```

已确认下载中心没有创建这条任务，允许下次手动重新提交：

```python
with conn:
    result = conn.execute(
        "DELETE FROM aria2_bindings WHERE endpoint=? AND hash=? AND gid IS NULL",
        (endpoint, hash_key),
    )
    assert result.rowcount == 1  # 不匹配则事务回滚
```

4. `conn.close()` 后退出 Python，用 `docker start qb-nas-center` 恢复中心服务。绑定已有 GID 后等待同步；只在确认未创建并清除该未决记录的情况下，在网页手动重试下载。保留备份以便核对。

## 3. WebSocket API Key 的传递

- `/ws` 的 API Key 只接受握手后的第一帧 `{"type":"auth","api_key":"..."}`；
  查询串里的 `api_key` 一律不读（即使值正确也按「没带」拒绝，close 4401）。
  这样 key 不会进入 URL、反代/Uvicorn 访问日志或浏览器历史。
- 必须先 `ws.accept()` 再收第一帧，否则浏览器只能看到 1006/403，
  界面分不清「没带 key」「key 不对」「服务端没配 key」。
- 认证失败（4401）不进入广播器；比较使用 `secrets.compare_digest`（恒定时间），
  日志只记 `api_key_missing`/`api_key_invalid`，不含 key 内容；连续鉴权失败共享滑动窗口限流（触发返回 4429 `auth_rate_limited`），握手前受 `max_connections` 预占上限保护（超限返回 1013）。
- 默认 `AUTH_MODE=trusted` 下，通过 Host/Origin 校验的局域网连接无需 key 即可接入 `/ws`；
  `AUTH_MODE=strict` 且未配置 `API_KEY` 时 `/ws` 默认 fail-closed（返回 4401 `auth_not_configured`），仅显式设置 `ALLOW_INSECURE_WRITE_API=true`（限本地开发）才放行无 key 连接。

## 4. 验收结论判定

| 状态                      | 判定                                                                            |
| ------------------------- | ------------------------------------------------------------------------------- |
| pytest 全绿               | 逻辑与协议正确，**可以合入代码**，不能作为生产验收                              |
| smoke 全 PASS（不含提交） | 真实登录、抓取、分类链路可用                                                    |
| smoke 全 PASS（含提交）   | 真实提交与状态轮询链路可用                                                      |
| 生产验收（真机）          | 需在 NAS 上完成：真实下载落盘、断电恢复、长时间运行、磁盘/流量/错误注入后再判定 |

任何情况下，不得把“测试通过”“ERC/DRC 为 0”或“smoke PASS”描述为
“生产链路已完成验收”。

## 5. 种子导入与提交前分类（2026-11-15）

### 使用与边界

- 网页「种子导入」支持本地 `.torrent` 文件或 HTTP(S) 种子链接，二选一；导入后请求下载。
- 程序接口：`POST /api/v1/ingest/torrent`，请求体为原始种子字节，或用 `url` 查询参数传链接。
  `auto_download` 默认 `false`，传 `true` 才请求下载；沿用写接口鉴权。
- `/api/crawl` 和 URL ingest 的路径以 `.torrent` 结尾时直接导入；无后缀链接使用专用种子接口。
- 文件最多 4 MiB；URL 抓取总时限 45 秒、最多 5 次重定向，每一跳做 SSRF 检查。
  DNS 解析结果未钉到连接的 TOCTOU 残差与爬虫一致，并未消除。
- 支持 v1 / hybrid 的 v1 infohash，保留原始 info 字节计算 SHA-1；拒绝 private 和纯 v2 种子。
  当前将种子转换成 magnet 提交，不传完整种子元数据，不保证私有 tracker、web seed 等种子专有能力。
- 每次实际提交（含重试）重新调用现有本地分类器，使用本次分类持久化后的 category/save_path；
  手动指定的旧分类会被覆盖。分类失败或结果缺失时不提交旧分类，保留 pending 和错误信息。
  已下载、下载中、暂停等非待提交状态不会因重复点击重新提交；同实例并发请求去重。
- 初次验收时分类目录须手工准备，Debian 测试预建了 `/vol1/1000/download/软件`；
  后续桥接自动建目录修复及独立真实下载证据见第 6 节。目录仍必须在下载中心用户权限范围内。

### 本次实测证据

测试资源为 [Debian 官方公开种子](https://cdimage.debian.org/debian-cd/current/amd64/bt-cd/debian-13.7.0-amd64-netinst.iso.torrent)，不是占位 hash。

| 检查         | 结果                                                                                                           |
| ------------ | -------------------------------------------------------------------------------------------------------------- |
| 自动化回归   | Python 3.11.18；932 passed，覆盖率 87.18%                                                                      |
| 静态检查     | ruff check、170 个 Python 文件 format --check、node --check、git diff --check 通过                             |
| NAS 部署     | 仅更新中心应用源码/静态资源并重建中心容器；health 三项均 true                                                  |
| 文件导入     | HTTP 200 accepted，infohash `7ACF8FB590B2060DD9C3146EF770169D593433B0`                                         |
| URL 导入去重 | 同一官方种子 HTTP 200 duplicate，返回相同 item_id                                                              |
| URL 安全边界 | loopback 种子链接 HTTP 422                                                                                     |
| 分类与提交   | 分类为「软件」；小写 hash 请求 count=1、skipped=0；GID `0000000000000003`                                      |
| 真实下载落盘 | `/vol1/1000/download/软件/debian-13.7.0-amd64-netinst.iso`，792,723,456 字节                                   |
| 文件完整性   | SHA-256 `a7ef94ac2fb9a7fec454552abd629b7cc9d5155c886165a45649f5ce6167e355`，与官方 SHA256SUMS 一致；未另验签名 |
| 原生控制     | 对该 GID pause 后 paused，unpause 后 active                                                                    |
| 中心重启     | 重启后原 GID 绑定仍唯一保留；这不是 NAS 断电恢复测试                                                           |

部署前已备份中心源码、SQLite 和旧镜像；未删除旧 qB 容器或下载数据，也未迁移旧任务。
测试 ISO 和下载中心任务保留，便于复核。

### 尚未通过／未覆盖

- 初次验收的 `stalledUP` 降级 active / 99.9% 问题已由第 6 节的桥接补丁修复。
  未强行改数据库，也未把满字节数当成完成状态。
- 未做浏览器实际点击验收、NAS 断电、长期运行、磁盘满与网络故障注入；桥接应用重启见第 6 节。
- 桥接 addUri 超时后的近期任务匹配仍有任务身份不确定性；本次未修改桥接或自动清理未决 GID。
- 结论：通用文件/URL 导入、分类提交、真实落盘及完整性已实测；**不是完整生产验收通过**。

## 6. 原生桥接完成状态与自动目录修复（2026-11-15）

补丁保存在 [`deploy/aria2bridge.patch`](../deploy/aria2bridge.patch)，适用于本次安装的
`/vol3/@appcenter/aria2bridge/bridge.py`。它不是中心镜像的一部分：FPK 升级可能覆盖，
升级后须核对上游实现；仅对匹配版本应用补丁，不能盲目重复应用。

- `stalledUP` 经现有大小写归一后映射为 `complete`，所有状态查询、活动／已结束列表复用该映射。
- 提交前用原生 `file prop` 检查目录；只有不存在（errno 4100）才调用原生 `file mkdir`，
  再检查确为目录。创建按下载中心登录用户权限执行，支持嵌套目录；不用 bridge 的 root 身份建目录。
  已有文件、权限失败、非法路径拒绝提交；并发创建以最终目录检查为准。
- 修复原桥接配置了 secret 却接受缺失 token 的旁路；配置 secret 后每个 RPC 必须带正确 token。
  任何省略 token 的旧调用方都需补齐凭据；未打印或修改原 secret。
- 外部桥接的最小回归：`python scripts/check_aria2bridge_patch.py /path/to/bridge.py`。
  原文件重现失败；补丁后 **9 项通过**（完成状态、列表、目录、权限、竞态、路径与 token）。

部署保留原文件权限／所有者，先校验 live 文件 SHA-256 与原始副本一致，备份为
`/vol3/@appcenter/aria2bridge/bridge.py.qbnas-before-20261115`，再经原生应用管理重启 aria2bridge。
本次补丁文件 SHA-256 为 `1cd835c8ec9dcd42e736d3248735f67764210310bc3479e1ecdd475145ce3f59`。
回滚应恢复该备份并重启应用；不要覆盖下载数据、配置或 GID 绑定。

| 真机检查                                  | 结果                                                                        |
| ----------------------------------------- | --------------------------------------------------------------------------- |
| 已完成 Debian，GID `0000000000000003`     | bridge `complete`；中心 SQLite 自然同步为 `success` / `100.0`，未改库       |
| 配置 secret 后无 token RPC                | 拒绝                                                                        |
| 新目录直接 addUri，GID `0000000000000005` | 自动创建 `/vol1/1000/download/桥接自动目录实测-20261115/子目录`，此前未手建 |
| 下载文件                                  | Debian 官方 `SHA256SUMS`，628 字节；与重新获取的源文件逐字节一致            |
| 文件 SHA-256                              | `e1e6acaae273dde16414d88cd3d02cb01b1e10717d6f3f8eb8ce623eb6f6762e`          |
| 目录／文件 UID                            | 均为 1000（非 root）                                                        |
| 新任务结束状态                            | 原生和桥接均为 `complete`                                                   |

如实记录失败探针：此前 GID 4 使用的 Debian `robots.txt` URL 实际返回 404，原生任务报
`50331671 Resource not found`；它只证明目录可建，不证明下载成功。上述 GID 5 才是成功的字节级验证。
测试文件和任务保留；旧 qB 容器与数据未删除。以上是桥接层真实验收，不代替剪贴板端到端验收。

## 7. Mac 自动下载链路（2026-11-15）

Mac 程序仍只识别磁力和单个 HTTP(S) 文本链接，不把整段剪贴板上传。服务端按来源区分：
Mac 上报解析、分类后自动提交；普通 Web 导入默认只入库。普通网页继续复用原有爬虫，
逐项发现后自动提交；`.torrent` URL 复用有界种子导入。网页任务落盘保留来源，恢复／重试
仍按该来源处理。排队、下载中、暂停及已完成条目不重复提交；手动 Web 入库的待处理项
在之后收到 Mac 上报时可自动提交。异步网页受理不等于整页完成，任务错误须在中心重试。

已在用户授权后安装 `~/Applications/NAS 剪贴板代理.app`，并通过现有
`LaunchAgent.install` 注册 `com.qbnas.macagent` 登录项。`launchctl` 显示进程运行，
配置包含 RunAtLoad 与失败后重启。API Key 通过现有 Keychain helper 写入登录钥匙串，
未放进 plist、参数或日志；代理状态显示 `online=true`、`paused=false`、
`key_configured=true`、`key_rejected=false`，来源为钥匙串。构建签名校验与 79 项 Swift
自测通过；未实际注销／重新登录验证登录触发，也未做菜单栏人工点击验收。

### 7.1 实际剪贴板到完整文件验收

已部署中心镜像 `sha256:729cf7a5b730b2e6d90e69fad4524752e38ffabedcbf45324884be5055b920bc`。
以下输入通过本机 `pbcopy` 写入真实系统剪贴板，由已安装的正常代理捕获；不是直接调用 ingest API
替代剪贴板验收。每次均观察到代理发送时间更新、队列归零，并查询中心及原生下载中心结果：

| 剪贴板输入                                     | 实际结果                                                                                              |
| ---------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| `https://archlinux.org/download/`              | 原有网页爬虫发现 Arch Linux 磁力；分类为「其他」；自动提交 GID 6；最终中心 `success`、桥接 `complete` |
| Debian 13.7.0 arm64 netinst 官方种子转换的磁力 | 分类为「软件」；自动提交 GID 7；最终中心 `success`、桥接 `complete`                                   |
| 同一 Debian arm64 的官方 `.torrent` URL        | 代理返回 `duplicate`；原生任务仍只有一条，没有重复提交                                                |

两份完整文件均为 UID 1000，逐字节读取计算 SHA-256，并与官方发布值核对一致：

| 文件                                                       |     字节数 | SHA-256                                                            |
| ---------------------------------------------------------- | ---------: | ------------------------------------------------------------------ |
| `/vol1/1000/download/其他/archlinux-2026.11.01-x86_64.iso` | 1317568512 | `01bcdcf01af2f7d58f2794899c834770d25c9bfc945bd092b32bb66672a4a216` |
| `/vol1/1000/download/软件/debian-13.7.0-arm64-netinst.iso` |  735358976 | `6e93fa1759bd9d4b0fc11e938987de6967ee7de5297dac1be27c3a75cc17024b` |

校验来源：[Arch 官方下载页](https://archlinux.org/download/)及
[Debian arm64 SHA256SUMS](https://cdimage.debian.org/debian-cd/current/arm64/bt-cd/SHA256SUMS)。
Arch 被现有规则分到「其他」，这里只验证分类链执行和目录一致，不宣称分类语义全部准确。
测试后剪贴板留在上述公开 Debian 种子 URL，未读取或恢复原先私人剪贴板内容。

最终全量回归：**957 passed，覆盖率 86.72%**（门槛 79%）；172 个 Python 文件的
ruff check／format 检查、JavaScript 语法检查及 `git diff --check` 通过；桥接独立回归 **9 项通过**。
部署后 `/api/health` 三项均为 true。旧 qB 数据未迁移、未删除；未提交或推送代码。
这些是真实公开资源的端到端验收，不代表任意站点可抓取、任意种子有源，亦不覆盖长期运行、
断网／断电／磁盘满、浏览器按钮及注销登录测试。桥接 FPK 升级可能覆盖补丁。

## 8. Mac 提交结果通知（2026-11-15）

通知只报告已确认的提交结果，不把「受理」当「添加成功」：

- 磁力上报：`download_status` 为排队／下载中／暂停／已完成才提示「已添加到下载中心」；
  仅 accepted／duplicate 时提示「提交未确认」。
- 网页上报：先提示「网页已接收」；任务结束后按服务端回执提示「已确认提交」、
  「部分处理失败」、「提交未确认」或「未找到下载链接」。
- 服务端任务新增 `submitted`（曾观察到提交状态的唯一条目数，含已有任务，不代表本次新增或
  下载完成）、`submission_unknown`（历史或中断记录回执不完整）与 `submission_summary`；
  `POST /api/v1/ingest` 响应新增 `download_status`（当前条目状态，不是入库状态别名）。
- 通知正文只用固定文案与计数：不含链接、文件名、infohash 或服务器原始错误；不播放声音。
  点击只打开「设置」或下载中心（地址白名单校验，http(s) 且不含凭据）。
- 失败只提醒一次；本地去重提示最多 60 秒一次；连接恢复提示只在已提醒过失败且确有积压时出现。
- 网页任务随队列持久化，重启后继续跟踪；已结束任务不重放历史通知。
- 通知权限只能由菜单「允许系统通知」显式申请，菜单与设置窗口显示当前权限和最近一次结果；
  「发送测试通知」使用固定文本。

### 本次实测证据

| 检查           | 结果                                                                                                                                                                        |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Python 回归    | Python 3.11.18；**990 passed**，覆盖率 **87.50%**（门槛 79%）                                                                                                               |
| 静态检查       | ruff check、172 个 Python 文件 format --check、`node --check static/app.js`、`git diff --check` 通过                                                                        |
| Swift 自测     | **79 项通过**（含重启续跑、终态通知、隐私文本、限流与恢复、无 key、去重）                                                                                                   |
| 构建与安装     | 构建签名校验通过；安装副本与构建产物 SHA-256 均为 `6dd101855acc391a8e68afa9441047eb502e6e3ed4ad0391b26673206f9f425a`                                                        |
| 权限实测       | 用户在本机菜单显式授权并确认看到系统测试横幅；`UNUserNotificationCenter` 不再以未授权处理                                                                                   |
| 服务端部署     | 仅 rsync 中心源码／静态资源并重建中心容器；`/api/v1/health` 返回 200，version 3.1.0，qbit/crawler/store 均 ok                                                               |
| 真实剪贴板上报 | `https://archlinux.org/download/` → 任务 `737ada24b0ba4516ab4e4a28bf5ef80a`，`submitted=1`、`submission_unknown=false`、`errors=[]`；代理结果为「网页处理结束，已确认提交」 |
| 重启行为       | `launchctl kickstart -k` 后进程重新在线、队列 0、跟踪任务 0，未重放已结束任务通知，未再次弹钥匙串授权                                                                       |

已知限制与失败记录：

- ad-hoc 重新构建会改变代码身份，更新后首次读取钥匙串会弹「允许访问」；本次由用户点击
  「始终允许」后恢复。正式分发须用稳定签名，否则每次更新都可能重问。
- 真实网页任务的通知横幅由代理成功提交到系统通知中心，且同一权限下的测试横幅已由用户确认；
  本次未逐条目视确认真实任务横幅，也未实测点击跳转、通知分组与大量通知下的系统限流表现。
- 未做任务进行中强杀代理再恢复的实机验证；重启续跑与终态不重放由 79 项 Swift 自测覆盖。
- 跟踪任务按「上报时使用的中心地址」绑定；更换地址后旧任务不会被继续跟踪，也不会自动清理。
- 验收期间两次用 `pbcopy` 写入公开网址，覆盖了用户当时的剪贴板内容；未读取或恢复原内容。

## Tracker 自动刷新

设置面板的「Tracker 自动更新」提供开关、缓存条数、最近成功时间、下次刷新时间、错误状态与「立即刷新」。初始默认开启，可通过 `TRACKER_AUTO_UPDATE=false` 更改初始值；界面保存的开关优先于该初始值。

- 固定使用 ngosang `https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt` 与 `https://cf.trackerslist.com/all.txt` 两个 HTTPS 公共源，不接受自定义源或跟随重定向。启动先读取本地缓存，过期/无缓存时后台刷新，此后每 24 小时尝试一次；手动刷新后重新计算下次时间。
- 两源并发、各自最多 30 秒，响应各限 256 KiB；按源顺序合并去重，最多保留 200 条、单条最多 2048 字符。只接受 udp/http/https；cf 源中的 wss（WebTorrent）与当前下载桥接协议不兼容，明确过滤，不作为可用 Tracker。单源失败仍提交另一源结果，`last_error` 明确标注部分失败及失败源；全部失败才回退上次缓存。
- 缓存位于 `STORE_DB_PATH` 同目录同文件名的 `*.trackers.json`，包含开关与最后成功列表，原子写入。部署时应持久化该目录。全部源失败或写盘失败保留旧列表；持久化开始后即使请求取消，仍完成磁盘、内存与调度唤醒的完整提交，再传播取消。异常缓存（含极端时间溢出）非致命且不会部分应用；没有缓存时照常使用原始磁力提交。
- 仅新 `aria2.addUri` 追加缺失的 `tr`，保留原查询参数及已有 Tracker；不修改已有任务，也不调用桥接 `changeGlobalOption`。关闭后缓存保留，但停止自动刷新与追加；仍可手动刷新缓存。
- API：`GET /api/trackers` 查询；`PUT /api/trackers`（`{"enabled":true}`）保存；`POST /api/trackers/refresh` 刷新。写操作沿用现有鉴权。状态保留 `source` 字符串（ngosang）兼容旧前端，新增 `sources` 列出两个固定源。刷新返回状态中的 `last_error` 区分部分失败与全部失败/缓存回退，HTTP 200 不代表源刷新成功。
- 本地自动测试：`python -m pytest tests/test_trackers.py tests/test_tracker_frontend.py -q`。前端函数测试不替代浏览器布局验收；生产验收需独立核验源连通与 NAS 新任务 Tracker 行为，不能用旧任务作修改验证。

### Tracker 状态一致性回归

- 保存请求超时/断连后，页面以 GET 回读确认真实状态；回读也失败时开关显示不确定且禁用，可用「读取状态」恢复，不自动重复写入。
- 写盘期间取消（包括重复取消）须等磁盘、内存与调度状态完成同一提交后传播；网络阶段取消不提交；提交子任务被强制取消时不得忙循环。
- 异常缓存时间（包括 9999 年日期溢出）必须降级，并保持校验前状态，不得阻断启动。
- 对应自动回归位于 `tests/test_trackers.py` 与 `tests/test_tracker_frontend.py`；验收应同时覆盖正常响应、响应丢失、回读失败、两源去重/单源超时/全失败回退。
