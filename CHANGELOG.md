# 更新日志

本项目按「新增 / 修改 / 修复 / 移除」记录每次推送的变更。

## 未发布

### 移除

- **旧 qBittorrent 客户端链与 qB 配置热替换**：删除 `qbit_client` 中的 qB 客户端 / 传输 / 同步 / 提交实现，仅保留下载中心链路复用的状态映射、路径与统计辅助；移除 `QBIT_*` 配置与 qB 配置热替换入口；`/api/health` 的 `qbittorrent` 字段保留为兼容别名（提交 `34a975d`）
- **qB/torrent/Docker-qB 残留**：清理文档、架构图、部署说明与测试注释中的旧 qBittorrent 标签与旧 Docker-qB 迁移说明；活代码内部名（`QBitRuntime` / `QBitSyncLoop` 等）按边界决定保留

### 修改

- **qB 异常状态透传真实原因**：`TorrentStatusMapper` 对 `error` / `missingFiles` / `unknown` 及无法识别的状态生成可读 `error_msg`（如 `qB 种子状态异常: missingFiles`），`reconcile_snapshot` 在同步时透传到条目并在状态恢复后自动清除；前端不再笼统显示「qB 状态暂时异常，正在重试」（同步层只报告状态，不存在自动重试），有真实原因时显示「下载失败 · 名称 · 原因」
- **厂牌识别开放化**：`StudioRule` 命中「厂牌 + YY MM DD 日期」格式但厂牌不在 `KNOWN_STUDIOS` 白名单时，不再落回「其他」，而是智能大小写后作为分类返回（排除纯数字/过短前缀的误匹配）；修复同类内容因白名单覆盖不全而一半归厂牌、一半归「其他」的不一致
- **下载提交预检与反馈**：`POST /api/download` 只受理 `pending` / `error` 状态的条目，响应新增 `skipped` 计数；全部不可提交时返回 `status: "skipped"` 且不创建后台任务；前端「已提交 N 个下载任务」改为显示服务端实际受理数与被跳过数，全部跳过时给出明确提示

### 修复

- **存储、检索与分页一致性**：拦截查询词中的 `\x00` 空字节回退 SQLite `LIKE` 被 C 层截断匹配全表（`P0-1`）；修复 `:memory:` 模式下空元组参数 `()` 误走 `executemany` 报错（`P2-2`）；加固 `SQLiteItemStore` 聚合缓存 `write_generation` 双阶段递增与 `_cache_epoch`/`WeakKeyDictionary` 防旧快照倒灌（`P1-1`）；修复历史脏行截断 Keyset 游标与 `unknown` 桶计数偏差（`P1-3`）、`store.search` 首尾空白清理与 v4 时间戳归一化迁移（`P2-3`）；`JobStore` 改按 `updated_at` 淘汰过期排队任务并在 `claim_resumable` 与停机退回路径统一约束 `max_attempts`（`P1-2`）
- **鉴权、反代信任链、脱敏与生命周期**：`TRUSTED_PROXY_IPS` 严格限定为空或内网/环回/链路本地/CGNAT 地址并挂载最外层 `TrustedProxyHeadersMiddleware`（拒绝 `*` 与公网地址），同时对 `GET /api/auth` 携带错误 `X-API-Key` 的探测共享失败限流（`P0-2`）；用零后台线程有界滑动窗口限流器替代 `limits.MemoryStorage` 防死键内存泄漏，`/ws` 统一复用 ASCII 安全常量时间比对（`P1-6`）；扩展日志与 `ErrorHandler` 字典键值、引号包裹字段及 URL userinfo 凭据脱敏（`P1-5`）；`.env` 持久化改用双引号反斜杠无损转义并做 `dotenv_values` 往返校验（`P0-5`）；`WSBroadcaster` 独立内部任务管理器确保停机先排空业务任务再冲刷关闭 WebSocket（`P2-4`）
- **爬虫、SSRF、磁力解析、分类与 Aria2 同步**：`_BLOCKED_NETWORKS` 与 `parse_trackers` 封堵 `::/96`、`::ffff:0:0:0/96`、`192.88.99.0/24` IPv6 过渡段 SSRF（`P0-3`）；`MagnetCrawler.crawl` 改按单调截止时间仅包裹队列等待，杜绝跨 `yield` 向消费端注入裸 `CancelledError` 并在管线取消前尽力落盘已发现条目（`P0-4`）；`PageFetcher` 在配置 `CRAWLER_EGRESS_PROXY` 时保持浏览器逐跳 SSRF 准入与二进制响应拦截、兜底清理半启动驱动进程并加锁保护共享 Browser，`DynamicPagePolicy` 保护含磁力的 `<dialog>` 弹窗（`P1-12`）；`MagnetPageWalker` 抑制已被浏览器救回详情页的早期 HTTP 假错误并用哨兵防 `_fetch_many` 死锁（`P2-6`）；`StudioRecognizer` 首部锚定与合法月日/连字符/四位年支持、非白名单厂牌让位于具体 `FallbackRule` 分类以防误杀软件版本号并加锁保护 `reload_rules()`（`P1-13`、`P2-7`）；`magnet_parser` 修复 `&quot;` 属性截断、`&#63;` 预检、`%3A%3F` 外层参数边界、多行 Base64 与同 Hash 4K/`tr=` 升级合并（`P2-1`）；筛选批量重分类默认跳过 `category_locked=True` 且重分类保留原 `error` 下载状态与抢锁集合边界（`P1-10`）；`Aria2BridgeClient` 补齐删库终态绑定清理、解锁前远程 GID 回填、相对 `save_path` 逐段净化与 `PUT /api/config` 5s 探测超时隔离（`P1-11`）
- **单页前端实时状态与重连治理**：`MagnetItemState` 引入正整数 `seenVersion` 解决同毫秒状态回滚并对齐服务端 `removed_at` 删除墓碑（`P1-4`）；`ReconnectingWebSocket` 设 `minUptime: 15000`、识别 `4429` 冷却降级并在连续握手前断开时探测提示反代配置（`P1-7`）；消除 `?init=none` 首屏重复拉取，新增 `itemsSyncPending` 保障断线重连失败后由 30s 轮询可靠补拉并重置过期分页游标（`P1-8`）；`scheduleItemsRefresh` 增加 `1000ms` 最大等待节流上限、全选框严格限定当前页渲染行并在切换筛选时清理隐藏勾选、服务端分页保持复合游标顺序、动态自定义分类删空返回 `200` 空列表（`P1-9`、`P2-5`）
- **Mac 菜单栏代理、部署脚本、Factory 沙箱与 CI**：Mac Agent 安装移交启用 `createsNewApplicationInstance = true` 并校验独立 PID 防自杀退出（`P0-6`），移除 `ingest` 404 永久删队列分支、新增 `configGeneration` 代次隔离、401 换新 Key 立即重试、403 异常图标提示、退出/卸载串行排空防日志重创目录、IPv6 `%25` zone 与尾点域名解析及 `StatusReport` URL 脱敏（`P0-7`、`P1-14`、`P2-8`、`P2-9`）；`scripts/factory/run_once.py` 改用 `git -c core.quotePath=false -z` 拦截中文/特殊受保护路径并纯 Python 校验 worktree `.git` 与配置防 `fsmonitor` 逃逸（`P0-8`）；`打包-导入包.sh` 预建 `venv/` 与透传 `PYPI_INDEX`，`install.sh` 升级前备份 `$APP` 并在构建/健康检查失败时成套回滚、修正 `old_line` 末行覆盖语义（`P1-15`、`P2-10`）；Dependabot 锁定 Docker `python` 3.11 次版本并补齐 `package.json` `lint` 检查范围（`P1-16`、`P2-10`）
- **qB 默认路径并发探测去重**：`/api/config` 清缓存后，并发下载任务会同时进入 `get_default_save_path` 重复探测并重复打印「基础路径（从分类 …）」日志；改用 double-checked locking 串行化探测，重复网络请求与日志消除
- **下载提交静默跳过留痕**：`HarvestPipeline._download_single_item` 在条目状态不允许提交（预检后并发改动）时补 debug 日志，便于诊断被静默跳过的条目

### 新增

- 测试：`test_bug_review_fixes.py` 与 `mac_agent/Sources/Tests/main.swift`（覆盖 34 项全栈审计缺陷的回归测试与 Hypothesis 随机化属性不变量测试）；`test_studio_recognizer.py`（厂牌开放识别与误匹配防护）；`reconcile_snapshot` 的 error_msg 透传/去重/恢复清除测试；`download` 预检受理数测试；全栈剩余审计修复回归测试（前端 Tracker 注入/服务端分页筛选/WS 退避、后端 SQLite/WS 鉴权限流/脱敏/HTTP Cookie 隔离/Singleflight、Factory 沙箱与部署脚本）
