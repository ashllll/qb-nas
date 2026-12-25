# syntax=docker/dockerfile:1
# qb-nas 中心服务（Magnet Harvester）Multi-stage + uv 镜像（P1-23 / P1-24）
#   构建上下文 = 仓库根目录（命中根 .dockerignore）；镜像内以 uid:gid 1000:1001 运行。

FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS builder

COPY --from=ghcr.io/astral-sh/uv:0.6.14@sha256:3362a526af7eca2fcd8604e6a07e873fb6e4286d8837cb753503558ce1213664 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# 国内 NAS 直连 pypi.org 常超时：构建时可传 --build-arg PYPI_INDEX=https://mirrors.aliyun.com/pypi/simple/
ARG PYPI_INDEX=""
ARG WITH_BROWSER=0

WORKDIR /app

# 第一段依赖层：先拷锁文件与打包元数据，改应用代码不击穿依赖缓存
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN set -eux; \
    if [ -n "$PYPI_INDEX" ]; then export UV_DEFAULT_INDEX="$PYPI_INDEX"; fi; \
    if [ "$WITH_BROWSER" = "1" ]; then \
      uv sync --frozen --no-dev --no-install-project --extra browser; \
    else \
      uv sync --frozen --no-dev --no-install-project; \
    fi

# 第二段元数据层：editable 安装（不传 --no-editable），写入 .pth 与 .dist-info，
# 既让 importlib.metadata.version("magnet-harvester") 生效，又避免双份代码与 Path(__file__) 路径漂移。
COPY magnet_harvester ./magnet_harvester
RUN set -eux; \
    if [ -n "$PYPI_INDEX" ]; then export UV_DEFAULT_INDEX="$PYPI_INDEX"; fi; \
    if [ "$WITH_BROWSER" = "1" ]; then \
      uv sync --frozen --no-dev --extra browser; \
    else \
      uv sync --frozen --no-dev; \
    fi

# ── Runtime 阶段 ────────────────────────────────────────────────────────────
FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS runtime

ARG WITH_BROWSER=0

# 容器 TZ 只影响日志与容器内本地钟，不参与数据语义：数据/接口时间戳一律 UTC-aware（约定 §1）。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    APP_ROOT=/app \
    PYTHONPATH=/app \
    PATH="/app/.venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=UTC

WORKDIR /app

# 显式创建与 NAS 宿主机对齐的 1000:1001 账户及默认可写数据目录，避免裸跑镜像时 SQLite 写入失败
RUN set -eux; \
    groupadd -g 1001 app; \
    useradd -u 1000 -g 1001 -m -s /usr/sbin/nologin app; \
    mkdir -p /app/data; \
    chown 1000:1001 /app/data

COPY --from=builder --chown=1000:1001 /app/.venv /app/.venv
COPY --chown=1000:1001 magnet_harvester ./magnet_harvester
COPY --chown=1000:1001 static ./static
COPY --chown=1000:1001 config ./config
COPY --chown=1000:1001 pyproject.toml ./pyproject.toml

# 可选浏览器兜底：仅当 WITH_BROWSER=1 时在 runtime 安装 Chromium 及系统库并同层清理 apt 缓存
RUN set -eux; \
    if [ "$WITH_BROWSER" = "1" ]; then \
      mkdir -p "$PLAYWRIGHT_BROWSERS_PATH"; \
      /app/.venv/bin/playwright install --with-deps chromium; \
      chown -R 1000:1001 "$PLAYWRIGHT_BROWSERS_PATH"; \
      rm -rf /var/lib/apt/lists/*; \
    fi

# 构建来源：放在 COPY 之后，避免每次 commit 变化打穿依赖层缓存
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=$GIT_COMMIT
LABEL org.opencontainers.image.revision=$GIT_COMMIT

USER 1000:1001

EXPOSE 8899

HEALTHCHECK --interval=30s --timeout=6s --start-period=45s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8899/api/health', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "magnet_harvester.main"]
