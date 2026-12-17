"""MCP API key authentication.

Accepts keys via:
  - x-api-key: kba_... header
  - Authorization: Bearer kba_... header

Returns the authenticated User or raises HTTP 401.
"""

from fastapi import HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.auth import User
from app.services.api_key_service import authenticate_api_key

_UNAUTHENTICATED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Missing or invalid API key. Provide a valid kba_... key via x-api-key or Authorization: Bearer.",
    headers={"WWW-Authenticate": "Bearer"},
)


def _extract_key(request: Request) -> str | None:
    """Extract raw API key from x-api-key header or Authorization: Bearer header."""
    key = request.headers.get("x-api-key")
    if key:
        return key
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


async def get_mcp_user(request: Request, session: AsyncSession) -> User:
    """Authenticate MCP request by API key; returns the User or raises 401."""
    raw_key = _extract_key(request)
    if not raw_key:
        raise _UNAUTHENTICATED
    user = await authenticate_api_key(session, raw_key=raw_key)
    if user is None:
        raise _UNAUTHENTICATED
    return user
