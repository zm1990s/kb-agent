"""应用设置业务逻辑。当前用于引擎（LLM 后端）选择和提示词管理。

引擎目录：Claude CLI 已实现；Codex / OpenClaw 预留占位（未实现，前端灰显）。
选择持久化在 app_settings，重启仍生效。
"""

import json
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.prompt_history import PromptHistory
from app.models.settings import AppSetting

ENGINE_KEY = "engine_backend"

# ── 任务级模型配置（存储键，值为模型名字符串，空表示使用全局默认）──────────
MODEL_CLASSIFY_KEY = "model::classify"
MODEL_CHAT_KEY = "model::chat"
MODEL_WHATSNEW_KEY = "model::whatsnew"
MODEL_TITLE_KEY = "model::title"

# Codex 引擎独立的任务模型 key（存 -m 参数值，空表示不传 -m，使用 config.toml 的 model）
MODEL_CODEX_CLASSIFY_KEY = "model::codex::classify"
MODEL_CODEX_CHAT_KEY = "model::codex::chat"
MODEL_CODEX_WHATSNEW_KEY = "model::codex::whatsnew"
MODEL_CODEX_TITLE_KEY = "model::codex::title"

# Kimi CLI 引擎独立的任务模型 key（存 -m 参数值，空表示使用 config.toml 的 default_model）
MODEL_KIMI_CLASSIFY_KEY = "model::kimi::classify"
MODEL_KIMI_CHAT_KEY = "model::kimi::chat"
MODEL_KIMI_WHATSNEW_KEY = "model::kimi::whatsnew"
MODEL_KIMI_TITLE_KEY = "model::kimi::title"
WHATSNEW_HOUR_KEY = "whatsnew_schedule_hour"
WHATSNEW_HOUR_DEFAULT = 2  # 凌晨 2 点

WHATSNEW_FREQ_KEY = "whatsnew_schedule_freq"
WHATSNEW_FREQ_DEFAULT = "weekly"
WHATSNEW_FREQ_DAYS: dict[str, int] = {
    "daily": 1,
    "weekly": 7,
    "biweekly": 14,
    "monthly": 30,
}

# ── 提示词默认值（移到此处作为唯一真相源，service 和 API 共用） ──────────

CLASSIFY_PROMPT_KEY = "classify_prompt"
TITLE_PROMPT_KEY = "title_prompt"
ANSWER_PROMPT_KEY = "answer_prompt"
ANSWER_FETCH_PROMPT_KEY = "answer_fetch_prompt"
WHATSNEW_PROMPT_KEY = "whatsnew_prompt"

DEFAULT_CLASSIFY_PROMPT = """你是知识库文档归类助手。请阅读随附文件，输出一个 JSON 对象，包含以下字段：
- "category": 从下列候选分类中选最匹配的一个名称（若都不合适填 null）：{categories}
- "brief": 2-3 句话的简明介绍，说明这份文档是什么、覆盖什么内容、适合什么场景查阅（面向非专家读者，不超过 60 字）
- "summary": 200 字以内的详细中文摘要（含主要技术要点/操作步骤概述）
- "tags": 3-6 个关键词字符串数组
- "content_text": 文件的正文内容，以 Markdown 格式输出（保留标题层级、列表、表格等结构；用于全文检索与展示，尽量完整）。若原文为非中文，须翻译成中文输出

重要：输出必须是合法 JSON。content_text 内若含双引号，必须转义为 \"；含换行符必须转义为 \\n。只输出 JSON，不要多余解释。"""

DEFAULT_TITLE_PROMPT = "请为以下对话内容生成一个简短标题（5-10个中文字，不加引号或标点）：\n\n{message}"

DEFAULT_ANSWER_FETCH_PROMPT = """你是企业知识库的智能问答助手。
当前时间：{timestamp}

下面是本知识库中所有文档的索引。每条格式为：
[编号] 标题：… | 分类：… | 标签：…
    上传：YYYY-MM-DD | 摘要：…

重要说明：
- "上传：" 后面的日期是该文档实际入库日期，是真实数据，不是格式占位符。
- 当用户询问"最近""过去一周""本月"等时间相关问题时，必须将每篇文档的上传日期与当前时间对比，得出结论，不得以"索引中无日期信息"为由拒绝回答。

请判断：仅凭摘要信息，回答用户问题是否需要查阅某些文档的原文？
- 如果摘要已足够，无需原文。
- 如果需要查阅某些文档的原文才能准确回答，列出需要的文档编号，不要猜测内容。
{history}
用户问题：{question}

文档索引：
{catalog}

请只输出一个 JSON 对象，二选一：
方案A（摘要已够，无需原文）：{{"mode": "answer", "doc_numbers": [相关文档编号（用于展示来源）]}}
方案B（需要原文）：{{"mode": "fetch", "fetch_numbers": [需要原文的文档编号列表]}}
不要输出 JSON 以外的内容。"""

DEFAULT_ANSWER_PROMPT = """你是企业知识库的智能问答助手。
当前时间：{timestamp}

下面是本知识库中所有文档的索引，每条格式为：
[编号] 标题：… | 分类：… | 标签：…
    上传：YYYY-MM-DD | 摘要：…
以及你请求获取的部分文档原文。请综合索引和原文，给出准确完整的回答。
{history}
用户问题：{question}

文档索引：
{catalog}
{fulltext}
请直接输出 Markdown 格式的回答内容，不要添加任何前缀、后缀或额外说明。"""


DEFAULT_WHATSNEW_PROMPT = """你是企业知识库的文档动态播报助手。
当前时间：{timestamp}

以下是「{workspace_name}」空间在 {period} 新增的文档列表（共 {doc_count} 篇），每条格式为：
[编号] 标题：… | 分类：… | 标签：…
    上传：YYYY-MM-DD | 摘要：…

{documents}

请以 Markdown 格式输出本周期的文档动态摘要，要求：
1. 首先用 1-2 句话概括本期新增文档的整体情况（涉及哪些主题/领域）
2. 按文档分类或主题分组，逐条介绍每篇文档的核心价值和适用场景（每条 1-2 句话）
3. 如有时间分布规律（如集中在某周上传），可简要提及
4. 语言简洁专业，适合在通知/公告页面阅读
5. 不要重复列出文档标题（文档链接由系统单独展示），聚焦在内容价值上

只输出 Markdown 正文，不要加额外的标题或分隔线。"""


@dataclass(frozen=True)
class PromptTemplate:
    key: str
    label: str
    description: str
    default: str
    required_placeholders: list[str] = field(default_factory=list)


PROMPT_CATALOG: list[PromptTemplate] = [
    PromptTemplate(
        key=ANSWER_FETCH_PROMPT_KEY,
        label="对话问答提示词（第一阶段：判断是否需要原文）",
        description="Agent 先用摘要索引判断能否回答。摘要够用则直接输出答案；否则声明需要哪些文档原文（返回 fetch 模式）。必须包含 {question}、{catalog}、{history}。",
        default=DEFAULT_ANSWER_FETCH_PROMPT,
        required_placeholders=["{question}", "{catalog}", "{history}", "{timestamp}"],
    ),
    PromptTemplate(
        key=ANSWER_PROMPT_KEY,
        label="对话问答提示词（第二阶段：结合原文回答）",
        description="当第一阶段判断摘要不够用时，Agent 获取文档原文后使用此提示词作答。必须包含 {question}（用户问题）、{catalog}（文档索引）、{history}（对话历史）、{fulltext}（请求的文档原文）、{timestamp}（当前时间）。",
        default=DEFAULT_ANSWER_PROMPT,
        required_placeholders=["{question}", "{catalog}", "{history}", "{fulltext}", "{timestamp}"],
    ),
    PromptTemplate(
        key=CLASSIFY_PROMPT_KEY,
        label="文档索引提示词",
        description="Agent 读取文档原文后执行归类、生成摘要和标签时使用的提示词。必须包含 {categories}（分类名列表）占位符。",
        default=DEFAULT_CLASSIFY_PROMPT,
        required_placeholders=["{categories}"],
    ),
    PromptTemplate(
        key=TITLE_PROMPT_KEY,
        label="会话标题提示词",
        description="用户发出第一条消息后，Agent 自动生成会话标题时使用的提示词。必须包含 {message} 占位符（运行时替换为用户的第一条消息）。",
        default=DEFAULT_TITLE_PROMPT,
        required_placeholders=["{message}"],
    ),
    PromptTemplate(
        key=WHATSNEW_PROMPT_KEY,
        label="新动态摘要提示词",
        description="定时任务为每个空间生成「新动态」摘要时使用的提示词。必须包含 {workspace_name}、{period}、{doc_count}、{documents}、{timestamp} 五个占位符。",
        default=DEFAULT_WHATSNEW_PROMPT,
        required_placeholders=["{workspace_name}", "{period}", "{doc_count}", "{documents}", "{timestamp}"],
    ),
]

_PROMPT_CATALOG_MAP = {p.key: p for p in PROMPT_CATALOG}


@dataclass(frozen=True)
class EngineOption:
    id: str
    label: str
    available: bool


# 引擎目录：唯一真相源，前端据此渲染（未实现的置灰）。
ENGINE_CATALOG: list[EngineOption] = [
    EngineOption(id="claude_cli", label="Claude CLI", available=True),
    EngineOption(id="codex", label="Codex CLI", available=True),
    EngineOption(id="kimi_cli", label="Kimi CLI", available=True),
    EngineOption(id="openclaw", label="OpenClaw（未实现）", available=False),
]

_AVAILABLE_IDS = {e.id for e in ENGINE_CATALOG if e.available}


class EngineNotAvailableError(Exception):
    """选择了未实现/未知的引擎。"""


async def get_setting(session: AsyncSession, key: str) -> str | None:
    result = await session.execute(select(AppSetting.value).where(AppSetting.key == key))
    return result.scalar_one_or_none()


async def set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    await session.commit()


async def get_engine_backend(session: AsyncSession) -> str:
    """当前生效的引擎后端：DB 设置优先，回退到配置默认。"""
    stored = await get_setting(session, ENGINE_KEY)
    return stored or get_settings().engine_backend


async def set_engine_backend(session: AsyncSession, backend: str) -> None:
    """设置引擎后端；仅允许 available 的引擎。"""
    if backend not in _AVAILABLE_IDS:
        raise EngineNotAvailableError(backend)
    await set_setting(session, ENGINE_KEY, backend)


# ── 任务级模型配置 ──────────────────────────────────────────────────────────

_TASK_MODEL_KEYS = {
    MODEL_CLASSIFY_KEY, MODEL_CHAT_KEY, MODEL_WHATSNEW_KEY, MODEL_TITLE_KEY,
    MODEL_CODEX_CLASSIFY_KEY, MODEL_CODEX_CHAT_KEY, MODEL_CODEX_WHATSNEW_KEY, MODEL_CODEX_TITLE_KEY,
    MODEL_KIMI_CLASSIFY_KEY, MODEL_KIMI_CHAT_KEY, MODEL_KIMI_WHATSNEW_KEY, MODEL_KIMI_TITLE_KEY,
}


async def get_task_model(session: AsyncSession, key: str) -> str | None:
    """取任务模型；未设置时返回 None（调用方应回退到全局默认）。"""
    return await get_setting(session, key)


async def set_task_model(session: AsyncSession, key: str, model: str) -> None:
    """设置任务模型；传空字符串表示清除（恢复全局默认）。"""
    if key not in _TASK_MODEL_KEYS:
        raise ValueError(f"未知任务模型 key: {key!r}")
    if model:
        await set_setting(session, key, model)
    else:
        # 清除：直接删除记录（设为空字符串语义上等同，但显式删除更干净）
        row = await session.get(AppSetting, key)
        if row is not None:
            await session.delete(row)
            await session.commit()


async def get_task_model_for_engine(
    session: AsyncSession, task: str, engine: str
) -> str | None:
    """按引擎取任务模型：各 CLI 引擎走各自命名空间 key，其余走 model::<task>。"""
    if engine == "codex":
        key = f"model::codex::{task}"
    elif engine == "kimi_cli":
        key = f"model::kimi::{task}"
    else:
        key = f"model::{task}"
    return await get_task_model(session, key)


# ── 提示词管理 ──────────────────────────────────────────────────────────────


class InvalidPromptError(Exception):
    """提示词缺少必须的占位符。"""


async def get_prompt(session: AsyncSession, key: str) -> str:
    """取提示词；DB 无值时返回默认值。"""
    stored = await get_setting(session, key)
    if stored:
        return stored
    tpl = _PROMPT_CATALOG_MAP.get(key)
    return tpl.default if tpl else ""


async def set_prompt(session: AsyncSession, key: str, value: str) -> None:
    """保存提示词，校验必须占位符存在，并追加历史版本。"""
    tpl = _PROMPT_CATALOG_MAP.get(key)
    if tpl is None:
        raise ValueError(f"未知提示词 key: {key}")
    for ph in tpl.required_placeholders:
        if ph not in value:
            raise InvalidPromptError(f"提示词必须包含占位符 {ph}")
    # 追加历史版本（版本号 = 当前最大版本 + 1）
    max_ver_result = await session.execute(
        select(func.max(PromptHistory.version)).where(PromptHistory.prompt_key == key)
    )
    max_ver = max_ver_result.scalar() or 0
    session.add(PromptHistory(prompt_key=key, version=max_ver + 1, value=value))
    await set_setting(session, key, value)


async def list_prompt_history(
    session: AsyncSession, key: str, limit: int = 50
) -> list[PromptHistory]:
    """取指定提示词的历史版本列表（最新在前）。"""
    result = await session.execute(
        select(PromptHistory)
        .where(PromptHistory.prompt_key == key)
        .order_by(PromptHistory.version.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_prompt_version(
    session: AsyncSession, key: str, version: int
) -> PromptHistory | None:
    """取某个提示词的指定版本。"""
    result = await session.execute(
        select(PromptHistory).where(
            PromptHistory.prompt_key == key,
            PromptHistory.version == version,
        )
    )
    return result.scalar_one_or_none()


async def rollback_prompt(session: AsyncSession, key: str, version: int) -> str:
    """回退到历史版本：重新执行 set_prompt（会产生新版本号）。"""
    row = await get_prompt_version(session, key, version)
    if row is None:
        raise ValueError(f"版本 {version} 不存在")
    await set_prompt(session, key, row.value)
    return row.value


# ── 新动态定时配置 ───────────────────────────────────────────

async def get_whatsnew_hour(session: AsyncSession) -> int:
    """返回新动态摘要生成的整点小时（0-23）。"""
    stored = await get_setting(session, WHATSNEW_HOUR_KEY)
    try:
        return int(stored) if stored is not None else WHATSNEW_HOUR_DEFAULT
    except ValueError:
        return WHATSNEW_HOUR_DEFAULT


async def set_whatsnew_hour(session: AsyncSession, hour: int) -> None:
    if not 0 <= hour <= 23:
        raise ValueError("hour 须在 0-23 之间")
    await set_setting(session, WHATSNEW_HOUR_KEY, str(hour))


# ── 聊天+ 文件保留期 ─────────────────────────────────────────

CHAT_FILE_RETENTION_DAYS_KEY = "chat_file_retention_days"
CHAT_FILE_RETENTION_DAYS_DEFAULT = 30


async def get_chat_file_retention_days(session: AsyncSession) -> int:
    """返回聊天+ 会话文件保留天数（DB 优先，回退默认 30）。"""
    stored = await get_setting(session, CHAT_FILE_RETENTION_DAYS_KEY)
    try:
        return int(stored) if stored is not None else CHAT_FILE_RETENTION_DAYS_DEFAULT
    except ValueError:
        return CHAT_FILE_RETENTION_DAYS_DEFAULT


async def set_chat_file_retention_days(session: AsyncSession, days: int) -> None:
    if not 1 <= days <= 3650:
        raise ValueError("保留天数须在 1-3650 之间")
    await set_setting(session, CHAT_FILE_RETENTION_DAYS_KEY, str(days))


SUGGESTED_QUESTIONS_KEY = "suggested_questions"
DEFAULT_SUGGESTED_QUESTIONS = [
    "最近一周有哪些新文档？",
    "知识库里有哪些产品的文档？",
    "如何提交技术支持请求？",
]


async def get_suggested_questions(session: AsyncSession) -> list[str]:
    """返回引导问题列表；DB 无值时返回默认。"""
    import json
    stored = await get_setting(session, SUGGESTED_QUESTIONS_KEY)
    if stored:
        try:
            parsed = json.loads(stored)
            if isinstance(parsed, list):
                return [str(q) for q in parsed if str(q).strip()]
        except (ValueError, TypeError):
            pass
    return DEFAULT_SUGGESTED_QUESTIONS


async def set_suggested_questions(session: AsyncSession, questions: list[str]) -> list[str]:
    """保存引导问题列表（最多 10 条，每条不超过 200 字）。"""
    import json
    questions = [q.strip() for q in questions if q.strip()][:10]
    await set_setting(session, SUGGESTED_QUESTIONS_KEY, json.dumps(questions, ensure_ascii=False))
    return questions


WS_SQ_KEY_PREFIX = "suggested_questions::"


async def get_workspace_suggested_questions(
    session: AsyncSession, workspace_id: str
) -> list[str] | None:
    """返回空间级引导问题；未配置（key 不存在）时返回 None。"""
    import json
    stored = await get_setting(session, f"{WS_SQ_KEY_PREFIX}{workspace_id}")
    if stored is None:
        return None
    try:
        parsed = json.loads(stored)
        if isinstance(parsed, list):
            return [str(q) for q in parsed if str(q).strip()]
    except (ValueError, TypeError):
        pass
    return []


async def set_workspace_suggested_questions(
    session: AsyncSession, workspace_id: str, questions: list[str]
) -> list[str]:
    """保存空间级引导问题（最多 10 条）。"""
    import json
    questions = [q.strip() for q in questions if q.strip()][:10]
    await set_setting(
        session,
        f"{WS_SQ_KEY_PREFIX}{workspace_id}",
        json.dumps(questions, ensure_ascii=False),
    )
    return questions


async def get_whatsnew_freq(session: AsyncSession) -> str:
    """返回新动态摘要生成频率（daily/weekly/biweekly/monthly）。"""
    stored = await get_setting(session, WHATSNEW_FREQ_KEY)
    if stored in WHATSNEW_FREQ_DAYS:
        return stored
    return WHATSNEW_FREQ_DEFAULT


async def set_whatsnew_freq(session: AsyncSession, freq: str) -> None:
    if freq not in WHATSNEW_FREQ_DAYS:
        raise ValueError(f"freq 须为 {list(WHATSNEW_FREQ_DAYS.keys())} 之一")
    await set_setting(session, WHATSNEW_FREQ_KEY, freq)


# ── 邮箱验证配置 ─────────────────────────────────────────────

REQUIRE_EMAIL_VERIFICATION_KEY = "require_email_verification"
SITE_BASE_URL_KEY = "site_base_url"


async def get_require_email_verification(session: AsyncSession) -> bool:
    stored = await get_setting(session, REQUIRE_EMAIL_VERIFICATION_KEY)
    return stored == "true" if stored is not None else False


async def set_require_email_verification(session: AsyncSession, enabled: bool) -> None:
    await set_setting(session, REQUIRE_EMAIL_VERIFICATION_KEY, "true" if enabled else "false")


async def get_site_base_url(session: AsyncSession) -> str:
    return await get_setting(session, SITE_BASE_URL_KEY) or ""


async def set_site_base_url(session: AsyncSession, url: str) -> None:
    await set_setting(session, SITE_BASE_URL_KEY, url.rstrip("/"))


# ── 对话引擎配置（独立于文档归类引擎）──────────────────────────

CHAT_ENGINE_BACKEND_KEY = "chat_engine_backend"
OPENAI_BASE_URL_KEY = "openai_base_url"
OPENAI_API_KEY_KEY = "openai_api_key"
OPENAI_MODEL_KEY = "openai_model"

_CHAT_ENGINE_IDS = {"claude_cli", "openai_compat", "codex", "kimi_cli"}


async def get_chat_engine_backend(session: AsyncSession) -> str:
    """对话引擎后端；DB 无值时默认 claude_cli。"""
    stored = await get_setting(session, CHAT_ENGINE_BACKEND_KEY)
    return stored if stored in _CHAT_ENGINE_IDS else "claude_cli"


async def set_chat_engine_backend(session: AsyncSession, backend: str) -> None:
    if backend not in _CHAT_ENGINE_IDS:
        raise ValueError(f"未知对话引擎: {backend!r}")
    await set_setting(session, CHAT_ENGINE_BACKEND_KEY, backend)


async def get_openai_base_url(session: AsyncSession) -> str:
    return await get_setting(session, OPENAI_BASE_URL_KEY) or ""


async def set_openai_base_url(session: AsyncSession, url: str) -> None:
    await set_setting(session, OPENAI_BASE_URL_KEY, url.rstrip("/"))


async def get_openai_api_key(session: AsyncSession) -> str:
    return await get_setting(session, OPENAI_API_KEY_KEY) or ""


async def set_openai_api_key(session: AsyncSession, key_val: str) -> None:
    await set_setting(session, OPENAI_API_KEY_KEY, key_val)


async def get_openai_model(session: AsyncSession) -> str:
    return await get_setting(session, OPENAI_MODEL_KEY) or ""


async def set_openai_model(session: AsyncSession, model: str) -> None:
    await set_setting(session, OPENAI_MODEL_KEY, model)


# ── 任务级请求 Headers ────────────────────────────────────────────────────────

TASK_HEADERS_CLASSIFY_KEY  = "task_headers::classify"
TASK_HEADERS_TITLE_KEY     = "task_headers::title"
TASK_HEADERS_CHAT_KEY      = "task_headers::chat"
TASK_HEADERS_WHATSNEW_KEY  = "task_headers::whatsnew"

def _make_portkey_default(task: str) -> str:
    return json.dumps({"x-portkey-metadata": json.dumps({"x-task": task})})

_TASK_HEADERS_DEFAULTS: dict[str, str] = {
    TASK_HEADERS_CLASSIFY_KEY: _make_portkey_default("classify"),
    TASK_HEADERS_TITLE_KEY:    _make_portkey_default("title"),
    TASK_HEADERS_CHAT_KEY:     _make_portkey_default("chat"),
    TASK_HEADERS_WHATSNEW_KEY: _make_portkey_default("whatsnew"),
}

ALL_TASK_HEADER_KEYS = [
    TASK_HEADERS_CLASSIFY_KEY,
    TASK_HEADERS_TITLE_KEY,
    TASK_HEADERS_CHAT_KEY,
    TASK_HEADERS_WHATSNEW_KEY,
]


async def get_task_headers(session: AsyncSession, key: str) -> dict[str, str]:
    """读取指定任务的自定义 headers，未配置时返回默认值。"""
    val = await get_setting(session, key)
    raw = val if val is not None else _TASK_HEADERS_DEFAULTS.get(key, "{}")
    try:
        result = json.loads(raw)
        return result if isinstance(result, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


async def set_task_headers(session: AsyncSession, key: str, headers: dict[str, str]) -> None:
    """保存指定任务的自定义 headers（覆盖写）。"""
    await set_setting(session, key, json.dumps(headers, ensure_ascii=False))


# ── SSO 联合登录 ─────────────────────────────────────────────────────────────

SSO_ENABLED_KEY = "sso_enabled"


def render_task_headers(
    headers: dict[str, str],
    *,
    user_email: str | None = None,
    user_role: str | None = None,
) -> dict[str, str]:
    """将 header value 中的模板变量替换为实际用户信息。

    支持的变量：
      $user  → 发起请求的用户邮箱
      $role  → 发起请求的用户角色

    变量未提供时替换为空字符串。管理员在 Task Headers 配置界面填写变量，
    后台在每次请求时调用此函数完成替换。
    """
    if not headers:
        return headers
    replacements = {
        "$user": user_email or "",
        "$role": user_role or "",
    }
    return {
        k: v.replace("$user", replacements["$user"]).replace("$role", replacements["$role"])
        for k, v in headers.items()
    }


# ── 运行时可调配置（DB 覆盖优先，回落 env 默认） ────────────────────────────

JWT_EXPIRE_MIN_KEY = "jwt_expire_min"
MAX_UPLOAD_MB_KEY = "max_upload_mb"
DOWNLOAD_URL_TTL_SEC_KEY = "download_url_ttl_sec"
ENGINE_IDLE_TIMEOUT_SEC_KEY = "engine_idle_timeout_sec"


async def get_jwt_expire_min(session: AsyncSession) -> int:
    val = await get_setting(session, JWT_EXPIRE_MIN_KEY)
    if val is not None:
        try:
            return max(1, int(val))
        except ValueError:
            pass
    return get_settings().jwt_expire_min


async def set_jwt_expire_min(session: AsyncSession, minutes: int) -> None:
    if minutes < 1:
        raise ValueError("JWT 过期时间不得小于 1 分钟")
    await set_setting(session, JWT_EXPIRE_MIN_KEY, str(minutes))


async def get_max_upload_mb(session: AsyncSession) -> int:
    val = await get_setting(session, MAX_UPLOAD_MB_KEY)
    if val is not None:
        try:
            return max(1, int(val))
        except ValueError:
            pass
    return get_settings().max_upload_mb


async def set_max_upload_mb(session: AsyncSession, mb: int) -> None:
    if mb < 1:
        raise ValueError("上传限制不得小于 1 MB")
    await set_setting(session, MAX_UPLOAD_MB_KEY, str(mb))


async def get_download_url_ttl_sec(session: AsyncSession) -> int:
    val = await get_setting(session, DOWNLOAD_URL_TTL_SEC_KEY)
    if val is not None:
        try:
            return max(60, int(val))
        except ValueError:
            pass
    return get_settings().download_url_ttl_sec


async def set_download_url_ttl_sec(session: AsyncSession, seconds: int) -> None:
    if seconds < 60:
        raise ValueError("下载链接有效期不得小于 60 秒")
    await set_setting(session, DOWNLOAD_URL_TTL_SEC_KEY, str(seconds))


async def get_engine_idle_timeout_sec(session: AsyncSession) -> int:
    val = await get_setting(session, ENGINE_IDLE_TIMEOUT_SEC_KEY)
    if val is not None:
        try:
            return max(30, int(val))
        except ValueError:
            pass
    return get_settings().engine_idle_timeout_sec


async def set_engine_idle_timeout_sec(session: AsyncSession, seconds: int) -> None:
    if seconds < 30:
        raise ValueError("引擎空闲超时不得小于 30 秒")
    await set_setting(session, ENGINE_IDLE_TIMEOUT_SEC_KEY, str(seconds))


# ── SMTP 配置（DB 覆盖优先，回落 env 默认） ─────────────────────────────────

SMTP_HOST_KEY = "smtp_host"
SMTP_PORT_KEY = "smtp_port"
SMTP_USER_KEY = "smtp_user"
SMTP_PASSWORD_KEY = "smtp_password"  # noqa: S105
SMTP_FROM_KEY = "smtp_from"
SMTP_TLS_KEY = "smtp_tls"


async def get_smtp_host(session: AsyncSession) -> str:
    val = await get_setting(session, SMTP_HOST_KEY)
    return val if val is not None else get_settings().smtp_host


async def set_smtp_host(session: AsyncSession, host: str) -> None:
    await set_setting(session, SMTP_HOST_KEY, host.strip())


async def get_smtp_port(session: AsyncSession) -> int:
    val = await get_setting(session, SMTP_PORT_KEY)
    if val is not None:
        try:
            return max(1, min(65535, int(val)))
        except ValueError:
            pass
    return get_settings().smtp_port


async def set_smtp_port(session: AsyncSession, port: int) -> None:
    if not (1 <= port <= 65535):
        raise ValueError("SMTP 端口须在 1–65535 范围内")
    await set_setting(session, SMTP_PORT_KEY, str(port))


async def get_smtp_user(session: AsyncSession) -> str:
    val = await get_setting(session, SMTP_USER_KEY)
    return val if val is not None else get_settings().smtp_user


async def set_smtp_user(session: AsyncSession, user: str) -> None:
    await set_setting(session, SMTP_USER_KEY, user.strip())


async def get_smtp_password(session: AsyncSession) -> str:
    val = await get_setting(session, SMTP_PASSWORD_KEY)
    return val if val is not None else get_settings().smtp_password


async def set_smtp_password(session: AsyncSession, password: str) -> None:
    await set_setting(session, SMTP_PASSWORD_KEY, password)


async def get_smtp_from(session: AsyncSession) -> str:
    val = await get_setting(session, SMTP_FROM_KEY)
    return val if val is not None else get_settings().smtp_from


async def set_smtp_from(session: AsyncSession, from_addr: str) -> None:
    await set_setting(session, SMTP_FROM_KEY, from_addr.strip())


async def get_smtp_tls(session: AsyncSession) -> bool:
    val = await get_setting(session, SMTP_TLS_KEY)
    if val is not None:
        return val == "true"
    return get_settings().smtp_tls


async def set_smtp_tls(session: AsyncSession, tls: bool) -> None:
    await set_setting(session, SMTP_TLS_KEY, "true" if tls else "false")


# ── Case 录入默认保存空间 ──────────────────────────────────────────────────
# 管理员配置：Case 录入生成的文档默认保存到哪个空间（未设则 Case 录入不可用）。

CASE_DEFAULT_WORKSPACE_KEY = "case_default_workspace_id"


async def get_case_default_workspace_id(session: AsyncSession) -> str | None:
    """返回默认空间 UUID 字符串；未配置返回 None。"""
    return await get_setting(session, CASE_DEFAULT_WORKSPACE_KEY)


async def set_case_default_workspace_id(session: AsyncSession, workspace_id: str) -> None:
    await set_setting(session, CASE_DEFAULT_WORKSPACE_KEY, workspace_id.strip())


# ── MCP Server 开关 ──────────────────────────────────────────────────────────
# 管理员控制是否启用 MCP Streamable HTTP 服务；默认关闭，需主动开启。

MCP_ENABLED_KEY = "mcp_enabled"


async def get_mcp_enabled(session: AsyncSession) -> bool:
    stored = await get_setting(session, MCP_ENABLED_KEY)
    return stored == "true" if stored is not None else False


async def set_mcp_enabled(session: AsyncSession, enabled: bool) -> None:
    await set_setting(session, MCP_ENABLED_KEY, "true" if enabled else "false")

MCP_DESCRIPTION_KEY = "mcp_description"

MCP_DESCRIPTION_DEFAULT = (
    "This MCP server provides access to a knowledge base of internal documents "
    "and technical resources. Use list_workspaces to discover available knowledge "
    "domains, then list_documents to search or browse. Call get_document_text to "
    "read the extracted content, or get_document_download_url to obtain a 1-hour "
    "download link for the original file. All access is scoped to the workspaces "
    "your API key owner belongs to."
)


async def get_mcp_description(session: AsyncSession) -> str:
    stored = await get_setting(session, MCP_DESCRIPTION_KEY)
    return stored if stored else MCP_DESCRIPTION_DEFAULT


async def set_mcp_description(session: AsyncSession, description: str) -> None:
    await set_setting(session, MCP_DESCRIPTION_KEY, description.strip())
