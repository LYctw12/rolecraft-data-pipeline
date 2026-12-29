from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

from rc_pipeline.cleaners.markup_cleaner import (
    clean_discord_markup,
    count_cjk,
    count_latin_words,
    is_technical_worldbook_entry,
)
from rc_pipeline.schemas import (
    DialogueExample,
    NormalizedRoleDoc,
    QuarantineRecord,
    WorldbookItem,
)
from rc_pipeline.triage.card_classifier import llm_refine_triage, triage_discord_card

from rolecraft_knowledge.cards import MAX_FILE, MAX_PNG, card_data, decode_png


def load_card_file(path: Path) -> tuple[str, dict[str, Any] | None]:
    ext = path.suffix.lower()
    if path.stat().st_size > (MAX_PNG if ext in (".png",".charx") else MAX_FILE):
        return "none", None
    if ext == ".png":
        try:
            kind, card = decode_png(path.read_bytes())
            if card_data(card):
                return kind,card
            return "none", None
        except ValueError:
            return "none",None
    if ext == ".json":
        try:
            obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if card_data(obj):
                return "json", obj
        except Exception:
            pass
        return "none", None
    if ext == ".charx":
        try:
            with zipfile.ZipFile(path) as zf:
                if "card.json" in zf.namelist() and zf.getinfo("card.json").file_size<=MAX_FILE:
                    obj = json.loads(zf.read("card.json").decode("utf-8", errors="replace"))
                    if card_data(obj):
                        return "charx", obj
        except Exception:
            pass
        return "none", None
    return "none", None


def _parse_mes_examples(raw_mes_example: str) -> list[DialogueExample]:
    cleaned = clean_discord_markup(raw_mes_example)
    if not cleaned:
        return []
    blocks = re.split(r"(?i)<START>", cleaned)
    results: list[DialogueExample] = []
    for blk in blocks:
        b = blk.strip()
        if len(b) < 20:
            continue
        user_lines: list[str] = []
        role_lines: list[str] = []
        for ln in b.splitlines():
            s = ln.strip()
            if not s:
                continue
            if re.match(r"^(?:玩家|user|主控)\s*[：:]", s, re.I):
                user_lines.append(re.sub(r"^(?:玩家|user|主控)\s*[：:]\s*", "", s, flags=re.I))
            else:
                role_lines.append(re.sub(r"^(?:角色|char)\s*[：:]\s*", "", s, flags=re.I))
        role_txt = "\n".join(role_lines).strip()
        if role_txt:
            results.append(DialogueExample(scene="", user="\n".join(user_lines).strip(), role=role_txt))
    return results


def _load_origin_sidecar(card_path: Path) -> dict[str, Any]:
    sidecar = card_path.with_name(card_path.name + ".origin.json")
    if not sidecar.exists():
        return {}
    try:
        obj = json.loads(sidecar.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def parse_discord_cards_dir(
    cards_dir: Path,
    enable_llm_review: bool = False,
    llm_config: dict[str, str] | None = None,
) -> tuple[list[NormalizedRoleDoc], list[QuarantineRecord]]:
    docs: list[NormalizedRoleDoc] = []
    quarantined: list[QuarantineRecord] = []

    candidates = [
        p
        for p in sorted(cards_dir.iterdir())
        if p.is_file()
        and p.suffix.lower() in {".png", ".json", ".charx"}
        and not p.name.endswith(".origin.json")
    ]

    for path in candidates:
        chunk_key, obj = load_card_file(path)
        if obj is None:
            quarantined.append(
                QuarantineRecord(
                    source_kind="discord_card",
                    source_file=path.name,
                    name=path.stem,
                    reason_code="parse_failed",
                    reason="未解析出有效的 V2/V3 角色卡数据",
                )
            )
            continue

        data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
        name = str(data.get("name") or path.stem).strip()
        raw_desc = str(data.get("description") or "")
        raw_personality = str(data.get("personality") or "")
        raw_scenario = str(data.get("scenario") or "")
        raw_first_mes = str(data.get("first_mes") or "")
        raw_mes_example = str(data.get("mes_example") or "")
        raw_creator_notes = str(data.get("creator_notes") or "")
        raw_post_hist = str(data.get("post_history_instructions") or "")
        alt_greetings = data.get("alternate_greetings") if isinstance(data.get("alternate_greetings"), list) else []
        tags = [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()]

        # 提取世界书原始条目
        cbook = data.get("character_book")
        raw_entries: list[dict[str, Any]] = []
        if isinstance(cbook, dict):
            ent = cbook.get("entries")
            if isinstance(ent, list):
                raw_entries = [e for e in ent if isinstance(e, dict)]
            elif isinstance(ent, dict):
                raw_entries = [e for e in ent.values() if isinstance(e, dict)]

        exts = data.get("extensions") if isinstance(data.get("extensions"), dict) else {}
        regex_scripts = exts.get("regex_scripts") if isinstance(exts.get("regex_scripts"), list) else []
        th_scripts = exts.get("TavernHelper_scripts") if isinstance(exts.get("TavernHelper_scripts"), list) else []

        # 清洗所有叙事正文
        clean_desc = clean_discord_markup(raw_desc)
        clean_personality = clean_discord_markup(raw_personality)
        clean_scenario = clean_discord_markup(raw_scenario)
        clean_first_mes = clean_discord_markup(raw_first_mes)
        clean_alts = [clean_discord_markup(str(g)) for g in alt_greetings if clean_discord_markup(str(g))]
        clean_notes = clean_discord_markup(raw_creator_notes)

        # 过滤纯状态栏/MVU/脚本世界书，保留叙事与规则世界书
        wb_items: list[WorldbookItem] = []
        raw_wb_len = 0
        for e in raw_entries:
            content = str(e.get("content") or "")
            raw_wb_len += len(content)
            title = str(e.get("comment") or e.get("name") or "").strip()
            keys = [str(k).strip() for k in (e.get("keys") or []) if str(k).strip()]
            if not title and keys:
                title = ",".join(keys[:3])
            if e.get("enabled") is False:
                continue
            if is_technical_worldbook_entry(title, content):
                continue
            cleaned_c = clean_discord_markup(content)
            if len(cleaned_c) < 25:
                continue
            trig = "常驻" if e.get("constant") else "关键词"
            wb_items.append(
                WorldbookItem(
                    title=title or "世界书条目",
                    content=cleaned_c,
                    trigger_type=trig,
                    keys=keys[:8],
                    priority=int(e.get("insertion_order") or e.get("priority") or 100),
                    enabled=True,
                )
            )

        all_raw_len = len(raw_desc) + len(raw_personality) + len(raw_scenario) + len(raw_first_mes) + raw_wb_len
        all_clean_text = "\n".join([clean_desc, clean_personality, clean_scenario, clean_first_mes] + [w.content for w in wb_items])
        clean_cjk = count_cjk(all_clean_text)
        clean_latin = count_latin_words(all_clean_text)
        clean_ratio = round(len(all_clean_text) / max(all_raw_len, 1), 3)

        origin_meta = _load_origin_sidecar(path)
        triage = triage_discord_card(
            filename=path.name,
            name=name,
            tags=tags,
            clean_desc=clean_desc,
            clean_first_mes=clean_first_mes,
            clean_notes=clean_notes,
            wb_items=wb_items,
            raw_entry_count=len(raw_entries),
            clean_cjk=clean_cjk,
            clean_latin=clean_latin,
            clean_ratio=clean_ratio,
            has_th_scripts=len(th_scripts) > 0,
            has_regex_scripts=len(regex_scripts) > 0,
        )

        # 可选：对边界模糊卡片调用轻量模型二次定性复核
        if enable_llm_review and triage.get("needs_llm_review") and llm_config:
            triage = llm_refine_triage(
                triage=triage,
                name=name,
                tags=tags,
                desc_preview=clean_desc[:600],
                opening_preview=clean_first_mes[:350],
                wb_titles=[w.title for w in wb_items[:30]],
                llm_config=llm_config,
            )

        card_type = triage["card_type"]
        if card_type in ("simulator_system", "english_card", "low_narrative"):
            quarantined.append(
                QuarantineRecord(
                    source_kind="discord_card",
                    source_file=path.name,
                    name=name,
                    reason_code=card_type,
                    reason="；".join(triage.get("reasons") or [card_type]),
                    stats={
                        "clean_cjk": clean_cjk,
                        "clean_ratio": clean_ratio,
                        "wb_kept": len(wb_items),
                        "wb_raw": len(raw_entries),
                    },
                )
            )
            continue

        # 组装标准 NormalizedRoleDoc
        openings: list[str] = []
        if clean_first_mes:
            openings.append(clean_first_mes)
        for g in clean_alts[:6]:
            if g not in openings:
                openings.append(g)

        examples = _parse_mes_examples(raw_mes_example)
        traits = [
            s.strip().lstrip("-•*· ")
            for s in re.split(r"[\n,，、]", clean_personality)
            if 2 <= len(s.strip().lstrip("-•*· ")) <= 40
        ][:12]

        # 质量先验：叙事干净、有世界书、有开场和对话示例的卡评分更高
        q_score = 0.70
        if clean_ratio >= 0.75:
            q_score += 0.08
        if 3 <= len(wb_items) <= 60:
            q_score += 0.07
        if openings:
            q_score += 0.05
        if examples:
            q_score += 0.05
        q_score = round(min(0.95, q_score), 2)

        digest = hashlib.sha256(f"discord:{path.name}:{name}".encode("utf-8")).hexdigest()[:16]
        docs.append(
            NormalizedRoleDoc(
                doc_uid=f"discord_{digest}",
                source_kind="discord_card",
                source_file=path.name,
                card_type=card_type,
                name=name,
                gender="",
                blurb=clean_scenario[:200] if clean_scenario else clean_desc[:160],
                premise=clean_desc,
                user_persona="",
                persona_contrast="",
                traits=traits,
                genre_tags=tags[:12],
                motivation="",
                relation=clean_scenario,
                facts=[],
                world_background=clean_scenario if card_type == "world_narrative" else "",
                voice_guide=clean_discord_markup(raw_post_hist)[:600] if raw_post_hist else "",
                stages=[],
                openings=openings,
                examples=examples,
                worldbook=wb_items,
                notes=clean_notes[:1200],
                quality_score=q_score,
                raw_stats={
                    "chunk_key": chunk_key,
                    "spec": str(obj.get("spec") or ""),
                    "clean_cjk": clean_cjk,
                    "clean_ratio": clean_ratio,
                    "wb_raw": len(raw_entries),
                    "wb_kept": len(wb_items),
                    "has_regex": len(regex_scripts) > 0,
                    "has_th_scripts": len(th_scripts) > 0,
                },
                triage=triage,
                origin_meta=origin_meta,
            )
        )

    return docs, quarantined
