from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from rc_pipeline.cleaners.markup_cleaner import count_cjk, strip_companion_boilerplate
from rc_pipeline.schemas import DialogueExample, NormalizedRoleDoc, QuarantineRecord

# 双人/多角色机制卡特征（仅入库单人角色，剔除双人/多角色机制卡）
_MULTI_ROLE_PATTERNS = (
    re.compile(r"##\s*双人回复机制"),
    re.compile(r"必须输出两个角色的反"),
    re.compile(r"同时扮演两位|同时扮演两个|扮演两个角色|扮演两位角色"),
    re.compile(r"双男主|双女主|双胞胎兄弟.*同时|两位男主"),
)

_GENDER_MAP = {1: "男", 2: "女", 0: "未知"}


def _parse_sql_values_tuple(values_str: str) -> list[Any]:
    """轻量 SQL VALUES 词法解析器，准确处理单引号转义、\\n 与 NULL/数字。"""
    fields: list[Any] = []
    i = 0
    n = len(values_str)
    while i < n:
        while i < n and values_str[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        ch = values_str[i]
        if ch == "'":
            i += 1
            buf: list[str] = []
            while i < n:
                c = values_str[i]
                if c == "\\" and i + 1 < n:
                    nxt = values_str[i + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "r":
                        buf.append("\r")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt in ("'", '"', "\\"):
                        buf.append(nxt)
                    else:
                        buf.append(nxt)
                    i += 2
                elif c == "'":
                    if i + 1 < n and values_str[i + 1] == "'":
                        buf.append("'")
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    buf.append(c)
                    i += 1
            fields.append("".join(buf))
        else:
            start = i
            while i < n and values_str[i] != ",":
                i += 1
            token = values_str[start:i].strip()
            if token.upper() == "NULL":
                fields.append(None)
            else:
                try:
                    fields.append(int(token))
                except ValueError:
                    try:
                        fields.append(float(token))
                    except ValueError:
                        fields.append(token)
    return fields


def parse_insert_line(line: str) -> dict[str, Any] | None:
    m = re.match(
        r"^\s*INSERT\s+INTO\s+[^\(]+\(([^)]+)\)\s+VALUES\s*\((.*)\)\s*;\s*$",
        line.strip(),
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    cols = [c.strip().strip("`") for c in m.group(1).split(",")]
    vals = _parse_sql_values_tuple(m.group(2))
    if len(cols) != len(vals):
        return None
    return dict(zip(cols, vals))


def _split_companion_sections(prompt_body: str) -> dict[str, str]:
    """兼容两套主流结构化模板：【标题】块 与 **1.基础信息** / **性格特点** Markdown 块。"""
    sections: dict[str, list[str]] = {}
    # 识别独立行标题：【xxx】 或 **xxx：** 或 ## xxx
    header_re = re.compile(
        r"(?m)^(?:\s*#{1,3}\s*|\s*\*{1,2}\s*|\s*【)([^】*\n]{2,26})(?:】|\*{1,2})?[：:]?\s*$"
    )
    matches = list(header_re.finditer(prompt_body))
    if not matches:
        return {"raw": prompt_body.strip()}

    lead = prompt_body[: matches[0].start()].strip()
    if lead:
        sections.setdefault("lead", []).append(lead)

    for idx, match in enumerate(matches):
        title = match.group(1).strip().strip("：:*# ")
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(prompt_body)
        body = prompt_body[match.end() : end].strip()
        if not body:
            continue
        sections.setdefault(title, []).append(body)

    return {k: "\n".join(v).strip() for k, v in sections.items()}


def _extract_examples(text: str) -> list[DialogueExample]:
    if not text:
        return []
    # 清除常见“补充信息：即你可以将动作...”提示句
    cleaned = re.sub(r"补充信息[：:][^\n]*\n?", "", text).strip()
    # 按 示例1 / 台词1 / -台词1 拆成独立原子对话，绝不按句号腰斩
    blocks = re.split(r"(?m)^(?:-?\s*(?:示例|台词|对话)\s*\d+\s*[：:]?)", cleaned)
    headers = re.findall(r"(?m)^(?:-?\s*(?:示例|台词|对话)\s*\d+\s*[：:]?[^\n]*)", cleaned)
    examples: list[DialogueExample] = []

    if len(blocks) > 1:
        for idx, blk in enumerate(blocks[1:]):
            blk_text = blk.strip()
            if not blk_text:
                continue
            lines = [ln.strip() for ln in blk_text.splitlines() if ln.strip()]
            scene = ""
            if idx < len(headers):
                h = re.sub(r"^-?\s*(?:示例|台词|对话)\s*\d+\s*[：:]?", "", headers[idx]).strip()
                if h and not h.startswith(("（", "(", "“", '"')):
                    scene = h
                    if lines and lines[0] == h:
                        lines = lines[1:]
            role_line = "\n".join(lines).strip()
            if role_line:
                examples.append(DialogueExample(scene=scene, user="", role=role_line))
    else:
        for para in re.split(r"\n{2,}", cleaned):
            p = para.strip()
            if len(p) >= 15:
                examples.append(DialogueExample(scene="", user="", role=p))
    return examples


DEFAULT_COMPANION_QUALITY_SCORE = 0.75


def _is_multi_role_companion(name: str, tags_str: str, prompt_body: str) -> str | None:
    if any(p.search(prompt_body) for p in _MULTI_ROLE_PATTERNS):
        return "命中双人/多角色回复机制"
    if any(k in tags_str for k in ("双男主", "双女主", "群像", "多角色", "合集")):
        return "标签标注为多角色/群像"
    if any(sep in name for sep in ("&", "＆", "/", "、")) and len(name) >= 5:
        return "角色名包含多主体分隔符"
    return None


def parse_companion_sql_file(
    sql_path: Path,
    only_active_state: bool = True,
    exclude_multi_role: bool = True,
) -> tuple[list[NormalizedRoleDoc], list[QuarantineRecord]]:
    docs: list[NormalizedRoleDoc] = []
    quarantined: list[QuarantineRecord] = []

    raw_text = sql_path.read_text(encoding="utf-8", errors="replace")
    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        if not line.strip().upper().startswith("INSERT INTO"):
            continue
        row = parse_insert_line(line)
        if not row:
            quarantined.append(
                QuarantineRecord(
                    source_kind="verified_companion",
                    source_file=f"{sql_path.name}:L{line_no}",
                    name=f"line_{line_no}",
                    reason_code="sql_parse_error",
                    reason="SQL INSERT 列值解析失败",
                )
            )
            continue

        name = str(row.get("name") or "").strip()
        state = int(row.get("state") or 0)
        raw_prompt = str(row.get("role_prompt") or "")
        tags_raw = str(row.get("tags") or "")

        if only_active_state and state != 1:
            quarantined.append(
                QuarantineRecord(
                    source_kind="verified_companion",
                    source_file=f"{sql_path.name}:L{line_no}",
                    name=name or f"id_{row.get('id')}",
                    reason_code="inactive_state",
                    reason=f"state={state}（非启用状态，按规则过滤）",
                    stats={"id": row.get("id"), "state": state},
                )
            )
            continue

        clean_prompt = strip_companion_boilerplate(raw_prompt)
        if exclude_multi_role:
            multi_reason = _is_multi_role_companion(name, tags_raw, clean_prompt)
            if multi_reason:
                quarantined.append(
                    QuarantineRecord(
                        source_kind="verified_companion",
                        source_file=f"{sql_path.name}:L{line_no}",
                        name=name,
                        reason_code="multi_role_excluded",
                        reason=multi_reason,
                        stats={"id": row.get("id"), "tags": tags_raw},
                    )
                )
                continue

        if count_cjk(clean_prompt) < 120:
            quarantined.append(
                QuarantineRecord(
                    source_kind="verified_companion",
                    source_file=f"{sql_path.name}:L{line_no}",
                    name=name,
                    reason_code="low_narrative",
                    reason="剥离平台样板后有效正文不足 120 字",
                    stats={"id": row.get("id"), "cjk": count_cjk(clean_prompt)},
                )
            )
            continue

        sections = _split_companion_sections(clean_prompt)
        blurb = str(row.get("blurb") or "").strip()
        backstory = str(row.get("backstory") or "").strip()
        opening_line = str(row.get("opening_line") or "").strip()
        im_welcome = str(row.get("im_phone_welcome") or "").strip()
        genre_tags = [t.strip() for t in re.split(r"[,，、]", tags_raw) if t.strip()]
        gender = _GENDER_MAP.get(int(row.get("gender") or 0), "未知")

        # 从各小节映射到 NormalizedRoleDoc 标准槽位
        premise_parts: list[str] = []
        surface_p: list[str] = []
        hidden_p: list[str] = []
        traits_parts: list[str] = []
        motivation_parts: list[str] = []
        relation_parts: list[str] = []
        user_persona_parts: list[str] = []
        facts_parts: list[str] = []
        voice_parts: list[str] = []
        stages_parts: list[str] = []
        world_parts: list[str] = []
        examples: list[DialogueExample] = []
        notes_parts: list[str] = []
        extra_openings: list[str] = []

        for title, body in sections.items():
            if title == "lead":
                # 去掉“你将扮演一个人物角色...”这类开头套话后保留核心人设摘要
                trimmed = re.sub(r"现在起你开始扮演[^\n]*\n?", "", body)
                trimmed = re.sub(r"你将扮演一个人物角色[^\n]*\n?", "", trimmed).strip()
                if trimmed and len(trimmed) >= 15:
                    notes_parts.append(trimmed)
            elif any(k in title for k in ("基础信息", "基本信息", "基础档案", "姓名", "身份", "外观", "身材", "年龄", "当前状态")):
                premise_parts.append(f"{title}：{body}" if len(title) <= 6 else body)
            elif "表面性格" in title or "外在" in title:
                surface_p.append(body)
            elif "潜在性格" in title or "内在" in title or "面具与内核" in title:
                hidden_p.append(body)
            elif any(k in title for k in ("性格", "侧写", "特点")):
                traits_parts.append(body)
            elif any(k in title for k in ("执念", "动机", "矛盾", "核心冲突", "软肋")):
                motivation_parts.append(body)
            elif any(k in title for k in ("用户信息", "关于user", "主控")):
                user_persona_parts.append(body)
            elif any(k in title for k in ("过往", "经历", "生平", "成长")):
                facts_parts.append(body)
            elif any(k in title for k in ("关系", "羁绊", "看法")):
                relation_parts.append(body)
            elif any(k in title for k in ("分阶段", "阶段演变", "亲密度")):
                stages_parts.append(body)
            elif any(k in title for k in ("语言", "说话", "互动", "回复要求")):
                voice_parts.append(body)
            elif any(k in title for k in ("台词", "示例", "口头禅")):
                examples.extend(_extract_examples(body))
            elif "世界" in title or "背景" in title:
                world_parts.append(body)
            elif "开场白" in title:
                if body and body != opening_line:
                    extra_openings.append(body)
            elif any(k in title for k in ("禁止", "禁区", "注意")):
                notes_parts.append(f"{title}：{body}")
            else:
                # 未识别标题归入经历/背景或补充说明，避免信息丢失
                if len(body) >= 30:
                    notes_parts.append(f"【{title}】\n{body}")

        # 合并 backstory 到玩家关系/主控身份与经历
        if backstory:
            if not relation_parts:
                relation_parts.append(backstory)
            else:
                facts_parts.insert(0, backstory)
            # 提取“你是...”句作为玩家主控身份线索
            user_lines = [
                ln.strip()
                for ln in backstory.splitlines()
                if re.match(r"^(?:你|主控|玩家)", ln.strip())
            ]
            if user_lines and not user_persona_parts:
                user_persona_parts.extend(user_lines)

        persona_contrast = ""
        if surface_p or hidden_p:
            parts = []
            if surface_p:
                parts.append("表面：" + "\n".join(surface_p))
            if hidden_p:
                parts.append("内在：" + "\n".join(hidden_p))
            persona_contrast = "\n".join(parts)

        all_traits: list[str] = []
        for blk in traits_parts + surface_p + hidden_p:
            for ln in blk.splitlines():
                s = ln.strip().lstrip("-•*· ")
                if s:
                    all_traits.append(s)

        openings: list[str] = []
        if opening_line:
            openings.append(opening_line)
        for op in extra_openings:
            if op not in openings:
                openings.append(op)
        if im_welcome:
            notes_parts.append(f"IM欢迎短句：{im_welcome}")

        chat_rounds = int(row.get("chat_round_count") or 0)
        chat_users = int(row.get("chat_user_count") or 0)
        q_score = DEFAULT_COMPANION_QUALITY_SCORE

        digest = hashlib.sha256(f"companion:{row.get('id')}:{name}".encode("utf-8")).hexdigest()[:16]
        docs.append(
            NormalizedRoleDoc(
                doc_uid=f"companion_{row.get('id')}_{digest}",
                source_kind="verified_companion",
                source_file=f"{sql_path.name}:L{line_no}",
                card_type="single",
                name=name,
                gender=gender,
                blurb=blurb,
                premise="\n".join(premise_parts).strip() or backstory or blurb,
                user_persona="\n".join(user_persona_parts).strip(),
                persona_contrast=persona_contrast,
                traits=all_traits[:12],
                genre_tags=genre_tags,
                motivation="\n".join(motivation_parts).strip(),
                relation="\n".join(relation_parts).strip(),
                facts=[f.strip() for blk in facts_parts for f in re.split(r"\n+", blk) if len(f.strip()) >= 8],
                world_background="\n".join(world_parts).strip(),
                voice_guide="\n".join(voice_parts).strip(),
                stages=[s.strip() for blk in stages_parts for s in re.split(r"\n+", blk) if len(s.strip()) >= 6],
                openings=openings,
                examples=examples,
                worldbook=[],
                notes="\n\n".join(notes_parts).strip(),
                quality_score=q_score,
                raw_stats={
                    "companion_id": row.get("id"),
                    "uid": row.get("uid"),
                    "chat_user_count": chat_users,
                    "chat_round_count": chat_rounds,
                    "comment_count": int(row.get("comment_count") or 0),
                    "clean_cjk": count_cjk(clean_prompt),
                },
                triage={
                    "card_type": "single",
                    "confidence": 0.98,
                    "needs_llm_review": False,
                    "reasons": ["结构化SQL启用单人角色"],
                },
            )
        )

    return docs, quarantined
