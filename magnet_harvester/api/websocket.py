"""
WebSocket broadcaster — manages active connections and broadcasts events.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from magnet_harvester.bus import Event, MessageBus
from magnet_harvester.store import ItemStore
from magnet_harvester.utils.auth import (
    _safe_compare,
    check_auth_fail_rate_limit,
    expected_api_key,
    is_auth_rate_limited,
    resolve_auth,
)
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.serializers import item_payload

log = logging.getLogger(__name__)
router = APIRouter()

_INIT_PAGE_SIZE = 500
_CLIENT_QUEUE_MAX = 32
_INIT_QUEUE_MAX = 1000
_SEND_TIMEOUT = 3.0
_CLOSE_SLOW = 1013
_MAX_WS_CONNECTIONS = 100
_AUTH_TIMEOUT_SECONDS = 8.0


@dataclass
class _Client:
    ws: WebSocket
    queue: asyncio.Queue[str]
    limit: int
    sender: asyncio.Task | None = None


def _json_serializer(obj: Any) -> str:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=_json_serializer)


class WSBroadcaster:
    """Subscribes to MessageBus and broadcasts events to all active WebSocket clients."""

    def __init__(
        self,
        bus: MessageBus,
        store: ItemStore | None = None,
        *,
        init_max_items: int | None = _INIT_PAGE_SIZE,
        max_connections: int = _MAX_WS_CONNECTIONS,
        task_manager: BGTaskManager | None = None,
    ):
        self._bus = bus
        self._store = store
        self._init_max_items = init_max_items
        self._max_connections = max(1, int(max_connections))
        self._owns_task_manager = task_manager is None
        self._task_manager = task_manager if task_manager is not None else BGTaskManager()
        self._clients: dict[WebSocket, _Client] = {}
        self._active_ws: set[WebSocket] = set()
        self._preauth_count: int = 0
        bus.subscribe(None, self._on_event)

    def try_acquire_preauth(self) -> bool:
        if len(self._clients) + self._preauth_count >= self._max_connections:
            return False
        self._preauth_count += 1
        return True

    def release_preauth(self) -> None:
        if self._preauth_count > 0:
            self._preauth_count -= 1

    def add(self, ws: WebSocket):
        if ws in self._clients:
            return
        client = _Client(ws=ws, queue=asyncio.Queue(), limit=_CLIENT_QUEUE_MAX)
        self._clients[ws] = client
        self._active_ws.add(ws)
        client.sender = BGTaskManager.spawn(
            self._sender_loop(client),
            task_manager=self._task_manager,
            name="ws-sender",
        )

    def _register_initializing(self, ws: WebSocket) -> None:
        client = _Client(ws=ws, queue=asyncio.Queue(), limit=_INIT_QUEUE_MAX)
        previous = self._clients.pop(ws, None)
        if previous is not None and previous.sender is not None:
            previous.sender.cancel()
        self._active_ws.discard(ws)
        self._clients[ws] = client

    def remove(self, ws: WebSocket):
        client = self._clients.pop(ws, None)
        self._active_ws.discard(ws)
        if client is not None and client.sender is not None:
            client.sender.cancel()

    def shutdown(self):
        self._bus.unsubscribe(None, self._on_event)
        for ws in list(self._clients):
            self.remove(ws)
            try:
                asyncio.get_running_loop()
                BGTaskManager.spawn(
                    self._close_ws(ws, 1001, "server shutting down"),
                    task_manager=self._task_manager,
                    name="ws-shutdown-close",
                )
            except RuntimeError:
                pass

    async def aclose(self) -> None:
        self._bus.unsubscribe(None, self._on_event)
        clients = list(self._clients.values())
        pending_joins = [
            c.queue.join()
            for c in clients
            if c.sender is not None and not c.sender.done() and not c.queue.empty()
        ]
        if pending_joins:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending_joins, return_exceptions=True),
                    timeout=1.0,
                )
            except asyncio.TimeoutError:
                pass
        sockets = [c.ws for c in clients]
        senders = [c.sender for c in clients if c.sender is not None]
        for ws in sockets:
            self.remove(ws)
        if senders:
            await asyncio.gather(*senders, return_exceptions=True)
        if sockets:
            await asyncio.gather(
                *(self._close_ws(ws, 1001, "server shutting down") for ws in sockets),
                return_exceptions=True,
            )
        if self._owns_task_manager:
            await self._task_manager.shutdown()

    @property
    def active_count(self) -> int:
        return len(self._active_ws)

    async def _send_text(self, ws: WebSocket, data: str) -> None:
        await asyncio.wait_for(ws.send_text(data), timeout=_SEND_TIMEOUT)

    async def send_init(self, ws: WebSocket, items: list):
        await self._send_text(ws, _dumps({"type": "init", "items": items}))

    async def send_init_from_store(self, ws: WebSocket):
        if self._store is None:
            await self.send_init(ws, [])
            await self._send_init_done(ws, 0)
            return

        after_hash: str | None = None
        delivered: set[str] = set()
        first_page = True
        while True:
            if getattr(ws, "client_state", None) == WebSocketState.DISCONNECTED:
                return
            page_limit = _INIT_PAGE_SIZE
            if self._init_max_items is not None:
                remaining = max(self._init_max_items - len(delivered), 0)
                if remaining == 0 and not first_page:
                    store_total = await self._store_total(len(delivered))
                    await self._send_init_done(
                        ws,
                        total=store_total,
                        delivered=len(delivered),
                        truncated=store_total > len(delivered),
                    )
                    return
                page_limit = min(page_limit, remaining) if remaining else 0

            if page_limit == 0:
                await self.send_init(ws, [])
                store_total = await self._store_total(0)
                await self._send_init_done(
                    ws, total=store_total, delivered=0, truncated=store_total > 0
                )
                return

            page, last_raw_hash, raw_count = await self._store.page_after_hash(
                after_hash=after_hash, limit=page_limit
            )
            payloads = [item_payload(item) for item in page if item.hash not in delivered]
            if self._init_max_items is not None:
                payloads = payloads[: max(self._init_max_items - len(delivered), 0)]
            delivered.update(item["hash"] for item in payloads)
            if first_page:
                await self.send_init(ws, payloads)
                first_page = False
            elif payloads:
                await self._send_text(ws, _dumps({"type": "init_page", "items": payloads}))

            reached_cap = (
                self._init_max_items is not None and len(delivered) >= self._init_max_items
            )
            if (
                raw_count < page_limit
                or last_raw_hash is None
                or last_raw_hash == after_hash
                or reached_cap
            ):
                store_total = (
                    await self._store_total(len(delivered)) if reached_cap else len(delivered)
                )
                await self._send_init_done(
                    ws,
                    total=store_total,
                    delivered=len(delivered),
                    truncated=reached_cap and store_total > len(delivered),
                )
                return
            after_hash = last_raw_hash

    async def _store_total(self, fallback: int) -> int:
        count_fn = getattr(self._store, "count", None)
        if callable(count_fn):
            try:
                return max(int(await count_fn()), fallback)
            except Exception:
                return fallback
        return fallback

    async def _send_init_done(
        self,
        ws: WebSocket,
        total: int,
        *,
        delivered: int | None = None,
        truncated: bool = False,
        skipped: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "type": "init_done",
            "total": total,
            "delivered": total if delivered is None else delivered,
            "truncated": truncated,
        }
        if skipped:
            payload["skipped"] = True
        await self._send_text(ws, _dumps(payload))

    async def _finish_initialization(self, ws: WebSocket) -> None:
        client = self._clients.get(ws)
        if client is None:
            return
        if client.queue.qsize() < _CLIENT_QUEUE_MAX:
            client.limit = _CLIENT_QUEUE_MAX
        self._active_ws.add(ws)
        client.sender = BGTaskManager.spawn(
            self._sender_loop(client),
            task_manager=self._task_manager,
            name="ws-sender",
        )

    async def _sender_loop(self, client: _Client) -> None:
        failed = False
        cancelled = False
        try:
            while True:
                data = await client.queue.get()
                try:
                    state = getattr(client.ws, "client_state", None)
                    if isinstance(state, WebSocketState) and state != WebSocketState.CONNECTED:
                        failed = True
                        break
                    async with asyncio.timeout(_SEND_TIMEOUT):
                        await client.ws.send_text(data)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except Exception as exc:
                    log.warning("WebSocket 发送失败，断开连接: %s", exc)
                    failed = True
                    break
                finally:
                    client.queue.task_done()
                    if (
                        client.limit > _CLIENT_QUEUE_MAX
                        and client.queue.qsize() < _CLIENT_QUEUE_MAX
                    ):
                        client.limit = _CLIENT_QUEUE_MAX
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not cancelled:
                self._detach(client)
            if failed:
                await self._close_ws(client.ws, _CLOSE_SLOW, "send failed")

    def _detach(self, client: _Client) -> None:
        if self._clients.get(client.ws) is client:
            self._clients.pop(client.ws, None)
            self._active_ws.discard(client.ws)

    def _drop_client(self, client: _Client, reason: str) -> None:
        if self._clients.get(client.ws) is not client:
            return
        self._detach(client)
        if client.sender is not None:
            client.sender.cancel()
        try:
            BGTaskManager.spawn(
                self._close_ws(client.ws, _CLOSE_SLOW, reason),
                task_manager=self._task_manager,
                name="ws-close-slow",
            )
        except RuntimeError:
            pass

    @staticmethod
    async def _close_ws(ws: WebSocket, code: int, reason: str) -> None:
        try:
            await ws.close(code=code, reason=reason)
        except Exception:
            log.debug("WebSocket close 失败（连接可能已断开）", exc_info=True)

    async def handle_connection(
        self, ws: WebSocket, already_accepted: bool = False, *, skip_init: bool = False
    ):
        if not already_accepted:
            await ws.accept()
        if (
            len(self._clients) + self._preauth_count >= self._max_connections
            and ws not in self._clients
        ):
            log.warning("WebSocket 连接数达到上限（%d），拒绝新连接", self._max_connections)
            await self._close_ws(ws, _CLOSE_SLOW, "too many connections")
            return
        self._register_initializing(ws)
        try:
            try:
                if skip_init:
                    await self._send_init_done(ws, 0, delivered=0, skipped=True)
                else:
                    await self.send_init_from_store(ws)
                await self._finish_initialization(ws)
            except Exception:
                log.exception("send_init_from_store 失败")
                await self._close_ws(ws, 1011, "initialization failed")
                return

            while True:
                try:
                    raw = await asyncio.wait_for(ws.receive_text(), timeout=300)
                except asyncio.TimeoutError:
                    log.info("WebSocket 空闲超时（5 分钟），关闭连接")
                    await self._close_ws(ws, 1000, "idle timeout")
                    break
                except WebSocketDisconnect:
                    break
                except Exception as exc:
                    log.warning("WebSocket receive_text() 异常，断开连接: %s", exc)
                    break
                await self.handle_client_message(ws, raw)
        except WebSocketDisconnect:
            pass
        finally:
            client = self._clients.pop(ws, None)
            self._active_ws.discard(ws)
            if client is not None and client.sender is not None:
                client.sender.cancel()
                current = asyncio.current_task()
                try:
                    await client.sender
                except asyncio.CancelledError:
                    if current is not None and current.cancelling():
                        raise
                except Exception:
                    log.debug("WebSocket sender 任务退出时发生异常", exc_info=True)

    async def handle_client_message(self, ws: WebSocket, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            if raw.strip().lower() == "ping":
                await self._send_control(ws, {"type": "pong"})
                return
            await self._send_control(ws, {"type": "error", "message": "invalid_json"})
            return
        if not isinstance(payload, dict):
            await self._send_control(ws, {"type": "error", "message": "invalid_message"})
            return

        message_type = str(payload.get("type", "")).lower()
        if message_type == "auth":
            required_key = expected_api_key()
            if required_key:
                provided = str(payload.get("token") or payload.get("api_key") or "").strip()
                if not provided or not _safe_compare(provided, required_key):
                    await self._send_control(ws, {"type": "error", "message": "unauthorized"})
                    return
            await self._send_control(ws, {"type": "auth_ok"})
        elif message_type == "ping":
            await self._send_control(ws, {"type": "pong"})
        elif message_type not in {"pong", "ack"}:
            await self._send_control(
                ws,
                {"type": "error", "message": "unsupported_message", "received_type": message_type},
            )

    async def _send_control(self, ws: WebSocket, payload: dict[str, Any]) -> None:
        data = _dumps(payload)
        client = self._clients.get(ws)
        if client is not None and client.sender is not None and not client.sender.done():
            if client.queue.qsize() >= client.limit:
                self._drop_client(client, "client too slow")
                return
            client.queue.put_nowait(data)
            return
        try:
            await self._send_text(ws, data)
        except Exception:
            log.debug("_send_control send_text 失败（连接可能已断开）", exc_info=True)
            self.remove(ws)

    async def _on_event(self, event: Event):
        if not self._clients:
            return
        try:
            data = _dumps(event.as_dict())
        except Exception as e:
            log.warning("WebSocket JSON 序列化失败: %s — %s，降级序列化", event.type.value, e)
            safe_dict: dict[str, object] = {"type": event.type.value}
            for k, v in event.data.items():
                try:
                    json.dumps(v, ensure_ascii=False, default=_json_serializer)
                    safe_dict[k] = v
                except Exception:
                    safe_dict[k] = repr(v)
            try:
                data = _dumps(safe_dict)
            except Exception:
                data = _dumps({"type": event.type.value, "error": "serialization_failed"})

        for client in list(self._clients.values()):
            if client.queue.qsize() >= client.limit:
                log.warning("WebSocket 客户端发送积压达到上限（%d），断开连接", client.limit)
                self._drop_client(client, "client too slow")
                continue
            client.queue.put_nowait(data)


def _key_matches(supplied: str, expected: str) -> bool:
    return bool(supplied) and bool(expected) and _safe_compare(supplied, expected)


async def _first_frame_api_key(ws: WebSocket) -> tuple[str, str]:
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=_AUTH_TIMEOUT_SECONDS)
        payload = json.loads(raw)
    except Exception:
        return "", ""
    if not isinstance(payload, dict) or str(payload.get("type", "")).lower() != "auth":
        return "", ""
    return str(payload.get("api_key") or "").strip(), "auth"


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    app = getattr(ws, "app", None)
    app_state = getattr(app, "state", None) if app is not None else None
    ctx = getattr(app_state, "ctx", None) if app_state is not None else None
    if ctx is None:
        log.error("WebSocket 连接被拒绝：上下文未初始化")
        await WSBroadcaster._close_ws(ws, 1011, "context not available")
        return

    auth = resolve_auth(ws)
    if not auth.host_ok or not auth.origin_ok:
        log.warning("WebSocket 连接被拒绝：%s", auth.reason)
        await WSBroadcaster._close_ws(ws, 4403, auth.reason)
        return

    broadcaster = getattr(getattr(ctx, "app_services", None), "broadcaster", None)
    preauth_acquired = False
    try_acquire = getattr(broadcaster, "try_acquire_preauth", None)
    release_preauth = getattr(broadcaster, "release_preauth", None)
    if callable(try_acquire):
        if not try_acquire():
            log.warning("WebSocket 连接数达到上限，握手前拒绝新连接")
            await WSBroadcaster._close_ws(ws, _CLOSE_SLOW, "too many connections")
            return
        preauth_acquired = True

    try:
        expected = expected_api_key(ws)
        await ws.accept()
        if not auth.ws_allowed:
            reason = "auth_not_configured" if auth.reason == "no_key_configured" else auth.reason
            log.warning("WebSocket 连接被拒绝（fail-closed）：%s", reason)
            await WSBroadcaster._close_ws(ws, 4401, reason)
            return
        if auth.ws_requires_key and not auth.trusted:
            if is_auth_rate_limited(ws):
                log.warning("WebSocket 鉴权已处于限流窗口，直接拒绝连接")
                await WSBroadcaster._close_ws(ws, 4429, "auth_rate_limited")
                return
            frame_key, _ = await _first_frame_api_key(ws)
            if not _key_matches(frame_key, expected):
                if not check_auth_fail_rate_limit(ws):
                    log.warning("WebSocket 鉴权失败次数过多，触发限流")
                    await WSBroadcaster._close_ws(ws, 4429, "auth_rate_limited")
                    return
                reason = "api_key_invalid" if frame_key else "api_key_missing"
                log.warning("WebSocket 鉴权失败：%s", reason)
                await WSBroadcaster._close_ws(ws, 4401, reason)
                return
        try:
            await ws.send_text(
                _dumps({"type": "hello", "auth_required": auth.required, "mode": auth.mode})
            )
        except Exception:
            log.debug("hello 发送失败（连接可能已断开）", exc_info=True)
            return
        if broadcaster:
            if preauth_acquired and callable(release_preauth):
                release_preauth()
                preauth_acquired = False
            skip_init = (ws.query_params.get("init") or "").strip().lower() == "none"
            await broadcaster.handle_connection(ws, already_accepted=True, skip_init=skip_init)
        else:
            log.error("WebSocket 连接被拒绝：broadcaster 未初始化")
            await WSBroadcaster._close_ws(ws, 1011, "broadcaster not ready")
    finally:
        if preauth_acquired and callable(release_preauth):
            release_preauth()
