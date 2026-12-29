from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_ROLECRAFT_SERVER = Path(
    os.environ.get("ROLECRAFT_SERVER_DIR")
    or Path(__file__).resolve().parents[4] / "rolecraft-ai" / "server"
)


def _render_doc_body(doc: dict[str, Any]) -> str:
    sections: list[str] = []
    if doc.get("blurb"):
        sections.append(f"简介：{doc['blurb']}")
    if doc.get("premise"):
        sections.append(f"身份与处境：\n{doc['premise']}")
    if doc.get("persona_contrast"):
        sections.append(f"性格反差：\n{doc['persona_contrast']}")
    elif doc.get("traits"):
        sections.append("性格特点：" + "、".join(doc["traits"]))
    if doc.get("motivation"):
        sections.append(f"动机与矛盾：\n{doc['motivation']}")
    if doc.get("relation"):
        sections.append(f"玩家关系：\n{doc['relation']}")
    if doc.get("voice_guide"):
        sections.append(f"语言风格：\n{doc['voice_guide']}")
    if doc.get("openings"):
        sections.append(f"开场白：\n{doc['openings'][0]}")
    return "\n\n".join(sections).strip() or str(doc.get("name") or "未命名")


def import_doc_via_local_rolecraft(
    doc: dict[str, Any],
    chunks: list[dict[str, Any]],
    username: str,
    rolecraft_server_dir: Path = DEFAULT_ROLECRAFT_SERVER,
) -> dict[str, Any]:
    """调用本机 RoleCraft-AI 服务端自身的 persist_structured_source 落库并建全文/向量索引。"""
    venv_python = rolecraft_server_dir / ".venv" / "Scripts" / "python.exe"
    if not venv_python.exists():
        raise FileNotFoundError(f"未找到 RoleCraft-AI Python 环境：{venv_python}")

    payload = {
        "username": username,
        "name": doc["name"],
        "source_kind": doc["source_kind"],
        "license": "结构化人设库" if doc["source_kind"] == "verified_companion" else "社区参考学习",
        "doc_uid": doc["doc_uid"],
        "meta": {
            "card_type": doc.get("card_type"),
            "gender": doc.get("gender"),
            "genre_tags": doc.get("genre_tags") or [],
            "quality_score": doc.get("quality_score", 0.75),
            "source_file": doc.get("source_file"),
            "raw_stats": doc.get("raw_stats") or {},
            "triage": doc.get("triage") or {},
        },
        "body": _render_doc_body(doc),
        "chunks": [
            {
                "seq": c["seq"],
                "category": c["category"],
                "categories": c["categories"],
                "text": c["text"],
                "meta": c.get("meta") or {},
            }
            for c in chunks
        ],
    }

    bridge_code = r"""
import json, sys
from sqlalchemy import select
from app.infrastructure.database import open_session
from app.models.tables import users
from app.domain.knowledge.archives import persist_structured_source

payload = json.loads(sys.stdin.read())
with open_session() as db:
    user = db.execute(select(users).where(users.c.username == payload["username"])).one_or_none()
    if not user:
        print(json.dumps({"error": f"账号不存在: {payload['username']}"}, ensure_ascii=False))
        sys.exit(2)
    res = persist_structured_source(
        db,
        user.id,
        name=payload["name"],
        body=payload["body"],
        chunks=payload["chunks"],
        source_kind=payload["source_kind"],
        license_name=payload["license"],
        meta=payload["meta"],
        doc_uid=payload["doc_uid"],
    )
    db.commit()
    print(json.dumps({"ok": True, "username": user.username, "owner_id": user.id, **res}, ensure_ascii=False))
"""
    proc = subprocess.run(
        [str(venv_python), "-c", bridge_code],
        cwd=str(rolecraft_server_dir),
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"导入失败(code={proc.returncode}): {proc.stdout}\n{proc.stderr}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    return json.loads(lines[-1]) if lines else {"raw_stdout": proc.stdout}
