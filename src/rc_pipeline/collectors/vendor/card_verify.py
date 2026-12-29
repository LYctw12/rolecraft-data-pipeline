#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色卡文件验证：PNG tEXt/zTXt/iTXt 的 chara/ccv3，或 JSON 角色卡结构。

下载前可过滤明显预览/头像 URL；下载后必须验 chunk，非卡移入 cards/_rejected/。
"""

from __future__ import annotations

import base64
import json
import re
import struct
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# 小于此体积的 PNG 基本不可能是嵌入卡（默认头像 ~1KB）
MIN_CARD_BYTES = 20_000
# 过大的警告阈值（不拒绝）
WARN_CARD_BYTES = 80_000_000

CARD_KEYS = {"chara", "ccv3", "chara_card_v2", "chara_card_v3"}

# 明显不是角色卡附件的 URL 片段
REJECT_URL_SUBSTR = (
    "/avatars/",
    "/embed/avatars/",
    "/icons/",
    "/emojis/",
    "/stickers/",
    "/role-icons/",
    "/clan-badges/",
    "collectibles-shop",
    "images-ext-1.discordapp.net/external/",
    "images-ext-2.discordapp.net/external/",
    "media.discordapp.net/external/",
)

REJECT_HOST_HINTS = (
    "preview.",  # 常见预览站，多数无卡数据；仍可下后验
)

ALLOWED_EXT = {".png", ".json", ".charx"}
SKIP_EXT = {".webp", ".jpg", ".jpeg", ".gif"}


def guess_ext(url: str, content_type: str | None = None) -> str:
    path = urlparse(url).path.lower()
    for ext in ALLOWED_EXT | SKIP_EXT:
        if path.endswith(ext):
            return ext
    if content_type:
        ct = content_type.lower()
        if "png" in ct:
            return ".png"
        if "json" in ct:
            return ".json"
    return ""


def is_rejected_url(url: str) -> tuple[bool, str]:
    """下载前 URL 过滤。True=应跳过。"""
    if not url or not url.startswith("http"):
        return True, "bad_url"
    low = url.lower()
    ext = guess_ext(url)
    if ext in SKIP_EXT:
        return True, f"skip_preview{ext}"
    for s in REJECT_URL_SUBSTR:
        if s in low:
            return True, f"reject_url:{s}"
    # Discord 默认 embed 头像
    if re.search(r"cdn\.discordapp\.com/embed/avatars/\d+\.png", low):
        return True, "embed_avatar"
    return False, ""


def looks_like_thumbnail_only(urls: list[str]) -> bool:
    """索引给出的链接是否全是头像/预览（无 attachments 真附件）。"""
    if not urls:
        return True
    real = 0
    for u in urls:
        rejected, _ = is_rejected_url(u)
        if rejected:
            continue
        low = u.lower()
        if "cdn.discordapp.com/attachments" in low or "media.discordapp.net/attachments" in low:
            real += 1
        elif guess_ext(u) in ALLOWED_EXT and "avatar" not in low:
            # 站外直链 PNG，仍可能是预览图；算候选但偏弱
            real += 1
    return real == 0


def _parse_png_text_chunks(data: bytes) -> dict[str, bytes]:
    """解析 PNG 文本块，返回 key -> raw value bytes。"""
    out: dict[str, bytes] = {}
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return out
    pos = 8
    n = len(data)
    while pos + 8 <= n:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        start = pos + 8
        end = start + length
        if end + 4 > n:
            break
        chunk = data[start:end]
        pos = end + 4  # skip CRC
        if ctype == b"IEND":
            break
        try:
            if ctype == b"tEXt":
                key_b, _, val = chunk.partition(b"\x00")
                key = key_b.decode("latin-1", errors="replace")
                out[key] = val
            elif ctype == b"zTXt":
                key_b, _, rest = chunk.partition(b"\x00")
                key = key_b.decode("latin-1", errors="replace")
                if not rest:
                    continue
                # compression method byte
                comp = rest[0]
                payload = rest[1:]
                if comp == 0:
                    try:
                        out[key] = zlib.decompress(payload)
                    except Exception:
                        out[key] = payload
            elif ctype == b"iTXt":
                # keyword\0 compression_flag\0 compression_method\0 language\0 translated\0 text
                key_b, _, rest = chunk.partition(b"\x00")
                key = key_b.decode("latin-1", errors="replace")
                if len(rest) < 2:
                    continue
                comp_flag = rest[0]
                # method = rest[1]
                rest2 = rest[2:]
                _, _, rest2 = rest2.partition(b"\x00")  # language
                _, _, text = rest2.partition(b"\x00")  # translated keyword
                if comp_flag == 1:
                    try:
                        text = zlib.decompress(text)
                    except Exception:
                        pass
                out[key] = text
        except Exception:
            continue
        if len(out) > 64:
            break
    return out


def _try_b64_json(raw: bytes | str) -> Any | None:
    if isinstance(raw, bytes):
        # 多数 chara 是 ascii base64
        try:
            s = raw.decode("utf-8", errors="strict")
        except Exception:
            try:
                s = raw.decode("latin-1")
            except Exception:
                return None
    else:
        s = raw
    s = s.strip()
    if not s:
        return None
    # 直接 JSON
    if s.startswith("{") or s.startswith("["):
        try:
            return json.loads(s)
        except Exception:
            pass
    # base64 JSON
    try:
        pad = "=" * ((4 - len(s) % 4) % 4)
        decoded = base64.b64decode(s + pad, validate=False)
        text = decoded.decode("utf-8", errors="strict")
        if text.lstrip().startswith(("{", "[")):
            return json.loads(text)
    except Exception:
        return None
    return None


def _looks_like_character_json(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    # SillyTavern / Character Card V2/V3
    if "spec" in obj and isinstance(obj.get("spec"), str):
        if "chara" in obj["spec"].lower() or "character" in obj["spec"].lower():
            return True
    data = obj.get("data")
    if isinstance(data, dict) and (data.get("name") or data.get("description") or data.get("first_mes")):
        return True
    # V1 flat
    if obj.get("name") and (obj.get("description") or obj.get("first_mes") or obj.get("personality")):
        return True
    if obj.get("char_name") or obj.get("char_persona"):
        return True
    return False


def verify_png_bytes(data: bytes) -> dict:
    """验证 PNG 是否含角色卡数据。"""
    info: dict[str, Any] = {
        "ok": False,
        "kind": "png",
        "bytes": len(data),
        "keys": [],
        "name": None,
        "reason": "",
    }
    if len(data) < MIN_CARD_BYTES:
        info["reason"] = f"too_small:{len(data)}"
        return info
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        info["reason"] = "not_png"
        return info
    chunks = _parse_png_text_chunks(data)
    info["keys"] = sorted(chunks.keys())
    card_payload = None
    hit_key = None
    for k in ("ccv3", "chara", "chara_card_v3", "chara_card_v2"):
        if k in chunks:
            card_payload = _try_b64_json(chunks[k])
            hit_key = k
            if card_payload is not None:
                break
    if card_payload is None:
        # 任意 key 名含 chara
        for k, v in chunks.items():
            if k.lower() in CARD_KEYS or "chara" in k.lower():
                card_payload = _try_b64_json(v)
                hit_key = k
                if card_payload is not None:
                    break
    if card_payload is None or not _looks_like_character_json(card_payload):
        info["reason"] = "no_card_chunk" if not chunks else "chunk_not_character_json"
        return info
    info["ok"] = True
    info["hit_key"] = hit_key
    # 尽量取名字
    name = None
    if isinstance(card_payload, dict):
        data_obj = card_payload.get("data") if isinstance(card_payload.get("data"), dict) else {}
        name = data_obj.get("name") or card_payload.get("name") or card_payload.get("char_name")
    info["name"] = name
    info["reason"] = "ok"
    return info


def verify_json_bytes(data: bytes) -> dict:
    info: dict[str, Any] = {
        "ok": False,
        "kind": "json",
        "bytes": len(data),
        "keys": [],
        "name": None,
        "reason": "",
    }
    if len(data) < 50:
        info["reason"] = "too_small"
        return info
    try:
        text = data.decode("utf-8", errors="strict")
        obj = json.loads(text)
    except Exception as e:
        info["reason"] = f"json_parse:{e}"
        return info
    if not _looks_like_character_json(obj):
        info["reason"] = "not_character_json"
        return info
    info["ok"] = True
    data_obj = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    info["name"] = data_obj.get("name") or obj.get("name") or obj.get("char_name")
    info["reason"] = "ok"
    return info


def verify_bytes(data: bytes, *, hint_ext: str = "") -> dict:
    if hint_ext == ".json" or (not hint_ext and data.lstrip()[:1] in (b"{", b"[")):
        # 也可能是 PNG 被标错；优先魔数
        if data.startswith(b"\x89PNG"):
            return verify_png_bytes(data)
        return verify_json_bytes(data)
    if data.startswith(b"\x89PNG") or hint_ext == ".png":
        return verify_png_bytes(data)
    if data.lstrip()[:1] in (b"{", b"["):
        return verify_json_bytes(data)
    # charx 是 zip，这里只做弱检查：有足够体积就算候选，真正解析留给导入
    if hint_ext == ".charx" and len(data) >= MIN_CARD_BYTES and data[:2] == b"PK":
        return {"ok": True, "kind": "charx", "bytes": len(data), "keys": [], "name": None, "reason": "zip_ok"}
    return {"ok": False, "kind": "unknown", "bytes": len(data), "keys": [], "name": None, "reason": "unknown_format"}


def verify_file(path: Path) -> dict:
    data = path.read_bytes()
    info = verify_bytes(data, hint_ext=path.suffix.lower())
    info["path"] = str(path)
    return info


def reject_path(path: Path, rejected_dir: Path, reason: str) -> Path:
    """把非卡文件移到 _rejected/，返回目标路径。"""
    rejected_dir.mkdir(parents=True, exist_ok=True)
    dest = rejected_dir / path.name
    n = 1
    while dest.exists():
        dest = rejected_dir / f"{path.stem}_{n}{path.suffix}"
        n += 1
    # 旁路写原因
    meta = rejected_dir / (dest.name + ".reason.txt")
    path.replace(dest)
    meta.write_text(reason + "\n", encoding="utf-8")
    return dest


def clean_cards_dir(cards_dir: Path, *, dry_run: bool = False) -> dict:
    """扫描 cards/ 根目录（不含子目录），非卡 PNG/JSON 移入 _rejected。"""
    rejected_dir = cards_dir / "_rejected"
    stats = {"kept": 0, "rejected": 0, "kept_files": [], "rejected_files": []}
    if not cards_dir.exists():
        return stats
    for p in sorted(cards_dir.iterdir()):
        if not p.is_file():
            continue
        if p.suffix.lower() not in ALLOWED_EXT:
            continue
        # Sidecars sit next to verified cards; they are metadata, not cards.
        if p.name.endswith(".origin.json"):
            continue
        info = verify_file(p)
        if info.get("ok"):
            stats["kept"] += 1
            stats["kept_files"].append({"path": p.name, "name": info.get("name"), "keys": info.get("keys")})
            print(f"KEEP  {p.name}  char={info.get('name')!r} keys={info.get('keys')}")
        else:
            stats["rejected"] += 1
            stats["rejected_files"].append({"path": p.name, "reason": info.get("reason")})
            print(f"REJECT {p.name}  reason={info.get('reason')}")
            if not dry_run:
                reject_path(p, rejected_dir, str(info.get("reason") or "no_card"))
    return stats


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="验证 / 清理角色卡 PNG")
    ap.add_argument("path", nargs="?", default="cards", help="文件或目录")
    ap.add_argument("--clean", action="store_true", help="目录模式下移动非卡到 _rejected")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    target = Path(args.path)
    if target.is_file():
        print(json.dumps(verify_file(target), ensure_ascii=False, indent=2))
    else:
        if args.clean:
            stats = clean_cards_dir(target, dry_run=args.dry_run)
            print(json.dumps({k: stats[k] for k in ("kept", "rejected")}, ensure_ascii=False))
        else:
            for p in sorted(target.glob("*")):
                if p.is_file() and p.suffix.lower() in ALLOWED_EXT:
                    info = verify_file(p)
                    mark = "OK" if info.get("ok") else "NO"
                    print(f"{mark}\t{p.name}\t{info.get('reason')}\t{info.get('name')}")
