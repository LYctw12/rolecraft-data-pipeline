from __future__ import annotations

import hashlib
from rolecraft_knowledge.policy import clean_meta
import re
from typing import Any

from rc_pipeline.cleaners.markup_cleaner import is_nsfw_text
from rc_pipeline.schemas import (
    DIMENSION_META,
    NormalizedRoleDoc,
    StructuredChunk,
)


def _split_long_paragraph(text: str, max_chars: int = 420) -> list[str]:
    """仅在单块超过 max_chars 时按自然段或完整句子切分，保留语义完整。"""
    t = (text or "").strip()
    if not t:
        return []
    if len(t) <= max_chars:
        return [t]
    parts: list[str] = []
    buf = ""
    for para in re.split(r"\n+", t):
        p = para.strip()
        if not p:
            continue
        if len(p) <= max_chars:
            if len(buf) + len(p) + 1 <= max_chars:
                buf = f"{buf}\n{p}".strip()
            else:
                if buf:
                    parts.append(buf)
                buf = p
        else:
            if buf:
                parts.append(buf)
                buf = ""
            sent_buf = ""
            for sent in re.split(r"(?<=[。！？!?])", p):
                s = sent.strip()
                if not s:
                    continue
                if len(sent_buf) + len(s) <= max_chars:
                    sent_buf += s
                else:
                    if sent_buf:
                        parts.append(sent_buf)
                    sent_buf = s
            if sent_buf:
                parts.append(sent_buf)
    if buf:
        parts.append(buf)
    return parts


def _infer_wb_category(title: str, content: str) -> str:
    txt = f"{title} {content[:120]}"
    if any(k in txt for k in ("世界观", "背景", "城市", "国家", "时代", "组织", "势力", "学校", "公司", "行业")):
        return "world_background"
    if any(k in txt for k in ("过去", "过往", "回忆", "往事", "经历", "童年", "当年")):
        return "experience"
    if any(k in txt for k in ("阶段", "好感", "亲密", "关系进展")):
        return "stages"
    if any(k in txt for k in ("说话", "语气", "口癖", "口吻", "语言")):
        return "voice"
    return "worldbook_rule"


def build_chunks_for_doc(
    doc: NormalizedRoleDoc,
    max_wb_chunks: int = 24,
    filter_nsfw: bool = True,
    nsfw_stats: dict[str, Any] | None = None,
) -> list[StructuredChunk]:
    """按 11 维槽位感知切分，绝不拦腰斩断完整对话示例、开场白或单条世界书。"""
    chunks: list[StructuredChunk] = []
    seq = 0
    base_meta: dict[str, Any] = {
        "subject_name": doc.name,
        "card_type": doc.card_type,
        "source_kind": doc.source_kind,
        "gender": doc.gender,
        "genre_tags": doc.genre_tags,
        "quality_score": doc.quality_score,
    }

    def add_chunk(category: str, text: str, extra_meta: dict[str, Any] | None = None, extra_cats: list[str] | None = None) -> None:
        nonlocal seq
        body = (text or "").strip()
        if len(body) < 18:
            return
        if filter_nsfw:
            flagged, _reasons = is_nsfw_text(body)
            if flagged:
                if nsfw_stats is not None:
                    nsfw_stats["total"] = nsfw_stats.get("total", 0) + 1
                    by_src = nsfw_stats.setdefault("by_source", {})
                    by_src[doc.source_kind] = by_src.get(doc.source_kind, 0) + 1
                    by_doc = nsfw_stats.setdefault("by_doc", {})
                    by_doc[doc.name] = by_doc.get(doc.name, 0) + 1
                return
        seq += 1
        cats = [category] + [c for c in (extra_cats or []) if c != category]
        meta = dict(base_meta)
        meta["target_field"] = DIMENSION_META.get(category, {}).get("target_field", "")
        if extra_meta:
            meta.update(extra_meta)
        uid = hashlib.sha256(f"{doc.doc_uid}:{seq}:{body[:80]}".encode("utf-8")).hexdigest()[:16]
        chunks.append(
            StructuredChunk(
                chunk_uid=f"chk_{uid}",
                doc_uid=doc.doc_uid,
                source_name=doc.name,
                source_kind=doc.source_kind,
                seq=seq,
                category=category,
                categories=cats,
                text=body,
                meta=clean_meta(meta) if filter_nsfw else meta,
            )
        )

    # 世界卡只抽取世界观、职业/势力与核心矛盾，避免污染单人性格/开场维度
    if doc.card_type == "world_narrative":
        if doc.world_background:
            for p in _split_long_paragraph(doc.world_background, 480)[:6]:
                add_chunk("world_background", p)
        if doc.premise:
            for p in _split_long_paragraph(doc.premise, 480)[:6]:
                add_chunk("world_background", p, extra_cats=["occupation"])
        for wb in doc.worldbook[:max_wb_chunks]:
            cat = _infer_wb_category(wb.title, wb.content)
            if cat in ("world_background", "worldbook_rule", "occupation", "motivation"):
                for p in _split_long_paragraph(f"【{wb.title}】\n{wb.content}", 500)[:2]:
                    add_chunk(
                        cat,
                        p,
                        extra_meta={"worldbook_trigger": {"type": wb.trigger_type, "keys": wb.keys}},
                    )
        return chunks

    # 1. 身份与处境 (occupation)
    if doc.premise:
        for p in _split_long_paragraph(doc.premise, 450)[:8]:
            add_chunk("occupation", p)

    # 2. 性格与反差 (personality)
    if doc.persona_contrast:
        for p in _split_long_paragraph(doc.persona_contrast, 480):
            add_chunk("personality", p)
    elif doc.traits:
        add_chunk("personality", "性格特点：" + "\n".join(doc.traits))

    # 3. 动机与矛盾 (motivation)
    if doc.motivation:
        for p in _split_long_paragraph(doc.motivation, 450):
            add_chunk("motivation", p)

    # 4. 玩家关系与主控身份 (relation)
    rel_block = "\n".join(x for x in (doc.relation, f"主控身份：{doc.user_persona}" if doc.user_persona else "") if x).strip()
    if rel_block:
        for p in _split_long_paragraph(rel_block, 450)[:4]:
            add_chunk("relation", p)

    # 5. 关系发展阶段 (stages)
    if doc.stages:
        for p in _split_long_paragraph("\n".join(doc.stages), 480):
            add_chunk("stages", p)

    # 6. 过往经历与羁绊 (experience) - 按单段/事件保留
    if doc.facts:
        buf = ""
        for item in doc.facts[:20]:
            if len(buf) + len(item) + 1 <= 420:
                buf = f"{buf}\n{item}".strip()
            else:
                if buf:
                    add_chunk("experience", buf)
                buf = item
        if buf:
            add_chunk("experience", buf)

    # 7. 语言风格与演绎 (voice)
    if doc.voice_guide:
        for p in _split_long_paragraph(doc.voice_guide, 480)[:4]:
            add_chunk("voice", p)

    # 8. 开场白情境 (opening) - 单条完整保留，上限放宽至 800 字
    for idx, op in enumerate(doc.openings[:5], start=1):
        add_chunk("opening", op[:800], extra_meta={"opening_index": idx})

    # 9. 情境对话示例 (dialogue_example) - 单组原子保留，绝不腰斩
    for idx, ex in enumerate(doc.examples[:8], start=1):
        lines = []
        if ex.scene:
            lines.append(f"情境：{ex.scene}")
        if ex.user:
            lines.append(f"玩家：{ex.user}")
        if ex.role:
            lines.append(f"角色：{ex.role}")
        add_chunk("dialogue_example", "\n".join(lines)[:700], extra_meta={"example_index": idx})

    # 10. 时代与世界背景 (world_background)
    if doc.world_background:
        for p in _split_long_paragraph(doc.world_background, 480)[:4]:
            add_chunk("world_background", p)

    # 11. 条件世界书规则 (worldbook_rule / 细分维度)
    for wb in doc.worldbook[:max_wb_chunks]:
        cat = _infer_wb_category(wb.title, wb.content)
        for p in _split_long_paragraph(f"【{wb.title}】\n{wb.content}", 500)[:2]:
            add_chunk(
                cat,
                p,
                extra_meta={"worldbook_trigger": {"type": wb.trigger_type, "keys": wb.keys}},
            )

    return chunks
