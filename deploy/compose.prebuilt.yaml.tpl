# qb-nas 中心服务 · 预构建镜像版 Compose 模板（供离线 tar 导入或 GHCR 预构建镜像使用，无需 build 段）
name: @@PROJECT@@

services:
  center:
    image: @@IMAGE@@
    container_name: @@CONTAINER@@
    restart: unless-stopped
    init: true
    stop_grace_period: 20s
    read_only: true
    shm_size: "256m"
    tmpfs:
      - /tmp:size=256m,mode=1777
    security_opt:
      - no-new-privileges:true
    environment:
      SERVICE_HOST: 0.0.0.0
      SERVICE_PORT: "8899"
      STORE_DB_PATH: /data/magnet_items.db
      APP_ROOT: /app
      ENV_FILE: /config/.env
      TZ: UTC
    ports:
      - "@@BIND_IP@@:@@HOST_PORT@@:8899"
    volumes:
      - @@CONFIG_DIR@@:/config
      - @@DATA_DIR@@:/data
      - @@LOG_DIR@@:/logs
    logging:
      driver: json-file
      options:
        max-size: "20m"
        max-file: "5"
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8899/api/health', timeout=4).status == 200 else 1)"]
      interval: 30s
      timeout: 6s
      start_period: 45s
      retries: 3
