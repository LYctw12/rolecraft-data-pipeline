"""Conservative metadata-only filtering for forum download candidates."""

import re
import unicodedata


NOTICE_TAGS = {"公告", "官方公告", "卡区公告", "卡区通知", "版规", "新手导航"}
NOTICE_TITLE = re.compile(
    r"(?:卡区(?:服务器)?|论坛|社区|服务器|频道)(?:开启|开放|关闭|迁移)(?:通知|公告)"
    r"|(?:卡区|论坛|社区|频道)?(?:版规|版规说明|公告|官方公告)"
    r"|(?:卡区|论坛|社区|频道|服务器|新手)(?:入口|导航)"
)
NOTICE_PREFIX = re.compile(r"^(?:【(?:公告|官方公告|卡区公告|版规)】|\[(?:公告|官方公告|卡区公告|版规)\])")
POSTING_GUIDE = re.compile(
    r"(?:(?:SFW|NSFW)[-—·•]?)?(?:(?:女性向|男性向|全性向)[-—·•]?)?"
    r"(?:纯文字区|轻前端[·•]美化区|轻前端区|美化区|卡区|论坛)?发帖指南",
    re.I,
)


def skip_candidate_reason(title, tags=()):
    if isinstance(tags, (list, tuple, set)):
        for tag in tags:
            name = tag.get("name") if isinstance(tag, dict) else tag
            if isinstance(name, str) and name.strip() in NOTICE_TAGS:
                return "forum_notice_tag"
    normalized = unicodedata.normalize("NFKC", str(title or "")).strip()
    if NOTICE_PREFIX.match(normalized):
        return "forum_notice_title"
    plain = re.sub(r"\s+", "", normalized).strip("📢📣📌🔔!！。:：")
    if NOTICE_TITLE.fullmatch(plain) or POSTING_GUIDE.fullmatch(plain):
        return "forum_notice_title"
    return ""


def candidate_priority(title):
    return int("查看标注消息" in str(title or "") or "查看標註消息" in str(title or ""))
