"""
Standalone ASGI benchmark app comparing the legacy per-viewer SSE handler
(`/bench/baseline/{edit_key}`) against the multiplexed ViewerHub v2 handler
(`/bench/v2/{edit_key}`) on real Hypercorn (uvloop) + local Redis.
"""
import asyncio
import json
import statistics
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from app.config import get_settings
from app.services.redis import close_redis, subscribe_to_document
from app.services.viewer_hub import close_viewer_hub, viewer_hub

settings = get_settings()
_lag_samples_ms: list[float] = []
_lag_task: asyncio.Task | None = None


async def _loop_lag_probe() -> None:
    interval = 0.05
    loop = asyncio.get_running_loop()
    while True:
        t0 = loop.time()
        await asyncio.sleep(interval)
        lag_ms = max(0.0, (loop.time() - t0 - interval) * 1000.0)
        _lag_samples_ms.append(lag_ms)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _lag_task
    _lag_task = asyncio.create_task(_loop_lag_probe())
    try:
        yield
    finally:
        if _lag_task:
            _lag_task.cancel()
            try:
                await _lag_task
            except asyncio.CancelledError:
                pass
        await close_viewer_hub()
        await close_redis()


app = FastAPI(lifespan=lifespan)


@app.post("/bench/reset_lag")
async def reset_lag():
    _lag_samples_ms.clear()
    return {"ok": True}


@app.get("/bench/lag")
async def get_lag():
    if not _lag_samples_ms:
        return {"p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0, "n": 0}
    s = sorted(_lag_samples_ms)
    p50 = statistics.median(s)
    p95 = s[min(len(s) - 1, int(len(s) * 0.95))]
    return {
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "max_ms": round(s[-1], 2),
        "n": len(s),
    }


@app.get("/bench/baseline/{edit_key}")
async def bench_baseline_sse(edit_key: str, request: Request):
    """Legacy viewer.py behavior: 1 Redis Pub/Sub connection per viewer, unbatched."""

    async def event_generator():
        pubsub = None
        try:
            yield 'data: {"type":"heartbeat"}\n\n'
            pubsub = await subscribe_to_document(edit_key)
            async for message in pubsub.listen():
                if await request.is_disconnected():
                    break
                if message["type"] != "message":
                    continue
                raw = message["data"]
                text = raw.decode() if isinstance(raw, bytes) else raw
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if parsed.get("type") != "sync_update":
                    continue
                parsed.pop("_sid", None)
                yield f"data: {json.dumps(parsed)}\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            if pubsub is not None:
                try:
                    await pubsub.unsubscribe(f"channel:{edit_key}")
                    await pubsub.aclose()
                except Exception:
                    pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/bench/v2/{edit_key}")
async def bench_v2_sse(edit_key: str, request: Request):
    """Multiplexed ViewerHub v2 SSE with configured VIEWER_BATCH_INTERVAL_MS."""

    async def event_generator():
        last_seq = await viewer_hub.subscribe(edit_key)
        try:
            yield 'data: {"type":"heartbeat"}\n\n'
            keepalive_s = max(1, settings.VIEWER_KEEPALIVE_INTERVAL_SECONDS)
            while True:
                if await request.is_disconnected():
                    break
                frames, last_seq, should_close, wait_event = (
                    viewer_hub.poll_or_wait_event(edit_key, last_seq)
                )
                if should_close:
                    break
                for frame in frames:
                    yield frame
                if wait_event is not None:
                    try:
                        await asyncio.wait_for(wait_event.wait(), timeout=keepalive_s)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            await viewer_hub.unsubscribe(edit_key)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
