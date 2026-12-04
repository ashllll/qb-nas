# Magnet Harvester — AGENTS.md

FastAPI 异步磁力采集服务：网页抓取 → 本地规则分类 → aria2 桥接（NAS 下载中心）；提供单页 Web UI、WebSocket 推送、Mac Agent ingest 与 Agent 工具接口。

版本 v3.0.0

## Project

- **Stack**: Python 3.11（固定，见 `.python-version`）· FastAPI · Pydantic v2 · Scrapling + Playwright · httpx
- **Entry point**: `run.py`（用 `magnet_harvester.config.settings` 启动 uvicorn）
- **Config**: `.env`（模板 `.env.example`），由 pydantic-settings 解析进 `magnet_harvester/config.py`
- **License**: MIT

## Environment

- **Python 3.11**。3.15 下 curl_cffi/Playwright 有已知 SIGSEGV；`scripts/preflight.sh` 会拒绝其他版本。
- 新 worktree：`bash scripts/worktree.sh <name>`。它从 `origin/main` 起分支，复用主仓 `.venv` / `node_modules`，并复制 `.husky/_`。
- 本地 `main` 可能落后；从 `origin/main` 开工，不要碰用户未提交的改动。
- 提交时 pre-commit 自动跑 `scripts/preflight.sh --staged`；推送前跑一次完整 `bash scripts/preflight.sh`。

## Commands

所有命令在仓库根目录执行。

```bash
# Setup（按 .python-version 建 3.11 venv）
uv sync --extra dev --locked
uv run scrapling install
cp .env.example .env

# Worktree
bash scripts/worktree.sh 64-api-timeout

# Run
python run.py

# Test
python -m pytest tests -q
python -m pytest tests -q --cov   # 覆盖率门槛 79%（pyproject.toml）

# Lint & format
.venv/bin/ruff check magnet_harvester tests
.venv/bin/ruff format magnet_harvester tests

# 机器闸门（与 CI 同一套）
bash scripts/preflight.sh          # uv lock --check + ruff check/format + pytest --cov
bash scripts/preflight.sh --staged # pre-commit 用：只对 staged Python 跑 ruff check/format
npm run check                      # npm 入口：lock + lint + coverage（不含 format）
```

## Architecture

单点装配：`main.py` lifespan → `assembly.build_runtime()` → `AppContext`。服务通过构造函数注入；状态变更经 transitions → `MessageBus` → `WSBroadcaster`，没有模块级可变全局。

组件图、模块表、数据流和项目结构见 [docs/agents/architecture.md](docs/agents/architecture.md)。

## Configuration

配置项以 `.env.example` / `config.py` 为准；原配置表与测试覆盖细目见[配置参考](/Users/llll/.proma/agent-workspaces/qb-nas/memory/configuration-reference.md)。

**安全**: 默认 `AUTH_MODE=trusted`——局域网内读写直接放行，非 loopback 且无 `API_KEY` 只告警不拒绝启动。`AUTH_MODE=strict` 时写接口必须带正确 `X-API-Key`（未配置 key 则 fail-closed 401），且非 loopback 无 key 也无 `ALLOW_INSECURE_WRITE_API` 时拒绝启动。`/ws` 在 strict 下用握手后第一帧认证，key 不进 URL。

## Conventions

- **Python 3.11**: 每个文件启用 `from __future__ import annotations`
- **Formatting**: ruff 行宽 100，提交前运行 `ruff format`
- **Types**: 新代码必须有类型标注，适配边界用 Protocol
- **Async**: API/爬虫/WebSocket/后台任务用异步；同步操作经 `asyncio.to_thread`
- **DI**: 构造函数注入；唯一容器 `AppContext`；禁止模块级可变全局
- **后台任务**: 使用 `BGTaskManager.create()`，禁用裸 `asyncio.create_task`
- **Events**: 状态变更经 `MessageBus.emit()` → `WSBroadcaster`，不得直接写 WebSocket。payload 的 `updated_at` 用 `utils/timeutil.utc_now()`（UTC-aware ISO），存储/API 不混用 naive/本地时间。
- **错误日志**: 结构化错误用 `ErrorHandler`；关键异常记录 traceback
- **Code search**: 结构查询用 `grep` / `read`；本仓库不依赖代码图工具。
- **Comments**: 注释、日志、错误与文档优先中文

## Testing

- **Framework**: pytest + pytest-asyncio (`asyncio_mode = auto` in `pyproject.toml`)
- **Test doubles**: 存储用 `InMemoryItemStore`，总线用 `NullBus`，手动装配 `AppContext`
- **生产链路验证**: 自动化测试（pytest 全绿）≠ 生产验收。真实站点/下载中心/NAS 链路验证用 `scripts/smoke_production.py`（可选，见 `docs/verification.md`），两者不可互相替代
- **机器闸门**: `scripts/preflight.sh` 跑 `uv lock --check` + `ruff check` + `ruff format --check` + `pytest --cov`（覆盖率门槛 79%）；CI 还构建 Docker 镜像并对 mac_agent 跑 Swift 自测

## 设计约束

- **集中装配**: `main.py` lifespan → `build_runtime()` 集中装配（ADR-0001）
- **阶段协议**: `CrawlPhase` / `ClassifyPhase` / `DownloadPhase` Protocol 支持实现热替换
- **配置热替换**: `QBitRuntime.replace_aria2_config()` 原子校验、持久化、替换客户端
- **SSRF**: 种子/发现 URL 经 `url_validator` 拦截 loopback、link-local、multicast、RFC1918；HTTP 禁自动重定向（`follow_redirects=False`），逐跳准入；浏览器子请求经 `page.route` 逐次复查
- **DNS TOCTOU 残差**: `admit` 的解析结果没有钉到实际连接，HTTP/浏览器路径均存在 rebinding 窗口；当前接受并记录在 `docs/specs/2026-11-12-dns-toctou-residual.md`
- **本地分类**: 分类完全用本地规则，不调用外部 AI 服务

## Agent docs

- [architecture.md](docs/agents/architecture.md) — 组件图、模块表、数据流、项目结构
- [development-workflow.md](docs/agents/development-workflow.md) — 架构/缺陷优化流程
- [github-workflow.md](docs/agents/github-workflow.md) — 本仓库的 gh/git 约束
- [issue-tracker.md](docs/agents/issue-tracker.md) — GitHub Issues 约定
- [triage-labels.md](docs/agents/triage-labels.md) — 标签词表
- [domain.md](docs/agents/domain.md) — 领域文档约定

提交、推送、关闭 issue 只在当前任务明确授权时执行；未授权先问。

## 记忆维护

全局偏好见 [user_profile.md](/Users/llll/.proma/memory/user_profile.md)；项目专题见 [MEMORY.md](/Users/llll/.proma/agent-workspaces/qb-nas/memory/MEMORY.md)。地图只留全局护栏（≤4000 非空白字），细节下沉主题并同步索引；按证据更新，过期内容可恢复归档。

Tracker 只在新磁力提交时追加 `tr`，不得调用桥接的 `changeGlobalOption`（仅返回 OK），不得改已有下载任务。
