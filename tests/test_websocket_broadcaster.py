"""
Test WSBroadcaster — WebSocket event broadcast service.
"""

import sys
import os
import asyncio
import json

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi import WebSocketDisconnect

from magnet_harvester.bus import MessageBus, Event, EventType
from magnet_harvester.api.websocket import WSBroadcaster


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send_text(self, data: str):
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = True


async def _wait_for(predicate, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


class LifecycleWebSocket(FakeWebSocket):
    def __init__(self, incoming: list[str]):
        super().__init__()
        self.incoming = list(incoming)
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        if self.incoming:
            return self.incoming.pop(0)
        raise WebSocketDisconnect()


@pytest.mark.asyncio
async def test_subscribes_to_bus_on_init():
    bus = MessageBus()
    WSBroadcaster(bus=bus)

    # WSBroadcaster should have subscribed to bus
    assert len(bus._global_subscribers) == 1


@pytest.mark.asyncio
async def test_broadcasts_event_to_all_connected_ws():
    bus = MessageBus()
    broadcaster = WSBroadcaster(bus=bus)

    ws1 = FakeWebSocket()
    ws2 = FakeWebSocket()
    broadcaster.add(ws1)
    broadcaster.add(ws2)

    event = Event(EventType.MAGNET_FOUND, {"item": {"hash": "ABC", "name": "Test"}})
    await bus.emit(event)
    await _wait_for(lambda: len(ws1.sent) == 1 and len(ws2.sent) == 1)

    assert len(ws1.sent) == 1
    assert len(ws2.sent) == 1
    data = json.loads(ws1.sent[0])
    assert data["type"] == "magnet_found"
    broadcaster.shutdown()


@pytest.mark.asyncio
async def test_removes_dead_ws_on_broadcast_failure():
    bus = MessageBus()
    broadcaster = WSBroadcaster(bus=bus)

    good_ws = FakeWebSocket()
    bad_ws = FakeWebSocket()

    # Make bad_ws raise on send
    async def raise_on_send(_):
        raise RuntimeError("Connection closed")

    bad_ws.send_text = raise_on_send

    broadcaster.add(good_ws)
    broadcaster.add(bad_ws)

    event = Event(EventType.STORE_CHANGED, {"item": {}})
    await bus.emit(event)
    await _wait_for(lambda: len(good_ws.sent) == 1 and bad_ws.closed)

    # bad_ws should be removed, good_ws should still receive
    assert len(good_ws.sent) == 1
    assert bad_ws not in broadcaster._active_ws
    broadcaster.shutdown()


@pytest.mark.asyncio
async def test_send_init_sends_all_items():
    bus = MessageBus()
    broadcaster = WSBroadcaster(bus=bus)

    ws = FakeWebSocket()
    items = [
        {"hash": "AAA", "name": "Movie 1", "status": "pending"},
        {"hash": "BBB", "name": "Movie 2", "status": "classified"},
    ]
    await broadcaster.send_init(ws, items)

    assert len(ws.sent) == 1
    data = json.loads(ws.sent[0])
    assert data["type"] == "init"
    assert len(data["items"]) == 2


@pytest.mark.asyncio
async def test_handle_connection_replies_to_ping_message():
    bus = MessageBus()
    broadcaster = WSBroadcaster(bus=bus)
    ws = LifecycleWebSocket(['{"type": "ping"}'])

    await broadcaster.handle_connection(ws)

    assert ws.accepted is True
    assert broadcaster.active_count == 0
    assert [json.loads(message)["type"] for message in ws.sent] == [
        "init",
        "init_done",
        "pong",
    ]


@pytest.mark.asyncio
async def test_remove_disconnects_ws():
    bus = MessageBus()
    broadcaster = WSBroadcaster(bus=bus)

    ws = FakeWebSocket()
    broadcaster.add(ws)
    broadcaster.remove(ws)

    event = Event(EventType.CRAWL_DONE, {"total": 5})
    await bus.emit(event)

    assert len(ws.sent) == 0
    broadcaster.shutdown()


@pytest.mark.asyncio
async def test_handle_connection_preserves_outer_cancel_message_when_sender_active():
    bus = MessageBus()
    broadcaster = WSBroadcaster(bus=bus)
    entered_recv = asyncio.Event()

    class BlockingWebSocket(FakeWebSocket):
        def __init__(self):
            super().__init__()
            self.accepted = False

        async def accept(self):
            self.accepted = True

        async def close(self, code: int = 1000, reason: str = ""):
            self.closed = True

        async def receive_text(self) -> str:
            entered_recv.set()
            await asyncio.Future()
            return ""

    ws = BlockingWebSocket()
    task = asyncio.create_task(broadcaster.handle_connection(ws))
    await asyncio.wait_for(entered_recv.wait(), timeout=2.0)
    assert broadcaster.active_count == 1

    task.cancel("anyio-cancel-scope-token")
    with pytest.raises(asyncio.CancelledError) as exc_info:
        await task

    assert exc_info.value.args == ("anyio-cancel-scope-token",)
    assert broadcaster.active_count == 0
    broadcaster.shutdown()
