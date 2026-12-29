#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""类脑索引（Odysseia）搜帖建清单；直链仅作可选，默认多数标 needs_protect。

真卡多数需 Discord /下载 保护流程。本脚本：
  - 搜帖写 manifests/ody_manifest.jsonl
  - 跳过头像/embed/预览 URL
  - 若尝试直链：下载后用 card_verify 验 chara/ccv3，非卡丢进 cards/_rejected/
  - 无验真卡 → needs_protect=true

用法：
  python ody_index_download.py --channel 女性向 --limit 30
  python ody_index_download.py --manifest-only --channel 女性向 --limit 30
  python ody_index_download.py --try-direct   # 额外尝试直链（仍会验证）
"""

from __future__ import annotations

import safety_guard as safety
from forum_candidates import candidate_priority, skip_candidate_reason
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from card_verify import (
    ALLOWED_EXT,
    SKIP_EXT,
    clean_cards_dir,
    guess_ext,
    is_rejected_url,
    looks_like_thumbnail_only,
    reject_path,
    verify_bytes,
)

_original_urlopen = urllib.request.urlopen

def _checked_urlopen(req, *args, **kwargs):
    safety.ensure_unlocked()
    url = req.full_url if hasattr(req, 'full_url') else str(req)
    service = url.startswith(DEFAULT_API.rstrip('/') + '/')
    try:
        response = _original_urlopen(req, *args, **kwargs)
    except urllib.error.HTTPError as exc:
        safety.check_http(exc.code, url, service=service, headers=getattr(exc, 'headers', None))
        raise
    safety.check_http(response.status, response.geturl(), service=service, headers=getattr(response, 'headers', None))
    if service and re.search(r'/(?:login|verify|captcha)(?:[/?#]|$)', response.geturl(), re.I):
        safety.trip('service_login_or_verification', response.geturl())
    return response

# This module owns its urllib requests; no global patching of other modules.
def urlopen_checked(req, *args, **kwargs):
    return _checked_urlopen(req, *args, **kwargs)

ROOT = Path(os.environ.get("RC_INCOMING_ROOT") or Path(__file__).resolve().parents[4] / "data" / "incoming")
CARDS = ROOT / "cards"
STATE = ROOT / "state"
LOGS = ROOT / "logs"
MANIFESTS = ROOT / "manifests"
REJECTED = CARDS / "_rejected"
DEFAULT_TOKEN_FILE = STATE / "ody_auth_token.txt"
DEFAULT_DEDUP = STATE / "ody_sha256.json"
DEFAULT_MANIFEST = MANIFESTS / "ody_manifest.jsonl"
DEFAULT_API = "https://forum.shimmerday.top/v1"
REFERER = "https://odysseia-forum-webpage.pages.dev/"

KNOWN_CHANNELS = {
    "女性向": "1374488912143061114",
    "男性向": "1374481342825238821",
    "全性向": "1374491326308946071",
    "纯文字SFW": "1470396757081985189",
    "纯文字NSFW女性向": "1478601323007184977",
    "纯文字NSFW男性向": "1478601254312874024",
}


def ensure_dirs() -> None:
    for p in (CARDS, STATE, LOGS, MANIFESTS, REJECTED):
        p.mkdir(parents=True, exist_ok=True)


def load_token(cli_token: str | None, token_file: Path) -> str | None:
    if cli_token:
        return cli_token.strip()
    env = os.environ.get("ODY_AUTH_TOKEN", "").strip()
    if env:
        return env
    if token_file.exists():
        t = token_file.read_text(encoding="utf-8").strip()
        return t or None
    return None


def truncate_token(t: str | None) -> str:
    if not t:
        return "(missing)"
    if len(t) <= 12:
        return t[:4] + "…"
    return t[:6] + "…" + t[-4:]


def json_with_snowflake(text: str) -> Any:
    fixed = re.sub(
        r'"(id|guild_id|channel_id|tag_id|thread_id|author_id|category_id|[A-Za-z_][A-Za-z0-9_]*_id)"\s*:\s*(\d{16,})',
        r'"\1":"\2"',
        text,
    )
    return json.loads(fixed)


def api_request(
    base: str,
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
    timeout: float = 45.0,
) -> tuple[int, Any]:
    url = base.rstrip("/") + path
    data = None
    headers = {
        "User-Agent": "role-card-agent-incoming/ody-index (Mozilla-compatible)",
        "Accept": "application/json",
        "Referer": REFERER,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    safety.ensure_unlocked()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen_checked(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if raw.lstrip().startswith('<'):
                title = re.search(r'<title[^>]*>(.*?)</title>', raw, re.I | re.S)
                text = title[1] if title else raw[:200]
                if re.search(r'captcha|verification|just a moment|verify|验证|驗證', text, re.I):
                    safety.trip('service_verification', url + ' ' + text)
            payload = json_with_snowflake(raw) if raw.strip() else {}
            safety.check_service_payload(payload, url)
            return resp.status, payload
    except urllib.error.HTTPError as e:
        safety.check_http(e.code, url, service=True, headers=getattr(e, 'headers', None))
        raw = e.read().decode("utf-8", errors="replace")
        try:
            payload = json_with_snowflake(raw) if raw.strip() else {"detail": raw}
        except Exception:
            payload = {"detail": raw}
        return e.code, payload


def resolve_channel_ids(raw: list[str]) -> list[str]:
    out: list[str] = []
    for item in raw:
        item = item.strip()
        if not item:
            continue
        if item in KNOWN_CHANNELS:
            out.append(KNOWN_CHANNELS[item])
        elif item.isdigit():
            out.append(item)
        else:
            hit = None
            for k, v in KNOWN_CHANNELS.items():
                if item in k or k in item:
                    hit = v
                    break
            if hit:
                out.append(hit)
            else:
                print(f"警告: 无法解析频道 {item!r}，已忽略", file=sys.stderr)
    seen = set()
    uniq = []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def extract_urls_from_text(text: str) -> list[str]:
    if not text:
        return []
    pats = [
        r"https://(?:cdn\.discordapp\.com|media\.discordapp\.net)/attachments/[^\s\"'<>]+",
        r"https?://[^\s\"'<>]+\.(?:png|json|charx)(?:\?[^\s\"'<>]*)?",
    ]
    found: list[str] = []
    for pat in pats:
        found.extend(re.findall(pat, text, flags=re.I))
    return found


def collect_attachment_urls(thread: dict) -> list[str]:
    urls: list[str] = []
    for u in thread.get("thumbnail_urls") or []:
        if isinstance(u, str):
            urls.append(u)
    excerpt = thread.get("first_message_excerpt") or ""
    urls.extend(extract_urls_from_text(excerpt))
    stack = [thread]
    while stack:
        obj = stack.pop()
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("thumbnail_urls",) and isinstance(v, list):
                    continue
                if isinstance(v, str) and v.startswith("http") and any(
                    x in k.lower() for x in ("url", "file", "card", "attach", "image", "download")
                ):
                    urls.append(v)
                elif isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(obj, list):
            stack.extend(obj)
    out: list[str] = []
    seen = set()
    for u in urls:
        u = u.strip().rstrip(")]}>,\"'")
        rejected, _ = is_rejected_url(u)
        if rejected:
            continue
        ext = guess_ext(u)
        if ext in SKIP_EXT:
            continue
        # 允许 attachments 或显式 png/json/charx
        low = u.lower()
        if ext not in ALLOWED_EXT and "attachments" not in low:
            continue
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def discord_thread_url(thread: dict) -> str:
    """Forum/thread deep link for humans & Discord client.

    Correct: /channels/{guild}/{thread_id}  (middle = thread id)
    Wrong:   /channels/{guild}/{parent_forum_channel}/{thread_id}
             Discord treats the last segment as a message id inside the parent
             forum channel, so the post page does not open.
    Parent channel_id is kept on the manifest row separately for search filters.
    """
    guild = str(thread.get("guild_id") or "1134557553011998840")
    tid = str(thread.get("thread_id") or thread.get("id") or "")
    if tid:
        return f"https://discord.com/channels/{guild}/{tid}"
    return ""


def load_dedup(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"sha256": {}, "urls": {}}


def save_dedup(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sanitize_name(name: str) -> str:
    name = re.sub(r"[^\w.\u4e00-\u9fff-]+", "_", name).strip("._")
    return (name[:80] or "card")


def head_content_length(url: str, timeout: float = 15.0) -> int | None:
    headers = {
        "User-Agent": "role-card-agent-incoming/ody-index",
        "Referer": REFERER,
        "Accept": "*/*",
    }
    req = urllib.request.Request(url, headers=headers, method="HEAD")
    try:
        with urlopen_checked(req, timeout=timeout) as resp:
            cl = resp.headers.get("Content-Length")
            return int(cl) if cl and cl.isdigit() else None
    except Exception:
        return None


def download_url(url: str, timeout: float = 120.0) -> tuple[bytes, str]:
    headers = {
        "User-Agent": "role-card-agent-incoming/ody-index",
        "Referer": REFERER,
        "Accept": "*/*",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urlopen_checked(req, timeout=timeout) as resp:
        body = resp.read()
        ctype = (resp.headers.get("Content-Type") or "").lower()
        return body, ctype


def save_verified_card(
    body: bytes,
    *,
    url: str,
    thread_id: str,
    title: str,
    ctype: str,
    out_dir: Path,
    dedup: dict,
) -> dict:
    ext = guess_ext(url, ctype)
    if not ext:
        if body.startswith(b"\x89PNG"):
            ext = ".png"
        else:
            head = body[:200].decode("utf-8", errors="ignore").lstrip()
            if head.startswith("{") or head.startswith("["):
                ext = ".json"
    if ext in SKIP_EXT:
        return {"ok": False, "error": f"skip_preview{ext}", "url": url}
    if ext not in ALLOWED_EXT:
        if "png" in ctype:
            ext = ".png"
        elif "json" in ctype:
            ext = ".json"
        else:
            return {"ok": False, "error": f"unsupported ext/ctype={ext}/{ctype}", "url": url}

    v = verify_bytes(body, hint_ext=ext)
    if not v.get("ok"):
        # 临时落盘再移入 rejected，便于排查
        digest = sha256_bytes(body)[:16]
        tmp_name = f"{thread_id}_{digest}_reject{ext}"
        tmp_path = out_dir / tmp_name
        tmp_path.write_bytes(body)
        dest = reject_path(tmp_path, REJECTED, str(v.get("reason") or "verify_fail"))
        return {
            "ok": False,
            "error": f"verify_fail:{v.get('reason')}",
            "url": url,
            "rejected": str(dest),
            "verify": v,
        }

    digest = sha256_bytes(body)
    if digest in dedup.get("sha256", {}):
        return {
            "ok": True,
            "deduped": True,
            "sha256": digest,
            "path": dedup["sha256"][digest],
            "url": url,
            "card_name": v.get("name"),
        }
    if url in dedup.get("urls", {}):
        return {
            "ok": True,
            "deduped": True,
            "path": dedup["urls"][url],
            "url": url,
            "card_name": v.get("name"),
        }

    short = digest[:16]
    base = sanitize_name(str(v.get("name") or title or "card"))
    fname = f"{thread_id}_{short}_{base}{ext}"
    out_path = out_dir / fname
    n = 1
    while out_path.exists():
        out_path = out_dir / f"{thread_id}_{short}_{base}_{n}{ext}"
        n += 1
    out_path.write_bytes(body)
    safety.note_verified_card(digest)
    dedup.setdefault("sha256", {})[digest] = str(out_path)
    dedup.setdefault("urls", {})[url] = str(out_path)
    return {
        "ok": True,
        "path": str(out_path),
        "sha256": digest,
        "bytes": len(body),
        "url": url,
        "name": out_path.name,
        "card_name": v.get("name"),
        "verify_keys": v.get("keys"),
    }


def search_threads(
    base: str,
    token: str,
    *,
    keywords: str,
    channel_ids: list[str],
    tags: list[str],
    limit: int,
    offset: int,
    sort_method: str,
) -> dict:
    body: dict[str, Any] = {
        "limit": max(1, min(100, limit)),
        "offset": max(0, offset),
        "sort_method": sort_method,
        "sort_order": "desc",
        "apply_preferences": False,
    }
    if keywords:
        body["keywords"] = keywords
    if channel_ids:
        body["channel_ids"] = channel_ids
    if tags:
        body["include_tags"] = tags
        body["tag_logic"] = "or"
    status, data = api_request(base, "/search/", method="POST", token=token, body=body)
    if status == 401:
        raise SystemExit(
            "类脑索引未登录或会话失效（401）。请到索引站 Discord 授权后，"
            f"把 auth_token 写入 {DEFAULT_TOKEN_FILE} 或设置 ODY_AUTH_TOKEN。"
        )
    if status != 200:
        raise SystemExit(f"搜索失败 HTTP {status}: {data}")
    return data


def fetch_thread(base: str, token: str, thread_id: str) -> dict:
    status, data = api_request(base, f"/search/thread/{thread_id}", token=token)
    if status == 401:
        raise SystemExit("拉取帖子详情时 401，token 失效。")
    if status != 200:
        return {}
    return data if isinstance(data, dict) else {}


def refresh_images(base: str, token: str, items: list[dict]) -> dict[str, list[str]]:
    if not items:
        return {}
    status, data = api_request(
        base, "/fetch-images/", method="POST", token=token, body={"items": items}, timeout=60
    )
    if status != 200 or not isinstance(data, dict):
        return {}
    out: dict[str, list[str]] = {}
    for row in data.get("items") or data.get("results") or []:
        if not isinstance(row, dict):
            continue
        tid = str(row.get("thread_id") or "")
        urls = row.get("thumbnail_urls") or []
        if tid and isinstance(urls, list):
            out[tid] = [u for u in urls if isinstance(u, str)]
    return out


def build_manifest_row(thread: dict, urls: list[str], *, needs_protect: bool, verified_files: list[str] | None = None) -> dict:
    tid = str(thread.get("thread_id") or "")
    return {
        "thread_id": tid,
        "title": thread.get("title") or "",
        "channel_id": str(thread.get("channel_id") or ""),
        "guild_id": str(thread.get("guild_id") or ""),
        "tags": thread.get("tags") or [],
        "thread_url": discord_thread_url(thread),
        "attachment_urls": urls,
        "thumbnail_only": looks_like_thumbnail_only(urls),
        "needs_protect": needs_protect,
        "verified_files": verified_files or [],
        "source": "ody_index",
    }


def run(args: argparse.Namespace) -> int:
    ensure_dirs()
    base = (args.api_base or os.environ.get("ODY_API_BASE") or DEFAULT_API).rstrip("/")
    token_file = Path(args.token_file)
    token = load_token(args.token, token_file)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(args.manifest)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    dedup_path = Path(args.dedup)
    dedup = load_dedup(dedup_path)

    print(f"API: {base}")
    print(f"token: [redacted] file={token_file}")
    print(f"out_dir: {out_dir}")
    print(f"mode: manifest_only={args.manifest_only} try_direct={args.try_direct}")

    if args.clean_cards:
        stats = clean_cards_dir(out_dir, dry_run=args.dry_run)
        print(f"clean: kept={stats['kept']} rejected={stats['rejected']}")
        if args.clean_only:
            return 0

    if args.list_channels:
        status, data = api_request(base, "/meta/channels", token=token)
        if status != 200:
            print(f"拉取频道失败 HTTP {status}: {data}", file=sys.stderr)
            return 1
        for ch in data if isinstance(data, list) else []:
            print(f"{ch.get('channel_id')}\t{ch.get('category_name')}\t{ch.get('name')}")
        return 0

    if args.dry_run and not args.clean_only:
        if not token:
            print("DRY-RUN: 缺少 ODY_AUTH_TOKEN / state/ody_auth_token.txt")
            print(f"保存到: {token_file}")
            status, data = api_request(base, "/meta/channels")
            print(f"meta/channels 无鉴权探测: HTTP {status}, channels={len(data) if isinstance(data, list) else 'n/a'}")
            return 0
        channel_ids = resolve_channel_ids(args.channel or [])
        print(f"DRY-RUN: keywords={args.query!r} channels={channel_ids} tags={args.tags} limit={args.limit}")
        data = search_threads(
            base,
            token,
            keywords=args.query or "",
            channel_ids=channel_ids,
            tags=args.tags or [],
            limit=min(3, args.limit),
            offset=args.offset,
            sort_method=args.sort,
        )
        results = data.get("results") or []
        print(f"样例结果 {len(results)} / total={data.get('total')}")
        for t in results[:3]:
            urls = collect_attachment_urls(t if isinstance(t, dict) else {})
            print(
                f"  - {t.get('thread_id')} {t.get('title')!r} "
                f"urls={len(urls)} thumbnail_only={looks_like_thumbnail_only(urls)}"
            )
        return 0

    if not token:
        print(
            f"缺少 auth_token。写入 {token_file} 或设置 ODY_AUTH_TOKEN 后再跑。",
            file=sys.stderr,
        )
        return 2

    channel_ids = resolve_channel_ids(args.channel or [])
    if not channel_ids and not (args.query or "").strip() and not (args.tags or []):
        channel_ids = [
            KNOWN_CHANNELS["女性向"],
            KNOWN_CHANNELS["纯文字NSFW女性向"],
        ]
        print(f"未指定频道/关键词，默认: {channel_ids}")

    data = search_threads(
        base,
        token,
        keywords=args.query or "",
        channel_ids=channel_ids,
        tags=args.tags or [],
        limit=args.limit,
        offset=args.offset,
        sort_method=args.sort,
    )
    results = [t for t in (data.get("results") or []) if isinstance(t, dict)][:args.limit]
    print(f"搜索命中: {len(results)} (total={data.get('total')})")

    refresh_map: dict[str, list[str]] = {}
    round_data = safety.budget()
    handled = set(round_data["claims"]) | set(round_data["complete"])
    if args.manifest_only:
        try:
            progress = json.loads((STATE / "protect_progress.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            progress = {}
        if isinstance(progress, dict):
            for bucket in ("done", "failed", "skipped"):
                handled.update(safety.thread_key(u) for u in (progress.get(bucket) or {}))
    picked = []
    skips = []
    for thread in results:
        url = discord_thread_url(thread)
        if not url or safety.thread_key(url) in handled:
            continue
        title = thread.get("title") or ""
        reason = skip_candidate_reason(title, thread.get("tags") or [])
        if reason:
            skips.append((url, title, reason))
        else:
            picked.append(thread)
    safety.note_candidate_skips(skips)
    results = sorted(picked, key=lambda thread: candidate_priority(thread.get("title")))[:safety.remaining()]
    if args.refresh_images and results:
        items = [
            {"thread_id": str(t.get("thread_id")), "channel_id": str(t.get("channel_id") or "")}
            for t in results
            if t.get("thread_id")
        ]
        refresh_map = refresh_images(base, token, items)
        print(f"fetch-images 刷新: {len(refresh_map)} 帖")

    stats = {
        "listed": 0,
        "index_verified": 0,
        "needs_protect": 0,
        "rejected": 0,
        "failed": 0,
        "files": 0,
    }
    with manifest_path.open("a", encoding="utf-8") as mf:
        for i, thread in enumerate(results, 1):
            thread_url = discord_thread_url(thread)
            if not safety.claim(thread_url, 'A'):
                continue
            tid = str(thread.get("thread_id") or "")
            detail = thread
            if args.fetch_detail and tid:
                d = fetch_thread(base, token, tid)
                if d:
                    detail = {**thread, **d}
                time.sleep(0.3)
            if tid in refresh_map:
                detail = {**detail, "thumbnail_urls": refresh_map[tid]}

            urls = collect_attachment_urls(detail)
            thumb_only = looks_like_thumbnail_only(urls)
            stats["listed"] += 1

            # 默认：类脑帖优先走 protect；仅 --try-direct 且非纯缩略图时尝试直链
            try_direct = args.try_direct and (not args.manifest_only) and (not thumb_only) and bool(urls)

            verified_files: list[str] = []
            if try_direct:
                for u in urls:
                    rejected, why = is_rejected_url(u)
                    if rejected:
                        print(f"  skip url {why}: {u[:80]}")
                        continue
                    cl = head_content_length(u)
                    if cl is not None and cl < 20_000:
                        print(f"  skip tiny HEAD {cl}: {u[:80]}")
                        continue
                    try:
                        if not safety.claim_asset(u):
                            continue
                        body, ctype = download_url(u)
                        result = save_verified_card(
                            body,
                            url=u,
                            thread_id=tid or "unknown",
                            title=str(detail.get("title") or "card"),
                            ctype=ctype,
                            out_dir=out_dir,
                            dedup=dedup,
                        )
                        if result.get("ok"):
                            verified_files.append(result.get("path") or "")
                            stats["files"] += 0 if result.get("deduped") else 1
                            print(
                                f"  VERIFIED {result.get('path')} "
                                f"card={result.get('card_name')!r} deduped={result.get('deduped', False)}"
                            )
                            safety.complete(thread_url)
                            with (out_dir / "manifest.jsonl").open("a", encoding="utf-8") as cf:
                                cf.write(
                                    json.dumps(
                                        {"thread_id": tid, "source": "ody_index", **result},
                                        ensure_ascii=False,
                                    )
                                    + "\n"
                                )
                            break
                        else:
                            stats["rejected"] += 1
                            print(f"  reject {u[:80]} -> {result.get('error')}")
                    except Exception as e:
                        print(f"  download error {u[:80]}: {e}")
                        stats["failed"] += 1
                    time.sleep(args.delay)
                save_dedup(dedup_path, dedup)

            needs_protect = len(verified_files) == 0
            if needs_protect:
                stats["needs_protect"] += 1
            else:
                stats["index_verified"] += 1

            row = build_manifest_row(
                detail,
                urls,
                needs_protect=needs_protect,
                verified_files=[x for x in verified_files if x],
            )
            mf.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(
                f"[{i}/{len(results)}] {tid} {row['title']!r} "
                f"urls={len(urls)} thumb_only={thumb_only} protect={needs_protect} "
                f"verified={len(verified_files)}"
            )

    print(
        "完成:",
        f"listed={stats['listed']}",
        f"index_verified={stats['index_verified']}",
        f"needs_protect={stats['needs_protect']}",
        f"rejected={stats['rejected']}",
        f"failed={stats['failed']}",
        f"new_files={stats['files']}",
    )
    print(f"清单: {manifest_path}")
    print(f"卡片: {out_dir}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description="类脑索引搜帖建清单（直链可选+验证）")
    p.add_argument("--api-base", default=None)
    p.add_argument("--token", default=None)
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN_FILE))
    p.add_argument("--query", default="")
    p.add_argument("--channel", action="append", default=[])
    p.add_argument("--tags", action="append", default=[])
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--sort", default="last_active")
    p.add_argument("--out-dir", default=str(CARDS))
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    p.add_argument("--dedup", default=str(DEFAULT_DEDUP))
    p.add_argument("--delay", type=float, default=1.2)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--list-channels", action="store_true")
    p.add_argument("--fetch-detail", action="store_true")
    p.add_argument("--refresh-images", action="store_true")
    p.add_argument(
        "--manifest-only",
        action="store_true",
        help="只建清单不下载；全部标 needs_protect（推荐，配合 Discord /下载）",
    )
    p.add_argument(
        "--try-direct",
        action="store_true",
        help="尝试直链下载并验证；无真卡仍标 needs_protect",
    )
    p.add_argument("--clean-cards", action="store_true", help="先清理 cards/ 非卡到 _rejected")
    p.add_argument("--clean-only", action="store_true", help="只清理不搜索")
    args = p.parse_args()
    safety.start_round(args.limit)
    args.limit = min(args.limit or 5, 5)
    if args.clean_only:
        args.clean_cards = True
    # 默认行为：不直链，只清单（更符合类脑现状）
    if not args.try_direct and not args.manifest_only and not args.clean_only and not args.list_channels and not args.dry_run:
        args.manifest_only = True
    raise SystemExit(run(args))


if __name__ == "__main__":
    try:
        main()
    except safety.Halted:
        raise SystemExit(75)
    except safety.SafetySkip as e:
        print('整批锁定已关闭，索引阶段以普通失败结束（未写 SAFETY-HALTED）： %s' % e, flush=True)
        raise SystemExit(0)
