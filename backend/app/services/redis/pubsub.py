"""
Redis Pub/Sub primitives for real-time document change distribution.
"""
from app.services.redis.connection import get_redis


async def publish_update(edit_key: str, data: bytes) -> None:
    """Publish a CRDT update or awareness payload to the document's channel."""
    r = await get_redis()
    await r.publish(f"channel:{edit_key}", data)


async def subscribe_to_document(edit_key: str):
    """Subscribe to a document's update channel. Returns a pubsub object."""
    r = await get_redis()
    pubsub = r.pubsub()
    await pubsub.subscribe(f"channel:{edit_key}")
    return pubsub
