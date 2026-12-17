"""MCP Streamable HTTP server (protocol version 2025-03-26).

Implements the Model Context Protocol over HTTP using JSON-RPC 2.0.
Client agents connect to POST /mcp with their API key and exchange
JSON-RPC messages to discover and invoke tools.

Supported JSON-RPC methods:
  initialize              — handshake, returns server capabilities
  notifications/initialized — client ready acknowledgement (202, no body)
  tools/list              — enumerate available tools and their input schemas
  tools/call              — invoke a tool and return its result
  ping                    — keepalive (returns empty pong)

Agent connection guide (include in your agent's system prompt):
  You are connected to the KB-Agent knowledge base via MCP.
  Server: POST /mcp  |  Auth: x-api-key: <your-kba_... key>
  Protocol: MCP Streamable HTTP 2025-03-26 / JSON-RPC 2.0
  Workflow:
    1. initialize  →  confirm protocolVersion 2025-03-26
    2. tools/list  →  discover available tools
    3. tools/call list_workspaces       →  find workspace IDs
    4. tools/call list_documents        →  search / browse a workspace
    5. tools/call get_document_text     →  read full text of a document
    6. tools/call get_document_download_url → get 1h download link
  All document access is scoped to workspaces your API key owner belongs to.
"""

import json
import logging
import uuid
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal, get_session
from app.mcp.auth import get_mcp_user
from app.mcp.tools import TOOLS, _tool_error, call_tool
from app.models.auth import User
from app.services.api_key_service import consume_download_token
from app.services.settings_service import get_mcp_description, get_mcp_enabled, get_site_base_url
from app.services.usage_service import record_event
from app.storage.base import get_storage

logger = logging.getLogger(__name__)

_MCP_DISABLED = HTTPException(
    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    detail="MCP service is disabled. An administrator can enable it in Settings → MCP.",
)

router = APIRouter(tags=["mcp"])

_PROTOCOL_VERSION = "2025-03-26"
_SERVER_NAME = "kb-agent"
_SERVER_VERSION = "1.0.0"

# JSON-RPC error codes
_ERR_PARSE = -32700
_ERR_INVALID = -32600
_ERR_NOT_FOUND = -32601
_ERR_INVALID_PARAMS = -32602
_ERR_INTERNAL = -32603


# ── MCP Endpoint ─────────────────────────────────────────────────────────────


@router.post("/mcp")
async def mcp_endpoint(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Main MCP Streamable HTTP entry point.

    Handles single JSON-RPC messages.  Auth is via API key on every request.
    Requires MCP to be enabled by an administrator in Settings.
    """
    if not await get_mcp_enabled(session):
        raise _MCP_DISABLED

    # Parse body
    try:
        body = await request.json()
    except Exception:
        return _rpc_error(None, _ERR_PARSE, "Parse error: request body is not valid JSON")

    # Validate JSON-RPC envelope
    if not isinstance(body, dict):
        return _rpc_error(None, _ERR_INVALID, "Invalid Request: expected a JSON object")

    jsonrpc = body.get("jsonrpc")
    method: str = body.get("method", "")
    rpc_id = body.get("id")  # None for notifications

    if jsonrpc != "2.0":
        return _rpc_error(rpc_id, _ERR_INVALID, "Invalid Request: jsonrpc must be '2.0'")

    # Notifications (no id) — 202 Accepted, no body
    if rpc_id is None and method.startswith("notifications/"):
        return Response(status_code=status.HTTP_202_ACCEPTED)

    # Ping — no auth required
    if method == "ping":
        return _rpc_ok(rpc_id, {})

    # Authenticate — all non-notification methods require a valid API key
    try:
        user: User = await get_mcp_user(request, session)
    except HTTPException as exc:
        return _rpc_error(rpc_id, _ERR_INVALID, exc.detail, http_status=exc.status_code)

    # Dispatch
    params: dict = body.get("params") or {}

    if method == "initialize":
        description = await get_mcp_description(session)
        return _handle_initialize(rpc_id, params, description)

    if method == "tools/list":
        return _rpc_ok(rpc_id, {"tools": TOOLS})

    if method == "tools/call":
        return await _handle_tools_call(rpc_id, params, user, session, request)

    return _rpc_error(rpc_id, _ERR_NOT_FOUND, f"Method not found: {method}")


# ── Helpers ───────────────────────────────────────────────────────────────────


async def _resolve_base_url(request: Request, session) -> str:
    """Return the externally accessible base URL for constructing download links.

    Priority:
    1. SITE_BASE_URL admin setting (most reliable — set this in Settings → Security)
    2. X-Forwarded-Proto + X-Forwarded-Host headers injected by the reverse proxy
    3. Origin header sent by the MCP client
    4. request.base_url (last resort — may be an internal Docker address)

    The download path always goes through the Next.js proxy at /api/mcp/download/...,
    so we append /api to the site URL.
    """
    # 1. Admin-configured site URL (e.g. https://kb.example.com)
    site_url = await get_site_base_url(session)
    if site_url:
        return site_url.rstrip("/") + "/api"

    # 2. Standard reverse-proxy forwarded headers
    proto = request.headers.get("x-forwarded-proto", "")
    host = request.headers.get("x-forwarded-host", "") or request.headers.get("host", "")
    if proto and host:
        return f"{proto}://{host}/api"

    # 3. Origin header (MCP client usually sends this)
    origin = request.headers.get("origin", "")
    if origin:
        return origin.rstrip("/") + "/api"

    # 4. Fall back to request.base_url — will be internal in proxied deployments
    return str(request.base_url).rstrip("/")


# ── Method Handlers ───────────────────────────────────────────────────────────


def _handle_initialize(rpc_id: object, params: dict, description: str) -> Response:
    client_version = (params.get("protocolVersion") or "")
    result = {
        "protocolVersion": _PROTOCOL_VERSION,
        "capabilities": {
            "tools": {},
        },
        "serverInfo": {
            "name": _SERVER_NAME,
            "version": _SERVER_VERSION,
            "description": description,
        },
        "instructions": (
            f"{description}\n\n"
            "Available tools:\n"
            "  list_workspaces — list all accessible knowledge domains (workspaces)\n"
            "  list_documents(workspace_id, query?, limit?) — search or browse documents\n"
            "  get_document_text(document_id) — read the full extracted text of a document\n"
            "  get_document_download_url(document_id) — get a 1-hour signed download URL\n\n"
            "Recommended workflow: list_workspaces → list_documents → "
            "get_document_text (for analysis) or get_document_download_url (for the original file).\n\n"
            "IMPORTANT — download URL behaviour:\n"
            "  - Each URL returned by get_document_download_url is SINGLE-USE and expires in 1 hour.\n"
            "  - If a download fails (URL already used, expired, or unreachable), call "
            "get_document_download_url again with the same document_id to get a fresh URL.\n"
            "  - Never reuse a download URL across multiple steps or retry loops.\n\n"
            "All results are scoped to workspaces your API key owner has access to."
        ),
    }
    # Warn about version mismatch but don't reject (graceful degradation)
    if client_version and client_version != _PROTOCOL_VERSION:
        result["_warning"] = (
            f"Client requested protocol version {client_version!r}; "
            f"server supports {_PROTOCOL_VERSION!r}."
        )
    return _rpc_ok(rpc_id, result)


async def _handle_tools_call(
    rpc_id: object,
    params: dict,
    user: User,
    session: AsyncSession,
    request: Request,
) -> Response:
    tool_name: str = params.get("name", "")
    arguments: dict = params.get("arguments") or {}

    if not tool_name:
        return _rpc_error(rpc_id, _ERR_INVALID_PARAMS, "tools/call requires 'name'")

    base_url = await _resolve_base_url(request, session)

    try:
        result_data = await call_tool(tool_name, arguments, user, session, base_url)
    except KeyError:
        return _rpc_error(rpc_id, _ERR_NOT_FOUND, f"Tool not found: {tool_name}")
    except Exception as exc:  # noqa: BLE001
        return _rpc_ok(
            rpc_id,
            {
                "content": [{"type": "text", "text": f"Internal error: {exc}"}],
                "isError": True,
            },
        )

    is_error = result_data.pop("_error", False)
    if is_error:
        return _rpc_ok(
            rpc_id,
            {
                "content": [{"type": "text", "text": result_data.get("message", "Unknown error")}],
                "isError": True,
            },
        )

    return _rpc_ok(
        rpc_id,
        {
            "content": [{"type": "text", "text": json.dumps(result_data, ensure_ascii=False, default=str)}],
            "isError": False,
        },
    )


# ── Download Token Endpoint ───────────────────────────────────────────────────


@router.get("/mcp/download/{token}")
async def mcp_download(
    token: str,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Serve a document file via a single-use, time-limited download token.

    Respects the MCP enabled toggle — tokens issued before MCP was disabled
    stop working immediately.
    No authentication header required; the token itself is the credential.
    Tokens are issued by get_document_download_url and expire in 1 hour.
    """
    if not await get_mcp_enabled(session):
        raise _MCP_DISABLED

    result = await consume_download_token(session, raw_token=token)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Download token is invalid or has expired.",
        )
    document_id, token_user_id = result

    from app.models.document import Document

    doc = await session.get(Document, document_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    logger.info(
        "mcp_download doc_id=%s title=%r user=%s ws=%s",
        doc.id, doc.title, token_user_id, doc.workspace_id,
    )

    async def _log_mcp_download() -> None:
        async with SessionLocal() as s:
            await record_event(
                s,
                action="download",
                user_id=token_user_id,
                workspace_id=doc.workspace_id,
                meta={"document_id": str(doc.id), "title": doc.title, "source": "mcp"},
            )

    background_tasks.add_task(_log_mcp_download)

    data = await get_storage().read_bytes(doc.storage_key)
    return Response(
        content=data,
        media_type=doc.mime_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(doc.title)}",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ── JSON-RPC Helpers ──────────────────────────────────────────────────────────


def _rpc_ok(rpc_id: object, result: object) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": result})


def _rpc_error(
    rpc_id: object,
    code: int,
    message: str,
    *,
    http_status: int = 200,
) -> JSONResponse:
    # JSON-RPC errors use 200 by default; some clients expect non-2xx only for transport errors
    return JSONResponse(
        {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}},
        status_code=http_status,
    )
