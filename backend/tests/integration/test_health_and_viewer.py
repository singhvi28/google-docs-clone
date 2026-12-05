import asyncio
import base64
import json

import pytest

from app.routes import viewer
from app.services import viewer_hub as vh_mod


class FakeRequest:
    def __init__(self, disconnect_after=1):
        self.calls = 0
        self.disconnect_after = disconnect_after

    async def is_disconnected(self):
        self.calls += 1
        return self.calls > self.disconnect_after


class FakeSharedPubSub:
    def __init__(self, initial_messages=None):
        self._queue: asyncio.Queue[dict | None] = asyncio.Queue()
        for msg in initial_messages or []:
            self._queue.put_nowait(msg)
        self.subscribed = set()
        self.closed = False

    async def subscribe(self, *channels):
        for ch in channels:
            self.subscribed.add(ch)

    async def unsubscribe(self, *channels):
        for ch in channels:
            self.subscribed.discard(ch)

    async def listen(self):
        while not self.closed:
            msg = await self._queue.get()
            if msg is None:
                break
            yield msg

    async def aclose(self):
        self.closed = True
        await self._queue.put(None)


class FakeRedis:
    def __init__(self, pubsub):
        self._pubsub = pubsub

    def pubsub(self):
        return self._pubsub


@pytest.mark.asyncio
async def test_health_check(client):
    response = await client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "healthy",
        "service": "collaborative-editor",
    }


@pytest.mark.asyncio
async def test_viewer_sse_returns_404_stream_for_unknown_view_key(
    session_factory, monkeypatch
):
    monkeypatch.setattr(viewer, "async_session_factory", session_factory)

    response = await viewer.viewer_sse("missing", FakeRequest())

    assert response.status_code == 404
    assert response.media_type == "text/event-stream"


@pytest.mark.asyncio
async def test_viewer_sse_streams_initial_merged_state(
    session_factory, make_user, make_document, monkeypatch
):
    creator = await make_user(email="viewer-owner@example.com")
    await make_document(
        creator=creator,
        edit_key="edit-viewer",
        view_key="view-viewer",
    )
    fake_ps = FakeSharedPubSub()
    monkeypatch.setattr(viewer, "async_session_factory", session_factory)
    monkeypatch.setattr(
        viewer, "get_merged_crdt_state", lambda edit_key: _async_return(b"state")
    )
    monkeypatch.setattr(
        vh_mod, "get_redis", lambda: _async_return(FakeRedis(fake_ps))
    )

    try:
        response = await viewer.viewer_sse("view-viewer", FakeRequest())
        chunk = await anext(response.body_iterator)

        assert response.status_code == 200
        assert chunk == (
            f'data: {{"type":"state","data":"{base64.b64encode(b"state").decode()}"}}\n\n'
        )
    finally:
        await vh_mod.reset_viewer_hub_for_tests()


@pytest.mark.asyncio
async def test_viewer_sse_streams_batched_sync_updates_from_hub(
    session_factory, make_user, make_document, monkeypatch
):
    creator = await make_user(email="viewer-live@example.com")
    await make_document(
        creator=creator,
        edit_key="edit-viewer-live",
        view_key="view-viewer-live",
    )
    monkeypatch.setattr(viewer, "async_session_factory", session_factory)
    monkeypatch.setattr(
        viewer, "get_merged_crdt_state", lambda edit_key: _async_return(None)
    )
    monkeypatch.setattr(vh_mod.settings, "VIEWER_BATCH_INTERVAL_MS", 20)

    live_msg_1 = json.dumps({
        "type": "sync_update",
        "data": "ZGVsdGE=",
        "_sid": "editor-1",
    }).encode()
    live_msg_2 = json.dumps({
        "type": "sync_update",
        "data": "ZGVsdGEy",
        "_sid": "editor-2",
    }).encode()
    fake_ps = FakeSharedPubSub([
        {"type": "subscribe", "channel": b"channel:edit-viewer-live", "data": b"ok"},
        {
            "type": "message",
            "channel": b"channel:edit-viewer-live",
            "data": json.dumps({"type": "awareness", "data": "x"}).encode(),
        },
        {"type": "message", "channel": b"channel:edit-viewer-live", "data": live_msg_1},
        {"type": "message", "channel": b"channel:edit-viewer-live", "data": live_msg_2},
    ])
    monkeypatch.setattr(
        vh_mod, "get_redis", lambda: _async_return(FakeRedis(fake_ps))
    )

    try:
        response = await viewer.viewer_sse(
            "view-viewer-live", FakeRequest(disconnect_after=10)
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
            if len(chunks) >= 2:
                break

        assert chunks[0] == 'data: {"type":"heartbeat"}\n\n'
        payload = json.loads(chunks[1][len("data: "):])
        assert payload == {
            "type": "sync_batch",
            "updates": ["ZGVsdGE=", "ZGVsdGEy"],
        }
        assert "_sid" not in chunks[1]
    finally:
        await vh_mod.reset_viewer_hub_for_tests()


@pytest.mark.asyncio
async def test_viewer_sse_emits_keepalive_when_idle(
    session_factory, make_user, make_document, monkeypatch
):
    creator = await make_user(email="viewer-idle@example.com")
    await make_document(
        creator=creator,
        edit_key="edit-viewer-idle",
        view_key="view-viewer-idle",
    )
    fake_ps = FakeSharedPubSub()
    monkeypatch.setattr(viewer, "async_session_factory", session_factory)
    monkeypatch.setattr(
        viewer, "get_merged_crdt_state", lambda edit_key: _async_return(None)
    )
    monkeypatch.setattr(
        vh_mod, "get_redis", lambda: _async_return(FakeRedis(fake_ps))
    )
    monkeypatch.setattr(viewer.settings, "VIEWER_KEEPALIVE_INTERVAL_SECONDS", 1)

    try:
        response = await viewer.viewer_sse(
            "view-viewer-idle", FakeRequest(disconnect_after=5)
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
            if len(chunks) >= 2:
                break

        assert chunks[0] == 'data: {"type":"heartbeat"}\n\n'
        assert chunks[1] == ": keepalive\n\n"
    finally:
        await vh_mod.reset_viewer_hub_for_tests()


@pytest.mark.asyncio
async def test_viewer_sse_streams_persisted_state_when_log_is_empty(
    session_factory, make_user, make_document, monkeypatch
):
    seeded = {}
    creator = await make_user(email="viewer-fallback-owner@example.com")
    document = await make_document(
        creator=creator,
        edit_key="edit-viewer-fallback",
        view_key="view-viewer-fallback",
    )
    document.crdt_state = b"persisted-state"

    async def fake_seed(edit_key, state):
        seeded[edit_key] = state

    fake_ps = FakeSharedPubSub()
    monkeypatch.setattr(viewer, "async_session_factory", session_factory)
    monkeypatch.setattr(
        viewer, "get_merged_crdt_state", lambda edit_key: _async_return(None)
    )
    monkeypatch.setattr(viewer, "seed_crdt_state_if_empty", fake_seed)
    monkeypatch.setattr(
        vh_mod, "get_redis", lambda: _async_return(FakeRedis(fake_ps))
    )

    try:
        response = await viewer.viewer_sse("view-viewer-fallback", FakeRequest())
        chunk = await anext(response.body_iterator)

        assert response.status_code == 200
        assert chunk == (
            f'data: {{"type":"state","data":"{base64.b64encode(b"persisted-state").decode()}"}}\n\n'
        )
        assert seeded == {"edit-viewer-fallback": b"persisted-state"}
    finally:
        await vh_mod.reset_viewer_hub_for_tests()


async def _async_return(value):
    return value
