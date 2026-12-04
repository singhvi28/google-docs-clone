"""
Redis service sub-package grouping connection, CRDT, session, dirty, pubsub, and approval modules.
"""
from app.services.redis.connection import (
    DIRTY_SET_KEY,
    ACTIVE_DOCS_KEY,
    _updates_key,
    _sessions_key,
    _session_ttl_key,
    _checkpoint_lock_key,
    _decode_member,
    get_redis,
    close_redis,
    _redis_pool,
)
from app.services.redis.dirty import (
    mark_document_dirty,
    clear_document_dirty,
    get_dirty_documents,
)
from app.services.redis.crdt import (
    append_crdt_update,
    get_crdt_updates,
    clear_crdt_updates,
    merge_crdt_updates,
    get_merged_crdt_state,
    maybe_checkpoint_crdt_log,
    seed_crdt_state_if_empty,
    cache_crdt_state,
    get_cached_crdt_state,
    delete_crdt_state,
)
from app.services.redis.sessions import (
    get_active_editor_count,
    register_editor_session,
    heartbeat_editor_session,
    unregister_editor_session,
    sweep_stale_editor_sessions,
    increment_editor_count,
    decrement_editor_count,
)
from app.services.redis.pubsub import (
    publish_update,
    subscribe_to_document,
)
from app.services.redis.approval import (
    add_pending_editor,
    remove_pending_editor,
    get_pending_editors,
)

__all__ = [
    # Connection & keys
    "DIRTY_SET_KEY",
    "ACTIVE_DOCS_KEY",
    "_updates_key",
    "_sessions_key",
    "_session_ttl_key",
    "_checkpoint_lock_key",
    "_decode_member",
    "get_redis",
    "close_redis",
    "_redis_pool",
    # Dirty documents
    "mark_document_dirty",
    "clear_document_dirty",
    "get_dirty_documents",
    # CRDT
    "append_crdt_update",
    "get_crdt_updates",
    "clear_crdt_updates",
    "merge_crdt_updates",
    "get_merged_crdt_state",
    "maybe_checkpoint_crdt_log",
    "seed_crdt_state_if_empty",
    "cache_crdt_state",
    "get_cached_crdt_state",
    "delete_crdt_state",
    # Sessions
    "get_active_editor_count",
    "register_editor_session",
    "heartbeat_editor_session",
    "unregister_editor_session",
    "sweep_stale_editor_sessions",
    "increment_editor_count",
    "decrement_editor_count",
    # Pub/Sub
    "publish_update",
    "subscribe_to_document",
    # Approval
    "add_pending_editor",
    "remove_pending_editor",
    "get_pending_editors",
]
