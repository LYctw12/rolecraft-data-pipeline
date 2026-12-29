from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from rc_pipeline.chunkers.slot_chunker import build_chunks_for_doc
from rc_pipeline.collectors.discord_collector import (
    DEFAULT_INCOMING_ROOT,
    auth_status,
    collect_new_cards,
    login_discord,
    save_ody_token,
)
from rc_pipeline.exporters.local_importer import import_doc_via_local_rolecraft
from rc_pipeline.exporters.rolecraft_client import push_jsonl_to_rolecraft
from rc_pipeline.parsers.companion_sql_parser import parse_companion_sql_file
from rc_pipeline.parsers.png_charx_parser import parse_discord_cards_dir
from rc_pipeline.schemas import NormalizedRoleDoc, QuarantineRecord, StructuredChunk

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def run_all(
    companion_sql: Path | None,
    discord_dir: Path | None,
    enable_llm_review: bool = False,
    filter_nsfw: bool = True,
) -> dict[str, Any]:
    companion_docs: list[NormalizedRoleDoc] = []
    discord_docs: list[NormalizedRoleDoc] = []
    quarantined: list[QuarantineRecord] = []

    if companion_sql and companion_sql.exists():
        c_docs, c_q = parse_companion_sql_file(
            companion_sql, only_active_state=True, exclude_multi_role=True
        )
        companion_docs.extend(c_docs)
        quarantined.extend(c_q)

    llm_cfg = {
        "base_url": os.getenv("LLM_BASE_URL", ""),
        "api_key": os.getenv("LLM_API_KEY", ""),
        "model": os.getenv("LLM_MODEL", ""),
    }
    if discord_dir and discord_dir.exists():
        d_docs, d_q = parse_discord_cards_dir(
            discord_dir,
            enable_llm_review=enable_llm_review,
            llm_config=llm_cfg if enable_llm_review else None,
        )
        discord_docs.extend(d_docs)
        quarantined.extend(d_q)

    all_docs = companion_docs + discord_docs
    all_chunks: list[StructuredChunk] = []
    nsfw_stats: dict[str, Any] = {"total": 0, "by_source": {}, "by_doc": {}}
    for doc in all_docs:
        all_chunks.extend(
            build_chunks_for_doc(doc, filter_nsfw=filter_nsfw, nsfw_stats=nsfw_stats)
        )

    _write_jsonl(
        DATA_DIR / "normalized" / "companion_docs.jsonl",
        [d.to_dict() for d in companion_docs],
    )
    _write_jsonl(
        DATA_DIR / "normalized" / "discord_docs.jsonl",
        [d.to_dict() for d in discord_docs],
    )
    _write_jsonl(
        DATA_DIR / "chunks" / "all_chunks.jsonl", [c.to_dict() for c in all_chunks]
    )
    _write_jsonl(
        DATA_DIR / "quarantine" / "quarantined.jsonl",
        [q.to_dict() for q in quarantined],
    )

    borderline = [
        {
            "name": d.name,
            "file": d.source_file,
            "card_type": d.card_type,
            "confidence": d.triage.get("confidence"),
            "reasons": d.triage.get("reasons"),
        }
        for d in discord_docs
        if d.triage.get("needs_llm_review")
    ]

    top_nsfw_docs = sorted(
        nsfw_stats["by_doc"].items(), key=lambda pair: pair[1], reverse=True
    )[:15]
    report = {
        "companion_accepted": len(companion_docs),
        "discord_accepted": len(discord_docs),
        "total_accepted_docs": len(all_docs),
        "total_quarantined": len(quarantined),
        "total_chunks": len(all_chunks),
        "nsfw_filter_enabled": filter_nsfw,
        "nsfw_chunks_filtered": nsfw_stats["total"],
        "nsfw_filtered_by_source": nsfw_stats["by_source"],
        "nsfw_filtered_top_docs": [
            {"name": name, "filtered_chunks": cnt} for name, cnt in top_nsfw_docs
        ],
        "accepted_by_card_type": dict(
            Counter(f"{d.source_kind}:{d.card_type}" for d in all_docs)
        ),
        "quarantined_by_reason": dict(
            Counter(f"{q.source_kind}:{q.reason_code}" for q in quarantined)
        ),
        "chunks_by_category": dict(Counter(c.category for c in all_chunks)),
        "discord_needs_llm_review_count": len(borderline),
        "discord_needs_llm_review_sample": borderline[:20],
    }
    report_path = DATA_DIR / "reports" / "ingest_report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="RoleCraft 多源角色数据清洗与入库流水线"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run-all", help="执行双源清洗、分诊与 11 维切片")
    p_run.add_argument(
        "--companion-sql", default=os.getenv("COMPANION_SQL_PATH", "")
    )
    p_run.add_argument(
        "--discord-dir",
        default=os.getenv(
            "DISCORD_CARDS_DIR",
            str(DEFAULT_INCOMING_ROOT / "cards"),
        ),
    )
    p_run.add_argument("--enable-llm-review", action="store_true")
    p_run.add_argument(
        "--allow-nsfw",
        action="store_true",
        help="关闭默认的 NSFW 敏感切片过滤（默认开启过滤）",
    )

    p_push = sub.add_parser("push", help="推送清洗后的档案与切片到 RoleCraft-AI")
    p_push.add_argument(
        "--base-url", default=os.getenv("ROLECRAFT_BASE_URL", "http://127.0.0.1:8000")
    )
    p_push.add_argument("--username", default=os.getenv("ROLECRAFT_USERNAME", ""))
    p_push.add_argument("--password", default=os.getenv("ROLECRAFT_PASSWORD", ""))
    p_push.add_argument(
        "--dry-run", action="store_true", help="仅生成 release 目录，不连接数据库"
    )
    p_push.add_argument(
        "--enrich", action="store_true", help="从原文抽取缺失维度并转人工审核"
    )
    p_push.add_argument(
        "--local-model", default="", help="可选本机 Ollama 模型，仅配合 --enrich"
    )
    p_push.add_argument("--limit", type=int, default=0)

    p_collect = sub.add_parser(
        "collect",
        help="使用本项目独立下载器拉取新卡，可选直接清洗切片并导入 RoleCraft-AI",
    )
    p_collect.add_argument("--incoming-root", default=str(DEFAULT_INCOMING_ROOT))
    p_collect.add_argument("--channel", default="女性向")
    p_collect.add_argument("--limit", type=int, default=1)
    p_collect.add_argument("--headed", action="store_true", help="使用有头浏览器窗口运行")
    p_collect.add_argument(
        "--import-user",
        default="",
        help="指定 RoleCraft-AI 本机账号名，直接清洗切片并导入新卡",
    )
    p_collect.add_argument("--allow-nsfw", action="store_true")

    p_login = sub.add_parser("login-discord", help="打开浏览器登录 Discord 并保存会话到本项目 data/incoming/state")
    p_login.add_argument("--incoming-root", default=str(DEFAULT_INCOMING_ROOT))

    p_tok = sub.add_parser("set-ody-token", help="写入类脑索引 Token 到本项目 data/incoming/state")
    p_tok.add_argument("token", help="类脑索引站 auth_token")
    p_tok.add_argument("--incoming-root", default=str(DEFAULT_INCOMING_ROOT))

    p_auth = sub.add_parser("auth-status", help="查看本项目独立的登录态、Token 与本地卡池状态")
    p_auth.add_argument("--incoming-root", default=str(DEFAULT_INCOMING_ROOT))

    args = parser.parse_args()
    if args.cmd == "run-all":
        report = run_all(
            companion_sql=Path(args.companion_sql) if args.companion_sql else None,
            discord_dir=Path(args.discord_dir) if args.discord_dir else None,
            enable_llm_review=args.enable_llm_review,
            filter_nsfw=not args.allow_nsfw,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.cmd == "push":
        if args.local_model and not args.enrich:
            parser.error("--local-model 必须搭配 --enrich")
        if args.limit < 0:
            parser.error("--limit 不可为负数")
        res = push_jsonl_to_rolecraft(
            normalized_files=[
                DATA_DIR / "normalized" / "companion_docs.jsonl",
                DATA_DIR / "normalized" / "discord_docs.jsonl",
            ],
            chunks_file=DATA_DIR / "chunks" / "all_chunks.jsonl",
            base_url=args.base_url,
            username=args.username,
            password=args.password,
            state_file=DATA_DIR / "state" / "pushed_state.json",
            limit=args.limit,
            dry_run=args.dry_run,
            enrich=args.enrich,
            model=args.local_model,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "login-discord":
        rc = login_discord(incoming_root=Path(args.incoming_root))
        raise SystemExit(rc)
    elif args.cmd == "set-ody-token":
        saved = save_ody_token(args.token, incoming_root=Path(args.incoming_root))
        print(json.dumps({"saved": str(saved), "ok": True}, ensure_ascii=False, indent=2))
    elif args.cmd == "auth-status":
        print(json.dumps(auth_status(incoming_root=Path(args.incoming_root)), ensure_ascii=False, indent=2))
    elif args.cmd == "collect":
        import shutil
        import tempfile

        c_res = collect_new_cards(
            incoming_root=Path(args.incoming_root),
            channel=args.channel,
            limit=args.limit,
            headless=not args.headed,
        )
        output: dict[str, Any] = {"collect": c_res, "imported": [], "quarantined": []}
        if c_res["added_files"] and args.import_user:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                for fp in c_res["added_files"]:
                    src = Path(fp)
                    shutil.copy2(src, tmp_dir / src.name)
                    sidecar = src.with_name(src.name + ".origin.json")
                    if sidecar.exists():
                        shutil.copy2(sidecar, tmp_dir / sidecar.name)
                docs, quar = parse_discord_cards_dir(tmp_dir)
                output["quarantined"] = [q.to_dict() for q in quar]
                for doc in docs:
                    nsfw_stats: dict[str, Any] = {"total": 0}
                    chunks = build_chunks_for_doc(
                        doc, filter_nsfw=not args.allow_nsfw, nsfw_stats=nsfw_stats
                    )
                    if not chunks:
                        output["quarantined"].append(
                            {"name": doc.name, "reason": "过滤 NSFW 后无有效切片"}
                        )
                        continue
                    imp = import_doc_via_local_rolecraft(
                        doc.to_dict(),
                        [c.to_dict() for c in chunks],
                        username=args.import_user,
                    )
                    output["imported"].append(
                        {
                            "name": doc.name,
                            "card_type": doc.card_type,
                            "nsfw_filtered": nsfw_stats["total"],
                            "import_result": imp,
                        }
                    )
        print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
