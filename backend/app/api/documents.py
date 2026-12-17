"""Document routes. Upload requires admin + workspace member; triggers background classification."""

import html as html_lib
import logging
import re
import unicodedata
import uuid
from pathlib import PurePosixPath
from urllib.parse import quote

logger = logging.getLogger(__name__)

import mammoth
import markdown as md_lib
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import Response
from markdownify import markdownify as html_to_md
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal, get_session
from app.core.deps import get_current_user
from app.models.auth import User
from app.models.document import Document
from app.schemas.document import (
    DocumentEditSave,
    DocumentHtmlResponse,
    DocumentListItem,
    DocumentMove,
    DocumentPublic,
    DocumentRename,
    DocumentUploadAccepted,
    ProcessingTaskPublic,
    ReprocessAccepted,
)
from app.services.case_service import export_case
from app.services.document_service import (
    create_reprocess_task,
    delete_document,
    get_uploader_emails,
    list_document_tasks,
    list_documents,
    list_trashed_documents,
    move_document,
    rename_document,
    replace_document_content,
    restore_document,
    upload_document,
)
from app.services.folder_service import get_folder_in_workspace
from app.services.settings_service import get_max_upload_mb
from app.services.usage_service import record_event
from app.services.workspace_service import get_ws_role, is_member
from app.storage.base import get_storage
from app.tasks.worker import enqueue_classification

router = APIRouter(tags=["documents"])


def sanitize_filename(name: str) -> str:
    """规范化文件名：NFC Unicode → 移除控制字符 → 空格/不可见字符→下划线 → 合并连续下划线 → 保留扩展名。"""
    name = unicodedata.normalize("NFC", name)
    # 移除控制字符（\x00-\x1f \x7f）
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    # 替换空格、制表符等空白字符为下划线
    name = re.sub(r"[ \t]+", "_", name)
    # 路径分隔符也替换（防路径注入）
    name = re.sub(r"[/\\]", "_", name)
    # 合并连续下划线
    name = re.sub(r"_+", "_", name)
    # 去掉首尾下划线
    name = name.strip("_")
    # 保底：空文件名则 untitled
    return name or "untitled"


async def _ensure_member(session: AsyncSession, ws_id: uuid.UUID, user: User) -> None:
    if not await is_member(session, workspace_id=ws_id, user_id=user.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "无权访问该空间")


async def _get_doc_for_member(
    session: AsyncSession, document_id: uuid.UUID, user: User
) -> Document:
    """取文档并校验当前用户是其所属空间成员；否则 404（不泄漏存在性）。"""
    doc = await session.get(Document, document_id)
    if doc is None or not await is_member(
        session, workspace_id=doc.workspace_id, user_id=user.id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文档不存在")
    return doc


async def _require_ws_write(
    session: AsyncSession, workspace_id: uuid.UUID, user: User
) -> None:
    """要求用户对该空间有写权限（全局 admin 或空间 owner/editor）；否则 403。"""
    role = await get_ws_role(session, workspace_id=workspace_id, user_id=user.id)
    if role not in ("owner", "editor"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "需要空间管理员或编辑权限")


@router.post(
    "/workspaces/{workspace_id}/documents",
    response_model=DocumentUploadAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload(
    workspace_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    folder_id: uuid.UUID | None = Form(default=None),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DocumentUploadAccepted:
    # 须为该空间 owner 或 editor（越权校验 SECURITY #4）
    await _require_ws_write(session, workspace_id, current_user)

    if folder_id is not None:
        folder = await get_folder_in_workspace(
            session, folder_id=folder_id, workspace_id=workspace_id
        )
        if folder is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "目录不存在")

    data = await file.read()
    _max_mb = await get_max_upload_mb(session)
    if len(data) > _max_mb * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            f"文件超过 {_max_mb} MB 限制")
    # 保留原始文件名（仅截取末段），规范化特殊字符，不添加路径前缀
    raw_name = PurePosixPath(file.filename or "untitled").name
    clean_name = sanitize_filename(raw_name)
    doc, task = await upload_document(
        session,
        workspace_id=workspace_id,
        filename=clean_name,
        mime_type=file.content_type or "application/octet-stream",
        data=data,
        uploaded_by=current_user.id,
        folder_id=folder_id,
    )
    # 触发后台归类 worker（进程内 asyncio，见 tasks/worker.py）
    enqueue_classification(task.id)

    async def _log_upload() -> None:
        async with SessionLocal() as s:
            await record_event(
                s,
                action="upload",
                user_id=current_user.id,
                workspace_id=workspace_id,
                meta={"filename": clean_name},
            )

    background_tasks.add_task(_log_upload)
    return DocumentUploadAccepted(id=doc.id, status=doc.status, task_id=task.id)


@router.get(
    "/workspaces/{workspace_id}/documents", response_model=list[DocumentListItem]
)
async def list_ws_documents(
    workspace_id: uuid.UUID,
    category: uuid.UUID | None = None,
    folder: uuid.UUID | None = None,
    tag: str | None = None,
    search: str | None = None,
    page: int = 1,
    size: int = 50,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[DocumentPublic]:
    await _ensure_member(session, workspace_id, current_user)
    # size 上限保护，避免一次拉取过多
    size = max(1, min(size, 500))
    docs = await list_documents(
        session,
        workspace_id=workspace_id,
        category_id=category,
        folder_id=folder,
        tag=tag,
        search=search,
        limit=size,
        offset=(max(page, 1) - 1) * size,
    )
    emails = await get_uploader_emails(
        session, {d.uploaded_by for d in docs if d.uploaded_by}
    )
    return [
        DocumentPublic.model_validate(d).model_copy(
            update={"uploaded_by_email": emails.get(d.uploaded_by)}
        )
        for d in docs
    ]


@router.get("/documents/{document_id}", response_model=DocumentPublic)
async def get_document_detail(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DocumentPublic:
    doc = await _get_doc_for_member(session, document_id, current_user)
    emails = await get_uploader_emails(
        session, {doc.uploaded_by} if doc.uploaded_by else set()
    )
    return DocumentPublic.model_validate(doc).model_copy(
        update={"uploaded_by_email": emails.get(doc.uploaded_by)}
    )


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_doc(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)
    await delete_document(session, doc=doc)


@router.get(
    "/workspaces/{workspace_id}/trash", response_model=list[DocumentPublic]
)
async def list_trash(
    workspace_id: uuid.UUID,
    page: int = 1,
    size: int = 50,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[DocumentPublic]:
    """列出回收站文档（需要空间写权限）。"""
    await _require_ws_write(session, workspace_id, current_user)
    docs = await list_trashed_documents(
        session,
        workspace_id=workspace_id,
        limit=size,
        offset=(max(page, 1) - 1) * size,
    )
    emails = await get_uploader_emails(
        session, {d.uploaded_by for d in docs if d.uploaded_by}
    )
    return [
        DocumentPublic.model_validate(d).model_copy(
            update={"uploaded_by_email": emails.get(d.uploaded_by)}
        )
        for d in docs
    ]


@router.post(
    "/documents/{document_id}/restore",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def restore_doc(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    """从回收站恢复文档（需要空间写权限）。"""
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)
    if doc.deleted_at is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文档不在回收站")
    await restore_document(session, doc=doc)


@router.patch("/documents/{document_id}/move", response_model=DocumentPublic)
async def move_doc(
    document_id: uuid.UUID,
    body: DocumentMove,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DocumentPublic:
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)
    # 目标目录须属于同一空间（None 表示移出目录）
    if body.folder_id is not None:
        folder = await get_folder_in_workspace(
            session, folder_id=body.folder_id, workspace_id=doc.workspace_id
        )
        if folder is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "目标目录不存在")
    doc = await move_document(session, doc=doc, folder_id=body.folder_id)
    return DocumentPublic.model_validate(doc)


@router.patch("/documents/{document_id}/rename", response_model=DocumentPublic)
async def rename_doc(
    document_id: uuid.UUID,
    body: DocumentRename,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DocumentPublic:
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)
    doc = await rename_document(session, doc=doc, title=body.title)
    return DocumentPublic.model_validate(doc)


@router.post(
    "/documents/{document_id}/replace",
    response_model=DocumentUploadAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def replace_doc(
    document_id: uuid.UUID,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DocumentUploadAccepted:
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)
    data = await file.read()
    raw_name = PurePosixPath(file.filename or doc.title).name
    clean_name = sanitize_filename(raw_name)
    task = await replace_document_content(
        session,
        doc=doc,
        filename=clean_name,
        mime_type=file.content_type or "application/octet-stream",
        data=data,
    )
    enqueue_classification(task.id)
    return DocumentUploadAccepted(id=doc.id, status="processing", task_id=task.id)


@router.get("/documents/{document_id}/download")
async def download_document(
    document_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Download original file. JWT + workspace-member check; forces attachment + nosniff."""
    doc = await _get_doc_for_member(session, document_id, current_user)
    data = await get_storage().read_bytes(doc.storage_key)

    # Only log on actual GET — FastAPI auto-generates HEAD from GET; recording on HEAD
    # would create a duplicate event whenever a browser or download manager probes first.
    if request.method == "GET":
        logger.info(
            "download doc_id=%s title=%r user=%s ws=%s",
            document_id, doc.title, current_user.id, doc.workspace_id,
        )

        async def _log_download() -> None:
            async with SessionLocal() as s:
                await record_event(
                    s,
                    action="download",
                    user_id=current_user.id,
                    workspace_id=doc.workspace_id,
                    meta={"document_id": str(document_id), "title": doc.title, "source": "web"},
                )

        background_tasks.add_task(_log_download)
    return Response(
        content=data,
        media_type=doc.mime_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(doc.title)}",
            "X-Content-Type-Options": "nosniff",
        },
    )


_PREVIEWABLE_INLINE = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    # text/html 和 image/svg+xml 可嵌入脚本，不允许 inline 渲染（改走 content_text 回退）
    "text/plain",
    "text/csv",
}


@router.get("/documents/{document_id}/preview")
async def preview_document(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """返回文件内容用于浏览器内联预览。PDF/图片直接 inline；其余回退到 content_text 纯文本。"""
    doc = await _get_doc_for_member(session, document_id, current_user)
    mime = doc.mime_type or "application/octet-stream"

    if mime in _PREVIEWABLE_INLINE:
        data = await get_storage().read_bytes(doc.storage_key)
        return Response(
            content=data,
            media_type=mime,
            headers={
                "Content-Disposition": f"inline; filename*=UTF-8''{quote(doc.title)}",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=300",
            },
        )

    # 非直接可预览类型：返回已提取的纯文本（归类阶段产出）
    text = doc.content_text or doc.summary or "（该文件类型暂不支持在线预览）"
    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(doc.title + '.txt')}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/documents/{document_id}/tasks", response_model=list[ProcessingTaskPublic])
async def list_tasks(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[ProcessingTaskPublic]:
    await _get_doc_for_member(session, document_id, current_user)
    tasks = await list_document_tasks(session, document_id=document_id)
    return [ProcessingTaskPublic.model_validate(t) for t in tasks]


@router.post(
    "/documents/{document_id}/reprocess",
    response_model=ReprocessAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def reprocess(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ReprocessAccepted:
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)
    task = await create_reprocess_task(session, document_id=document_id)
    enqueue_classification(task.id)
    return ReprocessAccepted(task_id=task.id, status="queued")


def _doc_edit_mode(doc: Document) -> str:
    """根据文件名后缀/MIME 返回 'docx'/'md'/'txt'，否则 raise 400。
    优先文件名后缀（md/txt 上传时 MIME 均为 text/plain，后缀更可靠）。
    """
    title_lower = (doc.title or "").lower()
    if title_lower.endswith(".md"):
        return "md"
    if title_lower.endswith(".txt"):
        return "txt"
    if "wordprocessingml" in (doc.mime_type or ""):
        return "docx"
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "该文件类型不支持在线编辑")


@router.get("/documents/{document_id}/html", response_model=DocumentHtmlResponse)
async def get_document_html(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DocumentHtmlResponse:
    """将文档转换为可编辑 HTML，供在线编辑器加载。支持 docx/md/txt，仅 owner/editor 可调用。"""
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)

    mode = _doc_edit_mode(doc)
    path = await get_storage().open_path(doc.storage_key)

    if mode == "docx":
        with path.open("rb") as f:
            result = mammoth.convert_to_html(f)
        html = result.value
        title = doc.title[:-5] if doc.title.lower().endswith(".docx") else doc.title
    elif mode == "md":
        text = path.read_text(encoding="utf-8", errors="replace")
        html = md_lib.markdown(text, extensions=["tables", "fenced_code"])
        title = doc.title[:-3]
    else:  # txt
        text = path.read_text(encoding="utf-8", errors="replace")
        html = "".join(
            f"<p>{html_lib.escape(line) if line.strip() else '&nbsp;'}</p>"
            for line in text.splitlines()
        )
        title = doc.title[:-4] if doc.title.lower().endswith(".txt") else doc.title

    return DocumentHtmlResponse(html=html, title=title)


@router.post(
    "/documents/{document_id}/edit-save",
    response_model=ReprocessAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def edit_save_document(
    document_id: uuid.UUID,
    body: DocumentEditSave,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ReprocessAccepted:
    """在线编辑保存：按原始格式回写（docx/md/txt），替换原文件并触发重新归类索引。"""
    doc = await _get_doc_for_member(session, document_id, current_user)
    await _require_ws_write(session, doc.workspace_id, current_user)

    mode = _doc_edit_mode(doc)

    if mode == "docx":
        data, mime_type, _ = export_case(
            title=body.title,
            fmt="docx",
            content_json=body.content_json,
            content_html=body.content_html,
        )
        clean_name = sanitize_filename(f"{body.title}.docx")
    elif mode == "md":
        md_text = html_to_md(body.content_html or "", heading_style="ATX")
        data = md_text.encode("utf-8")
        mime_type = "text/markdown"
        clean_name = sanitize_filename(f"{body.title}.md")
    else:  # txt
        from bs4 import BeautifulSoup  # noqa: PLC0415
        plain = BeautifulSoup(body.content_html or "", "html.parser").get_text("\n")
        data = plain.encode("utf-8")
        mime_type = "text/plain"
        clean_name = sanitize_filename(f"{body.title}.txt")

    task = await replace_document_content(
        session,
        doc=doc,
        filename=clean_name,
        mime_type=mime_type,
        data=data,
    )
    enqueue_classification(task.id)
    await record_event(
        session,
        action="doc_edit_save",
        user_id=current_user.id,
        workspace_id=doc.workspace_id,
        meta={"document_id": str(document_id), "title": body.title},
    )
    return ReprocessAccepted(task_id=task.id, status="queued")
