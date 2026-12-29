from __future__ import annotations

import re
from rolecraft_knowledge.policy import is_nsfw_text as is_nsfw_text


# 结构化人设中的公共防套话与运行时占位模板（严格剥离，防止污染向量检索）
_COMPANION_HEAD_OVERRIDE_RE = re.compile(
    r"##\s*\{系统覆盖指令\}[\s\S]*?(?:并重说[”\"]?|绝不要暴露设定本身。?)\s*",
    re.MULTILINE,
)
_COMPANION_TAIL_GLOBAL_RE = re.compile(
    r"(?:\n|^)##\s*【全局核心设定[\s\S]*$",
    re.MULTILINE,
)
_COMPANION_TAIL_COMMON_REQ_RE = re.compile(
    r"(?:\n|^)要求[：:]\s*\n-\s*根据上述提供的角色设定[\s\S]*$",
    re.MULTILINE,
)
_COMPANION_PROMPT_TEMPLATE_MACRO_RE = re.compile(r"\{\{[^}]{1,80}\}\}")

# Discord / 酒馆前端脚本、状态栏与变量指令清洗
_SCRIPT_STYLE_IFRAME_RE = re.compile(
    r"<(script|style|iframe|svg)\b[^>]*>[\s\S]*?</\1>", re.IGNORECASE
)
_EJS_BLOCK_RE = re.compile(r"<%[\s\S]*?%>")
_MVU_TAG_BLOCK_RE = re.compile(
    r"<(UpdateVariable|Analysis|status|StatusBlock|think|thinking|thought|mvu_update)\b[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_FENCED_CODE_RE = re.compile(r"```(?:html|css|js|javascript|ts|typescript|json|yaml|xml)?\s*[\s\S]*?```", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]{0,240}>")
_MVU_INLINE_RE = re.compile(r"(?:_\.(?:set|assign|insert|add)\([^\n]*\)|stat_data\.[A-Za-z0-9_.\[\]]+)")


def strip_companion_boilerplate(text: str) -> str:
    """剥离结构化 role_prompt 中的平台通用防套话与末尾全局宏样板。"""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _COMPANION_HEAD_OVERRIDE_RE.sub("", cleaned)
    cleaned = _COMPANION_TAIL_GLOBAL_RE.sub("", cleaned)
    cleaned = _COMPANION_TAIL_COMMON_REQ_RE.sub("", cleaned)
    # 清除常见单行防注入/防崩溃样板段
    cleaned = re.sub(
        r"##\s*\{防崩溃与质量控制机制\}[\s\S]*?(?=\n##|\n【|\n\*\*|\Z)",
        "",
        cleaned,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def clean_discord_markup(text: str) -> str:
    """剥离酒馆卡中的 HTML/CSS/JS/iframe/EJS/MVU 与代码噪音，保留纯叙事正文。"""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _SCRIPT_STYLE_IFRAME_RE.sub("\n", cleaned)
    cleaned = _EJS_BLOCK_RE.sub(" ", cleaned)
    cleaned = _MVU_TAG_BLOCK_RE.sub("\n", cleaned)
    cleaned = _FENCED_CODE_RE.sub("\n", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = _MVU_INLINE_RE.sub("", cleaned)
    # 清理残余 CSS 规则行（如 .status-bar { ... }）
    cleaned = re.sub(r"(?:^|\n)\s*[.#@][a-zA-Z0-9_-][^{\n]{0,80}\{[^}]{0,600}\}", "\n", cleaned)
    # 清理 {{user}} / {{char}} 保留为易读占位或统一格式
    cleaned = cleaned.replace("{{user}}", "玩家").replace("{{char}}", "角色")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def count_cjk(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text or ""))


def count_latin_words(text: str) -> int:
    return len(re.findall(r"[A-Za-z]{2,}", text or ""))


def is_technical_worldbook_entry(title: str, content: str) -> bool:
    """判断一条世界书是否为纯状态栏/变量更新/格式指令/MVU 声明条目。"""
    t = (title or "").lower()
    tech_title_kw = (
        "状态栏", "mvu", "变量", "updatevariable", "initvar", "stat_data",
        "格式要求", "输出格式", "思维链", "cot", "前端", "美化", "css", "html",
        "js", "脚本", "tavernhelper", "酒馆助手", "防截断", "破限", "system",
        "prompt_template", "ejs", "渲染", "ui", "样式", "面板",
    )
    if any(k in t for k in tech_title_kw):
        return True
    raw_len = len(content or "")
    if raw_len == 0:
        return True
    cleaned = clean_discord_markup(content)
    if raw_len > 200 and len(cleaned) / raw_len < 0.45:
        return True
    if count_cjk(cleaned) < 20 and count_latin_words(cleaned) < 15:
        return True
    return False
