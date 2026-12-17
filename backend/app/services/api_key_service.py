"""API key service: generate, create, list, revoke, authenticate.

Security notes:
- Keys are formatted as "kba_<32 random URL-safe chars>" (36 chars total).
- Only SHA-256(key) is stored in the DB; plaintext is returned once at creation.
- key_prefix is the first 12 characters, used for display/identification only.
- authenticate_api_key uses hmac.compare_digest for timing-safe comparison.
- MCP download tokens follow the same hash-only storage pattern, 1h TTL.
"""

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.api_key import ApiKey, McpDownloadToken
from app.models.auth import User

_KEY_PREFIX = "kba_"
_DOWNLOAD_TOKEN_TTL_HOURS = 1


def _generate_raw_key() -> str:
    """Generate a full API key string (never stored in DB)."""
    return _KEY_PREFIX + secrets.token_urlsafe(32)


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


# ── API Key CRUD ─────────────────────────────────────────────────────────────


async def create_api_key(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    name: str,
    expires_at: datetime | None = None,
) -> tuple[ApiKey, str]:
    """Create and persist a new API key.  Returns (ApiKey ORM, full_key_plaintext).

    The caller must surface full_key to the user immediately — it cannot be recovered.
    """
    full_key = _generate_raw_key()
    key_hash = _hash_key(full_key)
    key_prefix = full_key[:12]

    api_key = ApiKey(
        user_id=user_id,
        name=name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        expires_at=expires_at,
    )
    session.add(api_key)
    await session.commit()
    await session.refresh(api_key)
    return api_key, full_key


async def list_api_keys(session: AsyncSession, *, user_id: uuid.UUID) -> list[ApiKey]:
    result = await session.execute(
        select(ApiKey)
        .where(ApiKey.user_id == user_id, ApiKey.is_active.is_(True))
        .order_by(ApiKey.created_at.desc())
    )
    return list(result.scalars().all())


async def revoke_api_key(
    session: AsyncSession, *, key_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """Hard-delete an API key.  Raises ValueError if not found or not owned by user."""
    api_key = await session.get(ApiKey, key_id)
    if api_key is None or api_key.user_id != user_id:
        raise ValueError("API key not found")
    await session.delete(api_key)
    await session.commit()


async def authenticate_api_key(session: AsyncSession, *, raw_key: str) -> User | None:
    """Return the User owning this API key, or None if invalid/expired/inactive.

    Uses hmac.compare_digest to avoid timing-side-channel on the hash lookup.
    """
    if not raw_key.startswith(_KEY_PREFIX):
        return None
    candidate_hash = _hash_key(raw_key)

    result = await session.execute(
        select(ApiKey).where(ApiKey.key_hash == candidate_hash)
    )
    api_key = result.scalar_one_or_none()
    if api_key is None:
        return None

    # Timing-safe comparison (hash is already deterministic, but be explicit)
    if not hmac.compare_digest(api_key.key_hash, candidate_hash):
        return None

    if not api_key.is_active:
        return None

    now = datetime.now(UTC)
    if api_key.expires_at is not None and api_key.expires_at < now:
        return None

    # Update last_used_at without blocking
    api_key.last_used_at = now
    await session.commit()

    user = await session.get(User, api_key.user_id)
    if user is None or not user.is_active:
        return None
    return user


# ── MCP Download Tokens ──────────────────────────────────────────────────────


async def create_download_token(
    session: AsyncSession, *, document_id: uuid.UUID, user_id: uuid.UUID | None = None
) -> str:
    """Issue a 1-hour signed download token.  Returns the plaintext token.

    user_id is stored so the download event can be attributed to the requesting user.
    """
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    expires_at = datetime.now(UTC) + timedelta(hours=_DOWNLOAD_TOKEN_TTL_HOURS)

    dl_token = McpDownloadToken(
        document_id=document_id,
        user_id=user_id,
        token_hash=token_hash,
        expires_at=expires_at,
    )
    session.add(dl_token)
    await session.commit()
    return raw_token


async def consume_download_token(
    session: AsyncSession, *, raw_token: str
) -> tuple[uuid.UUID, uuid.UUID | None] | None:
    """Validate token; returns (document_id, user_id) on success, None if invalid/expired.

    Deletes the token (single-use) on success.
    """
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    result = await session.execute(
        select(McpDownloadToken).where(McpDownloadToken.token_hash == token_hash)
    )
    dl_token = result.scalar_one_or_none()
    if dl_token is None:
        return None
    if dl_token.expires_at < datetime.now(UTC):
        return None

    document_id = dl_token.document_id
    user_id = dl_token.user_id
    await session.delete(dl_token)
    await session.commit()
    return document_id, user_id
