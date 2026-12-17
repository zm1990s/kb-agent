"""REST endpoints for API key management (CRUD).

All endpoints require a valid JWT session — these are for the web UI.
The keys themselves are used by MCP agents (not JWT).
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.deps import get_current_user
from app.models.auth import User
from app.schemas.api_key import ApiKeyCreate, ApiKeyCreated, ApiKeyPublic
from app.services.api_key_service import create_api_key, list_api_keys, revoke_api_key

router = APIRouter(prefix="/api-keys", tags=["api-keys"])


@router.get("", response_model=list[ApiKeyPublic])
async def list_keys(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[ApiKeyPublic]:
    keys = await list_api_keys(session, user_id=current_user.id)
    return [ApiKeyPublic.model_validate(k) for k in keys]


@router.post("", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED)
async def create_key(
    body: ApiKeyCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ApiKeyCreated:
    """Create an API key.  full_key is returned once — store it immediately."""
    api_key, full_key = await create_api_key(
        session,
        user_id=current_user.id,
        name=body.name,
        expires_at=body.expires_at,
    )
    return ApiKeyCreated(
        **ApiKeyPublic.model_validate(api_key).model_dump(),
        full_key=full_key,
    )


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_key(
    key_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    try:
        await revoke_api_key(session, key_id=key_id, user_id=current_user.id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")
