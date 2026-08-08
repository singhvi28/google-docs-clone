import ssl
from urllib.parse import urlparse, parse_qs

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

settings = get_settings()

# ── Normalise the DATABASE_URL scheme for asyncpg ──────────────────────
db_url = settings.DATABASE_URL
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+asyncpg://", 1)
elif db_url.startswith("postgresql://") and not db_url.startswith("postgresql+asyncpg://"):
    db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

# ── Detect whether we're targeting Neon (or any remote host w/ SSL) ────
_parsed = urlparse(db_url)
_qs = parse_qs(_parsed.query)
_needs_ssl = "sslmode" in _qs or ".neon.tech" in (_parsed.hostname or "")
_is_pooler = "-pooler" in (_parsed.hostname or "")

# Strip sslmode & channel_binding from the URL — asyncpg doesn't
# understand them as query-string params; we pass them via connect_args.
if _needs_ssl:
    _clean_params = {
        k: v for k, v in _qs.items()
        if k not in ("sslmode", "channel_binding")
    }
    from urllib.parse import urlencode
    _clean_query = urlencode(_clean_params, doseq=True)
    db_url = db_url.split("?")[0] + (f"?{_clean_query}" if _clean_query else "")

# asyncpg connect_args
_connect_args: dict = {}
if _needs_ssl:
    _ssl_ctx = ssl.create_default_context()
    _ssl_ctx.check_hostname = True
    _ssl_ctx.verify_mode = ssl.CERT_REQUIRED
    _connect_args["ssl"] = _ssl_ctx
if _is_pooler:
    # Neon's pooler (PgBouncer) doesn't support prepared statements
    _connect_args["statement_cache_size"] = 0
    _connect_args["prepared_statement_cache_size"] = 0

engine = create_async_engine(
    db_url,
    echo=False,
    # Neon already pools connections — keep the local pool small
    pool_size=5 if _is_pooler else 20,
    max_overflow=5 if _is_pooler else 10,
    pool_pre_ping=True,
    connect_args=_connect_args,
)

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy ORM models."""
    pass


async def get_db() -> AsyncSession:
    """Dependency that yields an async database session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
