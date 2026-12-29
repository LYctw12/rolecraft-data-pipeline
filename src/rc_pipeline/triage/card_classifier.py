from __future__ import annotations

import json
import re
import urllib.request
from typing import Any

from rc_pipeline.schemas import WorldbookItem

# 强系统/模拟器/工具词（命中名称即极高概率非单人叙事卡）
_STRONG_SIM_NAME_KW = (
    "模拟器", "系统", "轮回空间", "无限流", "跑团", "规则怪谈", "沙盒",
    "gamehelper", "gm", "天道", "主神", "经营", "养成系统", "生存游戏",
    "剧本杀", "攻略系统", "文字游戏", "聊天室", "q群", "群聊", "论坛",
    "贴吧", "微博", "朋友圈", "二游角色模拟", "test_ver",
)

# 强世界观/非单人名特征词（命中名称时进入世界卡/模拟器判别）
_WORLD_TITLE_KW = (
    "风云", "帝国", "王朝", "大陆", "学院", "世界", "怪谈社", "拜占庭",
    "异世界", "修仙", "江湖", "大唐", "三国", "战国", "末世", "末日",
    "一拳超人", "rezero", "从零开始",
)

# 强多人/群像名特征词（只查标题与标签，避免单人简介提一句“家族/兄弟”误判）
_MULTI_TITLE_OR_TAG_KW = (
    "多人", "群像", "合集", "合租", "多男主", "多女主", "全员", "全角色",
    "双男主", "双女主", "四人行", "三人行", "后宫", "男团", "女团", "室友合集",
)


def triage_discord_card(
    filename: str,
    name: str,
    tags: list[str],
    clean_desc: str,
    clean_first_mes: str,
    clean_notes: str,
    wb_items: list[WorldbookItem],
    raw_entry_count: int,
    clean_cjk: int,
    clean_latin: int,
    clean_ratio: float,
    has_th_scripts: bool,
    has_regex_scripts: bool,
) -> dict[str, Any]:
    """高精度本地多特征分诊器，对边界模糊项显式标记 needs_llm_review=True。"""
    reasons: list[str] = []
    title_low = f"{name} {filename}".lower()
    tags_low = " ".join(tags).lower()

    # 1. 外语卡检测
    if clean_cjk < 150 and clean_latin >= 80:
        return {
            "card_type": "english_card",
            "confidence": 0.96,
            "needs_llm_review": False,
            "reasons": [f"中文字符仅 {clean_cjk}，英文词 {clean_latin}，判定为外语卡"],
        }

    # 2. 极低叙事 / 脚本壳子卡检测
    if clean_cjk < 250 or (clean_ratio < 0.30 and clean_cjk < 1500):
        return {
            "card_type": "low_narrative",
            "confidence": 0.94,
            "needs_llm_review": False,
            "reasons": [f"清洗后有效中文仅 {clean_cjk} 字，叙事净度 {clean_ratio}"],
        }

    # 统计世界书结构特征
    wb_titles = [w.title for w in wb_items]
    rule_wb = sum(
        1
        for t in wb_titles
        if any(k in t for k in ("规则", "系统", "判定", "检定", "地图", "势力", "阵营", "商店", "数值", "世界观", "机制", "事件表"))
    )
    char_wb = sum(
        1
        for t in wb_titles
        if any(k in t for k in ("人物", "角色", "NPC", "男主", "女主", "档案"))
    )
    # 独立人物分段标题（正文里出现 >= 2 个明确分人物段落）
    multi_headings = len(
        re.findall(
            r"(?:^|\n)\s*(?:#{1,3}\s*|【)(?:角色|人物|男主|女主|攻略对象)\s*[一二三四五六七八九十\dA-Za-z：:]+",
            clean_desc,
        )
    )

    # 3. 强模拟器/系统工具卡
    if any(k in title_low for k in _STRONG_SIM_NAME_KW):
        reasons.append("标题含明确模拟器/系统/工具词")
        # 即使带很多叙事文本，明确标为模拟器/系统/Q群/工具的卡也归入 simulator_system
        return {
            "card_type": "simulator_system",
            "confidence": 0.92,
            "needs_llm_review": False,
            "reasons": reasons,
        }

    # 4. 代码噪音极高且带大量规则条目的隐性模拟器
    if clean_ratio < 0.42 and (has_th_scripts or rule_wb >= 4) and len(clean_desc) < 1200:
        return {
            "card_type": "simulator_system",
            "confidence": 0.86,
            "needs_llm_review": True,
            "reasons": [f"低叙事净度({clean_ratio})且含脚本/规则条目({rule_wb})"],
        }

    # 5. 多人/群像卡（仅看标题、标签与明确多角色分段，不因正文泛词误判）
    multi_title_hit = any(k in title_low or k in tags_low for k in _MULTI_TITLE_OR_TAG_KW)
    if multi_title_hit or multi_headings >= 2 or (char_wb >= 4 and len(clean_desc) < 1500):
        if multi_title_hit:
            reasons.append("标题或标签明确标注多人/群像/合集")
        if multi_headings >= 2:
            reasons.append(f"正文含 {multi_headings} 个分角色标题")
        if char_wb >= 4:
            reasons.append(f"世界书含 {char_wb} 条独立人物档案")
        conf = 0.90 if (multi_title_hit or multi_headings >= 2) else 0.72
        return {
            "card_type": "multi",
            "confidence": conf,
            "needs_llm_review": conf < 0.85,
            "reasons": reasons,
        }

    # 6. 叙事型世界卡（大世界观/同人世界书，但并非纯数值工具）
    world_title_hit = any(k in title_low for k in _WORLD_TITLE_KW)
    huge_worldbook = len(wb_items) >= 40 and (rule_wb >= 4 or clean_cjk >= 45000)
    if world_title_hit or huge_worldbook:
        if world_title_hit:
            reasons.append("标题指向宏观世界观/同人作品")
        if huge_worldbook:
            reasons.append(f"超大型世界书({len(wb_items)}条，清洗后{clean_cjk}字)")
        conf = 0.85 if world_title_hit and huge_worldbook else 0.72
        return {
            "card_type": "world_narrative",
            "confidence": conf,
            "needs_llm_review": conf < 0.85,
            "reasons": reasons,
        }

    # 7. 单人卡（检查是否为看起来像单人名但带超大世界书的边界卡）
    is_borderline = len(wb_items) >= 25 or (len(name) >= 10 and "的" in name)
    reasons.append("结构与正文聚焦单一角色主体")
    if is_borderline:
        reasons.append(f"边界提示：世界书 {len(wb_items)} 条，建议可选二次复核")
    return {
        "card_type": "single",
        "confidence": 0.74 if is_borderline else 0.91,
        "needs_llm_review": is_borderline,
        "reasons": reasons,
    }


def llm_refine_triage(
    triage: dict[str, Any],
    name: str,
    tags: list[str],
    desc_preview: str,
    opening_preview: str,
    wb_titles: list[str],
    llm_config: dict[str, str],
) -> dict[str, Any]:
    """可选：调用 OpenAI 兼容小模型对边界模糊卡片做低成本 JSON 二次定性。"""
    base_url = (llm_config.get("base_url") or "").rstrip("/")
    api_key = llm_config.get("api_key") or ""
    model = llm_config.get("model") or ""
    if not (base_url and api_key and model):
        return triage

    prompt = (
        "请判断这张 SillyTavern 角色卡的叙事类型，只返回 JSON："
        '{"card_type":"single|multi|world_narrative|simulator_system","reason":"一句话理由"}\n'
        f"卡名：{name}\n标签：{','.join(tags[:10])}\n"
        f"世界书目录：{','.join(wb_titles[:25])}\n"
        f"人设前段：{desc_preview[:500]}\n开场前段：{opening_preview[:250]}"
    )
    body = json.dumps(
        {
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": "你是角色卡分类器，只输出合法 JSON 对象。"},
                {"role": "user", "content": prompt},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = payload["choices"][0]["message"]["content"]
        m = re.search(r"\{[\s\S]*\}", content)
        if m:
            parsed = json.loads(m.group(0))
            ct = parsed.get("card_type")
            if ct in {"single", "multi", "world_narrative", "simulator_system"}:
                return {
                    "card_type": ct,
                    "confidence": 0.95,
                    "needs_llm_review": False,
                    "llm_reviewed": True,
                    "reasons": [f"LLM二次复核：{parsed.get('reason', '')}"],
                }
    except Exception as exc:
        return {**triage, "llm_review_error": str(exc)[:120]}
    return triage
