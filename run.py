#!/usr/bin/env python3
"""Magnet Harvester — 磁力链接采集与分类服务

Usage:
    python run.py                    # 启动服务 (默认 http://127.0.0.1:8899，按 SERVICE_HOST/SERVICE_PORT 监听)
    uvicorn magnet_harvester.main:app --reload --host 127.0.0.1 --port 8899
"""

from __future__ import annotations

import uvicorn
from magnet_harvester.config import settings
from magnet_harvester.logger import uvicorn_log_config

if __name__ == "__main__":
    trusted_proxies = settings.TRUSTED_PROXY_IPS.strip()
    uvicorn.run(
        "magnet_harvester.main:app",
        host=settings.SERVICE_HOST,
        port=settings.SERVICE_PORT,
        reload=False,
        proxy_headers=bool(trusted_proxies),
        forwarded_allow_ips=trusted_proxies or "127.0.0.1",
        log_config=uvicorn_log_config(),
    )
