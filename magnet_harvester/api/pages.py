"""Static page delivery endpoints."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import FileResponse

from magnet_harvester.paths import APP_ROOT

router = APIRouter()
STATIC_DIR = APP_ROOT / "static"


@router.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")
