# QBNAS 剪贴板代理（Mac 端）

菜单栏小代理：**只读剪贴板文本**，只认 `magnet:` 和单个 `http(s)://` 网址，通过 `POST /api/v1/ingest` 交给 NAS。
解析、抓取、分类、入库、下载全在 NAS 上；这台 Mac 只负责“看见并上报”。

## 组成

| 路径                             | 作用                                                                                                   |
| -------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `Sources/Core/Classifier.swift`  | 纯函数：剪贴板文本 → 磁力/网址；infohash 归一化（hex/base32）、sha256 摘要、磁力 8192 字符上限         |
| `Sources/Core/QueueStore.swift`  | GRDB.swift SQLite 队列与最近结果（`agent.sqlite3`，WAL + FULLFSYNC，自动迁移旧 `state.json`）          |
| `Sources/Core/APIClient.swift`   | `GET /api/v1/health`、`GET /api/auth`、`POST /api/v1/ingest`、`GET /api/v1/jobs/{id}`（`X-API-Key`）   |
| `Sources/Core/Notice.swift`      | 纯函数：上报/任务结果 → 固定文案的系统通知                                                             |
| `Sources/Core/AgentCore.swift`   | Swift Concurrency `actor` 状态机：每秒轮询 → 去重 → 入队 → 发送 → 退避重试；离线/恢复/暂停/授权全在这里 |
| `Sources/Core/Settings.swift`    | 地址/暂停放 UserDefaults；API Key 只从钥匙串读（支持局域网默认 `http://` / 公网默认 `https://`）       |
| `Sources/Core/Keychain.swift`    | 钥匙串条目 `com.qbnas.macagent` / `apiKey`（三态结果区分未设置与访问故障）                             |
| `Sources/Core/LaunchAgent.swift` | 基于 `SMAppService.agent` 的嵌入式登录项 `com.qbnas.macagent`（含旧用户 plist 一次性清理）             |
| `Sources/Core/Installer.swift`   | 纯 Foundation 原子安装（`replaceItemAt` 到 `~/Applications`）与核心卸载（App 移废纸篓在 App 层完成）   |
| `Sources/Core/MenuModel.swift`   | 菜单文案纯函数（在线/离线/暂停/没 key/最近结果）                                                       |
| `Sources/App/*`                  | AppKit 菜单栏、状态图标、系统通知适配、SwiftUI 设置/自检/安装窗口、无头模式                            |
| `Sources/Tests/main.swift`       | SwiftPM 纯逻辑与属性自测（`swift run QBNASSelftest`）                                                  |
| `build.sh`                       | SwiftPM 构建并打包 `.app`（内嵌 LaunchAgent plist + iconutil + ad-hoc 签名），不需要 Xcode 工程        |
| `Tools/make_icon.swift`          | 生成 AppIcon.icns                                                                                      |

## 构建与自测

```bash
cd mac_agent
./build.sh                 # → build/NAS 剪贴板代理.app（内部调用 swift build -c release）
swift build                # 编译 QBNASCore / QBNASAgent / QBNASSelftest（含 StrictConcurrency）
swift run QBNASSelftest    # 运行全部纯逻辑与属性自测（不碰钥匙串/真实网络）
```

端到端验收（真剪贴板 + 假 NAS + 无头模式）依赖本机另行保留的公共工具脚本，不在本仓库内；仓库内及 CI `mac-agent-swiftpm` 任务可验证 SwiftPM 全量编译与 `QBNASSelftest` 自测。

## 行为细节（做的时候定下的规则）

- **只认两种输入**：文本里出现 `magnet:?xt=urn:btih:` 就取那个 token；整段文本必须是一个 `http(s)://` 网址才算（一句话里夹网址不收，避免把整段文档里的链接都收走）。其余内容连内容都不读进日志。
- **标准上限**：扫描上限 16 KB、网址上限 2048 字符、磁力上限 8192 字符；超了直接忽略。
- **自动下载**：新磁力在 NAS 分类后自动提交；普通网页交给原有爬虫，发现磁力后逐条分类、提交；以 `.torrent` 结尾的网址走种子解析。网页任务失败须在中心重试，不代表整页已下载成功。Web 手动导入默认仍只入库。
- **去重**：本地按 sha256 与归一化 infohash 记 300 秒窗口；队列里没发出去的同一个 infohash 不会重复入队。NAS 侧再按 `event_id` 幂等、按 infohash 归一；排队、下载中、暂停与已完成项目不重复提交。
- **重启不重收**：启动时把当前剪贴板 changeCount 记为“已处理”，所以登录自启 / 退出重开都不会把旧内容再收一遍。
- **离线**：健康探测在线 10 秒一次、离线 4 秒一次；发送失败按 3/6/12/30/60/120/300 秒退避（带抖动），恢复在线时把整个队列提前唤醒。
- **暂停**：暂停期间不读剪贴板，只记 changeCount；恢复后不会补收暂停时复制的内容。
- **服务端拒收**（HTTP 400/404/422，或 `status=rejected`）：记为结论出队，不无限重试；原因写进最近结果。
- **API Key 被拒**（401/403）：图标变红、队列保留、60 秒后再试；在「设置」里换 key 后自动恢复。
- **不落全文**：`agent.sqlite3`（GRDB WAL）只有匹配到的链接与任务状态；`status.json` 只有状态与短摘要；`agent.log` 只写类型、哈希前 8 位、域名、结果。
- **提交结果通知**：只报已确认的提交——磁力看 `download_status`，网页等任务结束看 `submitted`/`submission_unknown`；accepted/duplicate 只算受理。正文固定文案、不含链接/文件名/hash/原始错误，不播放声音；点击只打开设置或下载中心。权限只能从菜单「允许系统通知」显式申请，「发送测试通知」用于自检。失败提醒一次，去重提示最多 60 秒一次，恢复提示只在确有积压时出现；网页任务随队列持久化，重启继续跟踪且不重放已结束通知。

## 坑

- **安装与钥匙串权限**：受限沙箱可能无法写入用户应用目录、登录项或访问 Keychain；遇到限制应由用户双击 app，通过安装窗口与设置保存 Key，不能绕过系统授权。本次真机安装及钥匙串读取结果见[验收记录](../docs/verification.md)。
- **ad-hoc 签名**：每次重新构建签名都会变，钥匙串可能会再问一次“允许访问”；本机自用可接受，分发要正式签名。
- **ATS**：`Info.plist` 里启用最小权限 `NSAllowsLocalNetworking=true`（不开启全局 `NSAllowsArbitraryLoads`），仅放行局域网 HTTP 访问，公网地址强制走 HTTPS。
- **菜单栏图标颜色**：图标是实时绘制的非 template 图，浅色/深色菜单栏都能看清；状态点颜色才是关键信息。
- **macOS 可能弹一次剪贴板访问提示**：允许即可，和辅助功能权限无关。
