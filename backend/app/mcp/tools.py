"""MCP tool implementations for KB-Agent.

Each tool enforces workspace membership before returning any data.
No data crosses workspace boundaries.
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.auth import User
from app.models.document import Category, Document
from app.services.api_key_service import create_download_token
from app.services.workspace_service import is_member, list_my_workspaces

# ── Tool Schemas (JSON Schema for MCP tools/list) ────────────────────────────

TOOLS: list[dict] = [
    {
        "name": "list_workspaces",
        "description": (
            "List all KB-Agent workspaces accessible to your API key. "
            "Each workspace is a knowledge domain. Use the returned workspace IDs "
            "with list_documents to browse the knowledge base."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "list_documents",
        "description": (
            "List documents in a workspace, optionally filtered by keyword. "
            "Returns each document's ID, title, brief summary, full summary, tags, "
            "category, MIME type and creation date. Use get_document_text to read "
            "the full extracted text, or get_document_download_url to get the original file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {
                    "type": "string",
                    "description": "UUID of the workspace (from list_workspaces).",
                },
                "query": {
                    "type": "string",
                    "description": "Optional keyword filter applied to title, brief and tags.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum results to return (1–100, default 20).",
                    "default": 20,
                },
            },
            "required": ["workspace_id"],
        },
    },
    {
        "name": "get_document_text",
        "description": (
            "Return the full extracted plain-text content of a document. "
            "This is the text extracted from the original file (PDF, Word, Excel, etc.) "
            "and is what the AI uses to answer questions about the document. "
            "Only available for documents with status 'ready'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "document_id": {
                    "type": "string",
                    "description": "UUID of the document (from list_documents).",
                },
            },
            "required": ["document_id"],
        },
    },
    {
        "name": "get_document_download_url",
        "description": (
            "Get a temporary download URL for the original document file (PDF, Word, image, etc.). "
            "The URL requires no authentication headers and expires in 1 hour. "
            "IMPORTANT: each URL is single-use — it becomes invalid after one successful download "
            "or after 1 hour. If you need to download the same file again, or if the previous "
            "URL returned an error, call this tool again to get a fresh URL."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "document_id": {
                    "type": "string",
                    "description": "UUID of the document (from list_documents).",
                },
            },
            "required": ["document_id"],
        },
    },
]


# ── Tool Implementations ─────────────────────────────────────────────────────


async def tool_list_workspaces(
    _arguments: dict, user: User, session: AsyncSession, base_url: str
) -> dict[str, Any]:
    workspaces = await list_my_workspaces(session, user=user)
    items = [{"id": str(ws.id), "name": ws.name} for ws, _role in workspaces]
    return {
        "workspaces": items,
        "count": len(items),
    }


async def tool_list_documents(
    arguments: dict, user: User, session: AsyncSession, base_url: str
) -> dict[str, Any]:
    workspace_id_str = arguments.get("workspace_id", "")
    try:
        workspace_id = uuid.UUID(workspace_id_str)
    except (ValueError, AttributeError):
        return _tool_error("Invalid workspace_id: must be a UUID string.")

    if not await is_member(session, workspace_id=workspace_id, user_id=user.id):
        return _tool_error("Access denied: you are not a member of this workspace.")

    query_filter = str(arguments.get("query", "") or "").strip()
    try:
        limit = max(1, min(100, int(arguments.get("limit", 20))))
    except (TypeError, ValueError):
        limit = 20

    stmt = (
        select(Document, Category.name.label("category_name"))
        .outerjoin(Category, Category.id == Document.category_id)
        .where(
            Document.workspace_id == workspace_id,
            Document.deleted_at.is_(None),
            Document.status == "ready",
        )
        .order_by(Document.created_at.desc())
        .limit(limit)
    )
    if query_filter:
        like = f"%{query_filter}%"
        from sqlalchemy import or_
        stmt = stmt.where(
            or_(
                Document.title.ilike(like),
                Document.brief.ilike(like),
                Document.summary.ilike(like),
            )
        )

    result = await session.execute(stmt)
    rows = result.all()

    docs = []
    for doc, category_name in rows:
        docs.append({
            "id": str(doc.id),
            "title": doc.title,
            "brief": doc.brief,
            "summary": doc.summary,
            "tags": doc.tags or [],
            "category": category_name,
            "mime_type": doc.mime_type,
            "created_at": doc.created_at.isoformat(),
        })

    return {"documents": docs, "count": len(docs)}


async def tool_get_document_text(
    arguments: dict, user: User, session: AsyncSession, base_url: str
) -> dict[str, Any]:
    doc_id_str = arguments.get("document_id", "")
    try:
        document_id = uuid.UUID(doc_id_str)
    except (ValueError, AttributeError):
        return _tool_error("Invalid document_id: must be a UUID string.")

    doc = await session.get(Document, document_id)
    if doc is None or doc.deleted_at is not None:
        return _tool_error("Document not found.")

    if not await is_member(session, workspace_id=doc.workspace_id, user_id=user.id):
        return _tool_error("Access denied: you are not a member of this document's workspace.")

    if doc.status != "ready":
        return _tool_error(f"Document is not ready yet (status: {doc.status}).")

    return {
        "id": str(doc.id),
        "title": doc.title,
        "content_text": doc.content_text or "",
    }


async def tool_get_document_download_url(
    arguments: dict, user: User, session: AsyncSession, base_url: str
) -> dict[str, Any]:
    doc_id_str = arguments.get("document_id", "")
    try:
        document_id = uuid.UUID(doc_id_str)
    except (ValueError, AttributeError):
        return _tool_error("Invalid document_id: must be a UUID string.")

    doc = await session.get(Document, document_id)
    if doc is None or doc.deleted_at is not None:
        return _tool_error("Document not found.")

    if not await is_member(session, workspace_id=doc.workspace_id, user_id=user.id):
        return _tool_error("Access denied: you are not a member of this document's workspace.")

    raw_token = await create_download_token(session, document_id=document_id, user_id=user.id)
    download_url = f"{base_url}/mcp/download/{raw_token}"

    return {
        "id": str(doc.id),
        "title": doc.title,
        "mime_type": doc.mime_type,
        "download_url": download_url,
        "expires_in_seconds": 3600,
        "note": (
            "Single-use URL — expires in 1 hour or on first successful download, whichever comes first. "
            "No authentication header required. "
            "If the download fails or you need the file again, call get_document_download_url again "
            "with the same document_id to get a fresh URL."
        ),
    }


# ── Dispatch ─────────────────────────────────────────────────────────────────

_TOOL_HANDLERS = {
    "list_workspaces": tool_list_workspaces,
    "list_documents": tool_list_documents,
    "get_document_text": tool_get_document_text,
    "get_document_download_url": tool_get_document_download_url,
}


async def call_tool(
    name: str,
    arguments: dict,
    user: User,
    session: AsyncSession,
    base_url: str,
) -> dict[str, Any]:
    """Dispatch a tools/call request to the appropriate handler.

    Returns a dict suitable for embedding as the tool result content.
    Raises KeyError if the tool name is unknown.
    """
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        raise KeyError(f"Unknown tool: {name}")
    return await handler(arguments, user, session, base_url)


def _tool_error(message: str) -> dict[str, Any]:
    """Return an error result that will be surfaced with isError=True."""
    return {"_error": True, "message": message}
