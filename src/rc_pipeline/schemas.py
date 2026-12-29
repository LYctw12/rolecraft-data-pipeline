from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# 与 RoleCraft-AI server/app/rag/chunking.py 完全对齐的 11 维业务分类
from rolecraft_knowledge.slots import DIMENSION_META as DIMENSION_META

@dataclass
class WorldbookItem:
    title: str
    content: str
    trigger_type: str = "关键词"  # 常驻 / 关键词 / 显式事件
    keys: list[str] = field(default_factory=list)
    priority: int = 100
    enabled: bool = True


@dataclass
class DialogueExample:
    scene: str = ""
    user: str = ""
    role: str = ""


@dataclass
class StructuredChunk:
    chunk_uid: str
    doc_uid: str
    source_name: str
    source_kind: str  # verified_companion / discord_card
    seq: int
    category: str
    categories: list[str]
    text: str
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NormalizedRoleDoc:
    doc_uid: str
    source_kind: str  # verified_companion / discord_card
    source_file: str
    card_type: str  # single / multi / world_narrative
    name: str
    gender: str = ""
    blurb: str = ""
    premise: str = ""
    user_persona: str = ""
    persona_contrast: str = ""
    traits: list[str] = field(default_factory=list)
    genre_tags: list[str] = field(default_factory=list)
    motivation: str = ""
    relation: str = ""
    facts: list[str] = field(default_factory=list)
    world_background: str = ""
    voice_guide: str = ""
    stages: list[str] = field(default_factory=list)
    openings: list[str] = field(default_factory=list)
    examples: list[DialogueExample] = field(default_factory=list)
    worldbook: list[WorldbookItem] = field(default_factory=list)
    notes: str = ""
    quality_score: float = 0.75
    raw_stats: dict[str, Any] = field(default_factory=dict)
    triage: dict[str, Any] = field(default_factory=dict)
    origin_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class QuarantineRecord:
    source_kind: str
    source_file: str
    name: str
    reason_code: str
    reason: str
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
