"""
Test context/app_context.py — AppContext, QBitRuntime, get_context.
"""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from magnet_harvester.store import FakeStore
from magnet_harvester.bus import NullBus
from magnet_harvester.context.app_context import AppContext, CoreServices, get_context


def test_appcontext_exposes_one_semantic_container_shape():
    store = FakeStore()
    bus = NullBus()
    ctx = AppContext(
        core=CoreServices(
            store=store,
            bus=bus,
            pipeline=None,
            crawler=None,
            classifier=None,
            qbit=None,
        ),
    )
    assert ctx.core.store is store
    assert ctx.core.bus is bus
    assert not hasattr(ctx, "store")
    assert not hasattr(ctx, "bus")


def test_get_context_from_request():
    class FakeApp:
        def __init__(self):
            self.state = type("State", (), {"ctx": None})()

    class FakeRequest:
        def __init__(self):
            self.app = FakeApp()

    store = FakeStore()
    ctx = AppContext(
        core=CoreServices(
            store=store,
            bus=NullBus(),
            pipeline=None,
            crawler=None,
            classifier=None,
            qbit=None,
        ),
    )

    req = FakeRequest()
    req.app.state.ctx = ctx

    assert get_context(req) is ctx


if __name__ == "__main__":
    test_appcontext_exposes_one_semantic_container_shape()
    test_get_context_from_request()
    print("=== app_context tests passed! ===")
