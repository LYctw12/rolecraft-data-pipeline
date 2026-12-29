#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""半自动：已登录 Discord 会话按类脑「怎样获取角色卡」三种方式下卡。

尝试顺序（官方指引 + 楼层/下拉补强）：
  1) 先跳到论坛帖起始楼（/threadId/threadId），避免虚拟列表只停在楼尾
  2) 只搜帖子作者从起始楼起的前 5 条，只验消息里的 PNG 图片（media→原 CDN 再验 chara/ccv3）
  3) 即使帖内有「最新卡链接 / v2.0」也不跟跳
  4) 已有「角色卡下载」交付则先收；否则 /下载 → 更稳地打开版本下拉、优先靠前 .png → 同消息 CDN
  5) 无直接交付再试同意并生成 / 密码
  6) 若 bot 回复「暂无资源/这个帖子还没有可下载的资源」→ 终端原因 protect_no_resource，不再盲点同意/密码
作者前五条必须在 /下载 前（及超时后）再收一次，搜楼只收消息里的 PNG，避免 protect 超时饿死楼层收获。
日更若当前索引不够目标条数，按 CHANNEL_FALLBACK_PRIORITY 依次扫 Discord 频道补帖。
密码：从帖文抽候选（密码为…、「点赞获取密码」、角色名），仅真实密码框最多试 3 个；不自动点赞。

用法：
  python download_attachments.py --login
  python download_attachments.py --protect-url "https://discord.com/channels/<guildId>/<threadId>"
  python download_attachments.py --from-manifest manifests/ody_manifest.jsonl --limit 5
  # 服：ΙΛΙΑΣ 1380075940285124724 / ΟΔΥΣΣΕΙΑ 1134557553011998840
  # 新卡区入口常在 ΙΛΙΑΣ「卡区服务器入口」；索引 https://odysseia-index.pages.dev/
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import urllib.error
import urllib.request

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright
import safety_guard as safety
from forum_candidates import candidate_priority, skip_candidate_reason

from card_verify import (
    ALLOWED_EXT,
    SKIP_EXT,
    clean_cards_dir,
    guess_ext,
    is_rejected_url,
    reject_path,
    verify_bytes,
)

ROOT = Path(os.environ.get("RC_INCOMING_ROOT") or Path(__file__).resolve().parents[4] / "data" / "incoming")
CARDS = ROOT / "cards"
STATE = ROOT / "state"
LOGS = ROOT / "logs"
MANIFESTS = ROOT / "manifests"
REJECTED = CARDS / "_rejected"
PROFILE = STATE / "browser-profile"
PROGRESS = STATE / "progress.json"
PROTECT_PROGRESS = STATE / "protect_progress.json"
MANIFEST = CARDS / "manifest.jsonl"
URLS_FILE = ROOT / "urls.txt"
ODY_MANIFEST = MANIFESTS / "ody_manifest.jsonl"

# 类脑相关 Discord 服（B 路 protect 扫频道 / 单帖示例）
GUILD_ILIAS = "1380075940285124724"  # ΙΛΙΑΣ
GUILD_ODYSSEIA = "1134557553011998840"  # ΟΔΥΣΣΕΙΑ
GUILD_ILIAS_URL = f"https://discord.com/channels/{GUILD_ILIAS}/"
GUILD_ODYSSEIA_URL = f"https://discord.com/channels/{GUILD_ODYSSEIA}/"
# 父论坛频道 id。错误三段链接 /guild/{parent}/{threadId} 必须改成 /guild/{threadId}，
# 否则 Discord 把末段当成父频道里的 message id，帖子打不开。
FORUM_PARENT_IDS = {
    "1374488912143061114",  # ΟΔΥΣΣΕΙΑ 女性向
    "1374481342825238821",  # 男性向
    "1374491326308946071",  # 全性向
    "1470396757081985189",  # 纯文字SFW
    "1478601323007184977",  # 纯文字NSFW女性向
    "1478601254312874024",  # 纯文字NSFW男性向
    "1478601598988058784",  # ΙΛΙΑΣ 卡区（进度里常见）
    "1478612260929802352",  # ΙΛΙΑΣ 另一卡区
    "1374474903981527082",  # ΟΔΥΣΣΕΙΑ 用户指定补搜
    "1478611667171672199",  # ΙΛΙΑΣ 用户指定补搜
}
# 搜楼只看帖子作者从起始楼起的前 N 条，且只收消息里的 PNG
AUTHOR_FIRST_POSTS = 5
# 原帖标题/楼主发言：只看从起始楼起按时间顺序的前 N 楼（含所有人），再从中最多取 5 条楼主文字
ORIGIN_FIRST_FLOORS = 10
# 当前索引不够时，按此顺序扫 Discord 论坛频道补帖（已去重；用户指定优先顺序）
CHANNEL_FALLBACK_PRIORITY = [
    f"https://discord.com/channels/{GUILD_ODYSSEIA}/1374488912143061114",  # 女性向
    f"https://discord.com/channels/{GUILD_ODYSSEIA}/1374474903981527082",
    f"https://discord.com/channels/{GUILD_ILIAS}/1478601323007184977",  # 纯文字NSFW女性向
    f"https://discord.com/channels/{GUILD_ILIAS}/1470396757081985189",  # 纯文字SFW
    f"https://discord.com/channels/{GUILD_ILIAS}/1478601598988058784",  # ΙΛΙΑΣ 卡区
    f"https://discord.com/channels/{GUILD_ODYSSEIA}/1374491326308946071",  # 全性向
    f"https://discord.com/channels/{GUILD_ODYSSEIA}/1374481342825238821",  # 男性向
    f"https://discord.com/channels/{GUILD_ILIAS}/1478611667171672199",
    f"https://discord.com/channels/{GUILD_ILIAS}/1478601254312874024",  # 纯文字NSFW男性向
]
PROTECT_BOT = "odysseia-protect-new"
PROTECT_SLASH = "下载"

# 帖内操作节奏：接近正常人的快速点击。固定毫秒，不加随机抖动。
PACE_BRIEF_MS = 700      # Esc、聚焦输入框、短停
PACE_CLICK_MS = 1000     # 普通点击后
PACE_MENU_MS = 1200      # 打开/选择下拉或 slash 菜单后
PACE_COMMIT_MS = 1500    # 同意、发送、跳页后稍停
PACE_POLL_MS = 500       # 等界面出现时的轮询间隔
PACE_SCROLL_MS = 800     # 帖内滚动加载
PACE_TYPE_MS = 100       # 打字间隔（毫秒/字符）


def _pace(page, ms: int) -> None:
    page.wait_for_timeout(int(ms))


# --- 类脑官方「怎样获取角色卡」三种分享方式 ---
RE_COVER = re.compile(
    r"封面即卡|封面就是|封面就[是为]|卡在这|卡就在封面|封面.?角色卡|封面.?即.?卡",
    re.I,
)
RE_FLOOR = re.compile(
    r"二楼|楼下|楼内|回复里|评论里|消息里的?卡|附件在|"
    r"这是卡|这是最初|版卡|楼下安卡|资源卡|安卡|"
    r"这是.{0,12}卡|直接发(?:的)?(?:卡|png)|作者.{0,12}(?:发|放).{0,8}(?:卡|png)",
    re.I,
)
RE_NO_RESOURCE = re.compile(
    r"暂无资源|这个帖子还没有可下载的资源|还没有可下载的资源|没有可下载的资源|暂无可下载",
    re.I,
)
RE_LATEST_JUMP = re.compile(
    r"最新卡链接|最新卡|最新版(?:本)?(?:卡)?|v2\.0|V2\.0|新版卡",
    re.I,
)
RE_PIN = re.compile(r"标注|置顶|高亮|pinned?|highlight", re.I)
RE_PASSWORD = re.compile(r"密码|口令|password|🔒", re.I)
RE_PROTECT = re.compile(r"/\s*下载|odysseia-protect|保护下载|同意并生成", re.I)
RE_PW_AFTER = re.compile(
    r"密码\s*[为是:=：]\s*[「『\"\'【\[]?([^」』\"\'】\]\n，。；;、]{1,40})",
    re.I,
)
RE_PW_QUOTED = re.compile(
    r"[「『\"\']([^」』\"\']{1,30})[」』\"\']\s*(?:是密码|为密码|即密码|密码)",
    re.I,
)
RE_PW_CHAR_NAME = re.compile(r"密码为角色名|密码.?[是为].?角色.?名|角色名字", re.I)
LITERAL_LIKE_PW = "点赞获取密码"
MAX_PASSWORD_TRIES = 3
THREAD_BUDGET_S = 270  # 单帖总预算，略高于旧 180/210s 外壳；先收楼再 protect
PROTECT_BUDGET_S = 165
FLOOR_SCROLL_ROUNDS = 8


def detect_share_methods(text: str) -> dict:
    """从首楼正文推断分享方式。"""
    t = text or ""
    cover = bool(RE_COVER.search(t))
    floor = bool(RE_FLOOR.search(t))
    pin = bool(RE_PIN.search(t))
    password = bool(RE_PASSWORD.search(t))
    protect = bool(RE_PROTECT.search(t))
    hints = []
    if cover:
        hints.append("cover")
    if floor:
        hints.append("floor")
    if pin:
        hints.append("pin")
    if password:
        hints.append("password")
    if protect:
        hints.append("protect")
    return {
        "cover": cover,
        "floor": floor,
        "pin": pin,
        "password": password,
        "protect": protect,
        "hints": hints,
    }


def extract_password_candidates(text: str, title: str = "") -> list[str]:
    """从帖文/标题抽密码候选，最多 MAX_PASSWORD_TRIES 个；可含字面「点赞获取密码」。
    不自动点赞，只把该短语当作可能的密码字符串去填。
    """
    t = text or ""
    cands: list[str] = []

    def add(s: str) -> None:
        s = (s or "").strip()
        s = s.strip("「」『』\"\'【】[]()（）:：")
        if not s or s in cands:
            return
        # 占位说明不是密码
        if s in ("角色名", "角色名字", "角色名称", "帖子标题", "卡名"):
            return
        if len(s) > 40:
            s = s[:40]
        cands.append(s)

    for m_ in RE_PW_AFTER.finditer(t):
        add(m_.group(1))
    for m_ in RE_PW_QUOTED.finditer(t):
        add(m_.group(1))
    if LITERAL_LIKE_PW in t:
        add(LITERAL_LIKE_PW)
    if RE_PW_CHAR_NAME.search(t) and title:
        # 先按分隔符切开，再清装饰
        raw = title.strip()
        raw = re.sub(r"[【\[].*?[】\]]", " ", raw)
        parts = re.split(r"[|｜/／·•]+", raw)
        for part in parts:
            name = re.sub(r"[^\w\u4e00-鿿\-]+", "", part).strip()
            if name and len(name) >= 2:
                add(name)
                break
        # 整题去装饰兜底
        whole = re.sub(r"[^\w\u4e00-鿿\-]+", "", raw).strip()
        if whole and len(whole) >= 2:
            add(whole)
    return cands[:MAX_PASSWORD_TRIES]


def extract_thread_share_context(page) -> dict:
    """首楼正文 + 封面图 / 楼下附件 / 置顶·标注附件。"""
    try:
        data = page.evaluate(
            """() => {
              const clean = (u) => {
                try {
                  const url = new URL(u, location.href);
                  ['width','height','format','quality'].forEach(k => url.searchParams.delete(k));
                  if (url.hostname === 'media.discordapp.net') url.hostname = 'cdn.discordapp.com';
                  return url.toString();
                } catch (e) { return u; }
              };
              const rejectUrl = (u) => /avatars[/]|embed[/]avatars[/]|icons[/]|emojis[/]|stickers[/]|role-icons[/]|clan-badges[/]|collectibles-shop|external[/]/i.test(u || '');
              const interesting = (u) => /cdn[.]discordapp[.]com|media[.]discordapp[.]net|[.]png(?:$|[?])|[.]json(?:$|[?])|[.]charx(?:$|[?])/i.test(u || '');
              const walkAtts = (root, bucket) => {
                if (!root) return;
                const push = (item) => {
                  if (!item || !item.url) return;
                  item.url = clean(item.url);
                  if (!item.url || item.url.startsWith('data:') || rejectUrl(item.url)) return;
                  if (!interesting(item.url)) return;
                  bucket.push(item);
                };
                root.querySelectorAll('a[href]').forEach(a => {
                  const href = a.href || '';
                  if (interesting(href)) {
                    push({ url: href, name: (a.download || a.textContent || '').trim(), kind: 'a' });
                  }
                });
                root.querySelectorAll('img').forEach(img => {
                  const cands = [img.currentSrc, img.src, img.getAttribute('data-safe-src'), img.getAttribute('data-src')];
                  const srcset = img.getAttribute('srcset') || '';
                  srcset.split(',').forEach(part => {
                    const u = part.trim().split(/[ \t]+/)[0];
                    if (u) cands.push(u);
                  });
                  cands.forEach(u => {
                    if (!u || u.startsWith('data:')) return;
                    if (interesting(u)) {
                      push({
                        url: u,
                        name: (img.alt || '').trim(),
                        kind: 'img',
                        w: img.naturalWidth || 0,
                        h: img.naturalHeight || 0,
                      });
                    }
                  });
                });
              };
              const dedupe = (arr) => {
                const seen = new Set();
                return arr.filter(x => {
                  if (!x.url || seen.has(x.url)) return false;
                  seen.add(x.url);
                  return true;
                });
              };
              const msgs = Array.from(
                document.querySelectorAll('li[id^="chat-messages-"], li[class*="messageListItem"]')
              );
              const first = msgs[0] || null;
              const firstText = first ? (first.innerText || '').slice(0, 8000) : '';
              const cover = [];
              if (first) walkAtts(first, cover);
              const floor = [];
              for (let i = 1; i < msgs.length; i++) walkAtts(msgs[i], floor);
              const pin = [];
              document.querySelectorAll(
                '[class*="pinnedMessage"], [class*="pinned-"], [aria-label*="置顶"], [aria-label*="Pin"]'
              ).forEach(el => walkAtts(el, pin));
              msgs.forEach(m => {
                const t = m.innerText || '';
                if (/已置顶|Pinned Message|标注|已标注/i.test(t) || m.querySelector('[class*="pinIcon"], [class*="pin-"]')) {
                  walkAtts(m, pin);
                }
              });
              // 正文里裸链 .png
              const bare = [];
              (firstText.match(/https?:\\/\\/[^\\s\"'<>]+\\.png(?:\\?[^\\s\"'<>]*)?/ig) || []).forEach(u => {
                bare.push({ url: u, name: '', kind: 'bare' });
              });
              const allText = msgs.map(m => m.innerText || '').join('\\n').slice(0, 24000);
              return {
                firstText,
                allText,
                cover: dedupe(cover.concat(bare)),
                floor: dedupe(floor),
                pin: dedupe(pin),
                msgCount: msgs.length,
              };
            }"""
        )
        if isinstance(data, dict):
            return data
    except Exception as e:
        print(f"  extract_thread_share_context: {e}")
    return {"firstText": "", "allText": "", "cover": [], "floor": [], "pin": [], "msgCount": 0}



def extract_author_early_context(page, thread_id: str = "", limit: int = AUTHOR_FIRST_POSTS) -> dict:
    """从起始楼起，只收帖子作者前 limit 条消息里的 PNG。"""
    empty = {
        "firstText": "",
        "allText": "",
        "cover": [],
        "floor": [],
        "pin": [],
        "msgCount": 0,
        "authorId": "",
        "authorName": "",
        "authorMsgCount": 0,
        "authorPosts": [],
    }
    try:
        data = page.evaluate(
            """({threadId, limit}) => {
              const clean = (u) => {
                try {
                  const url = new URL(u, location.href);
                  ['width','height','format','quality'].forEach(k => url.searchParams.delete(k));
                  if (url.hostname === 'media.discordapp.net') url.hostname = 'cdn.discordapp.com';
                  return url.toString();
                } catch (e) { return u; }
              };
              const rejectUrl = (u) => /avatars[/]|embed[/]avatars[/]|icons[/]|emojis[/]|stickers[/]|role-icons[/]|clan-badges[/]|collectibles-shop|external[/]/i.test(u || '');
              const interesting = (u) => {
                try {
                  const url = new URL(clean(u), location.href);
                  return /[.]png$/i.test(url.pathname);
                } catch (e) {
                  return /[.]png(?:$|[?])/i.test(u || '');
                }
              };
              const push = (bucket, item) => {
                if (!item || !item.url) return;
                item.url = clean(item.url);
                if (!item.url || item.url.startsWith('data:') || rejectUrl(item.url)) return;
                if (!interesting(item.url)) return;
                bucket.push(item);
              };
              const walkAtts = (root, bucket) => {
                if (!root) return;
                root.querySelectorAll('a[href]').forEach(a => {
                  const href = a.href || '';
                  if (interesting(href)) push(bucket, { url: href, name: (a.download || a.textContent || '').trim(), kind: 'a' });
                });
                root.querySelectorAll('img').forEach(img => {
                  const cands = [img.currentSrc, img.src, img.getAttribute('data-safe-src'), img.getAttribute('data-src')];
                  const srcset = img.getAttribute('srcset') || '';
                  srcset.split(',').forEach(part => {
                    const u = part.trim().split(/[ \\t]+/)[0];
                    if (u) cands.push(u);
                  });
                  cands.forEach(u => {
                    if (!u || u.startsWith('data:')) return;
                    if (interesting(u)) {
                      push(bucket, {
                        url: u,
                        name: (img.alt || '').trim(),
                        kind: 'img',
                        w: img.naturalWidth || 0,
                        h: img.naturalHeight || 0,
                      });
                    }
                  });
                });
              };
              const dedupe = (arr) => {
                const seen = new Set();
                return arr.filter(x => {
                  if (!x.url || seen.has(x.url)) return false;
                  seen.add(x.url);
                  return true;
                });
              };
              const fiberKey = (el) => Object.keys(el).find(k => k.startsWith('__reactFiber') || k.startsWith('__reactInternalInstance'));
              const findMsg = (el) => {
                const k = fiberKey(el);
                let n = k ? el[k] : null;
                for (let d = 0; n && d < 30; n = n.return, d++) {
                  const p = n.memoizedProps || n.pendingProps;
                  if (p && p.message && (typeof p.message.content === 'string' || p.message.attachments || p.message.author)) {
                    return p.message;
                  }
                }
                return null;
              };
              const parseMid = (el) => {
                const id = el.id || '';
                const m = id.match(/^chat-messages-(\\d+)-(\\d+)$/);
                return m ? m[2] : '';
              };
              const msgs = Array.from(
                document.querySelectorAll('li[id^="chat-messages-"], li[class*="messageListItem"]')
              );
              const infos = [];
              msgs.forEach(el => {
                const fiber = findMsg(el);
                const mid = parseMid(el) || (fiber && fiber.id) || '';
                const authorId = fiber && fiber.author ? String(fiber.author.id || '') : '';
                let authorName = fiber && fiber.author
                  ? String(fiber.author.username || fiber.author.globalName || fiber.author.displayName || '')
                  : '';
                if (!authorName) {
                  const u = el.querySelector('[class*="username"], [class*="userName"], h3, [class*="headerText"] [class*="name"]');
                  authorName = u ? (u.innerText || '').trim() : '';
                }
                const atts = [];
                walkAtts(el, atts);
                if (fiber) {
                  (fiber.attachments || []).forEach(a => {
                    push(atts, { url: a.url || a.proxy_url || '', name: a.filename || a.name || '', kind: 'react-att' });
                  });
                  // Do not harvest embed/pin/cover buckets; keep only uploads shown in the message.
                }
                infos.push({
                  id: String(mid || ''),
                  authorId,
                  authorName,
                  atts,
                  content: (fiber && typeof fiber.content === 'string') ? fiber.content : '',
                  text: (el.innerText || '').slice(0, 4000),
                });
              });
              infos.sort((a, b) => {
                try {
                  const ai = BigInt(a.id || '0');
                  const bi = BigInt(b.id || '0');
                  return ai < bi ? -1 : ai > bi ? 1 : 0;
                } catch (e) {
                  return String(a.id).localeCompare(String(b.id));
                }
              });
              const tid = String(threadId || '');
              const foundStarter = infos.find(m => m.id && tid && m.id === tid) || null;
              const starterMissing = !!(tid && !foundStarter);
              const starter = foundStarter || (!tid ? (infos[0] || null) : null);
              const authorId = starter ? (starter.authorId || '') : '';
              const authorName = starter ? (starter.authorName || '') : '';
              const authorMsgs = [];
              infos.forEach(m => {
                if (authorMsgs.length >= limit) return;
                let same = false;
                if (authorId && m.authorId) same = m.authorId === authorId;
                else if (authorName && m.authorName) same = m.authorName === authorName;
                if (same) authorMsgs.push(m);
              });
              const cover = starter ? dedupe(starter.atts || []) : [];
              const coverUrls = new Set(cover.map(x => x.url));
              const floor = [];
              authorMsgs.forEach(m => {
                if (starter && m.id && m.id === starter.id) return;
                (m.atts || []).forEach(a => {
                  if (a.url && !coverUrls.has(a.url)) floor.push(a);
                });
              });
              const authorPosts = authorMsgs.map(m => ({
                messageId: m.id || '',
                text: String((m.content && String(m.content).trim()) ? m.content : (m.text || '')).slice(0, 4000),
              }));
              const firstText = starter ? (starter.text || '') : '';
              const allText = authorMsgs.map(m => m.text || '').join('\\n').slice(0, 24000);
              return {
                firstText,
                allText,
                cover,
                floor: dedupe(floor),
                pin: [],
                msgCount: msgs.length,
                authorId: authorId || authorName,
                authorName: authorName || '',
                authorMsgCount: authorMsgs.length,
                authorPosts,
                starterMissing,
                messages: infos.map(m => ({
                  id: m.id || '',
                  authorId: m.authorId || '',
                  authorName: m.authorName || '',
                  content: m.content || '',
                  text: m.text || '',
                })),
              };
            }""",
            {"threadId": thread_id or "", "limit": int(limit or AUTHOR_FIRST_POSTS)},
        )
        if isinstance(data, dict):
            empty.update(data)
            selected = select_origin_from_messages(
                data.get("messages") or [],
                thread_id,
                floor_limit=ORIGIN_FIRST_FLOORS,
                post_limit=limit or AUTHOR_FIRST_POSTS,
            )
            empty["starterMissing"] = bool(selected.get("starterMissing"))
            empty["originFloorPreview"] = selected.get("floorPreview") or []
            empty["originFloorCount"] = int(selected.get("floorCount") or 0)
            if selected.get("starterMissing"):
                empty["authorId"] = ""
                empty["authorName"] = ""
                empty["authorPosts"] = []
                empty["authorMsgCount"] = 0
            else:
                empty["authorId"] = selected.get("authorId") or ""
                empty["authorName"] = selected.get("authorName") or ""
                empty["authorPosts"] = selected.get("authorPosts") or []
                empty["authorMsgCount"] = int(selected.get("authorMsgCount") or 0)
            return empty
    except Exception as e:
        print(f"  extract_author_early_context: {e}")
    return empty


def thread_snowflake(url: str) -> str:
    """论坛帖 thread id：channels/<guild>/<thread>[/<message>] 取第 2 个雪花。"""
    parts = [p for p in urlparse(normalize_discord_url(url or "")).path.split("/") if p]
    if len(parts) >= 3 and parts[0] == "channels":
        return parts[2]
    return parts[-1] if parts else ""


RE_DISCORD_CHANNEL = re.compile(
    r"https?://(?:www\.)?(?:discord|discordapp)\.com/channels/(\d+)/(\d+)(?:/(\d+))?",
    re.I,
)


def parse_discord_ids(url: str) -> tuple[str, str, str]:
    """discord.com/channels/<guild>/<thread>[/<message>] → (guild, thread, message).

    也识别过时的 /channels/<guild>/<parentForum>/<threadId>（父论坛 id 在 FORUM_PARENT_IDS）。
    """
    parts = [p for p in urlparse(normalize_discord_url(url or "")).path.split("/") if p]
    if len(parts) >= 3 and parts[0] == "channels":
        guild, mid = parts[1], parts[2]
        msg = parts[3] if len(parts) >= 4 else ""
        if msg and mid in FORUM_PARENT_IDS:
            return guild, msg, ""
        return guild, mid, msg
    return "", "", ""


def starter_message_url(thread_url: str) -> str:
    guild, thread, _ = parse_discord_ids(thread_url)
    if guild and thread:
        return f"https://discord.com/channels/{guild}/{thread}/{thread}"
    return normalize_discord_url(thread_url or "")


def canonicalize_media_url(url: str) -> str:
    """media 代理会转码并丢掉 PNG chara/ccv3；改回 cdn 原图并去掉缩放参数（保留签名）。"""
    if not url:
        return url
    try:
        p = urlparse(url)
    except Exception:
        return url
    host = p.netloc
    if host.lower() == "media.discordapp.net":
        host = "cdn.discordapp.com"
    q = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if k.lower() not in {"width", "height", "format", "quality"}
    ]
    return urlunparse((p.scheme or "https", host, p.path, p.params, urlencode(q), p.fragment))


def is_message_png_url(url: str) -> bool:
    """搜楼只用消息里的 PNG（去掉 media 缩放参数后看路径）。"""
    raw = canonicalize_media_url((url or "").strip())
    if not raw:
        return False
    try:
        path = urlparse(raw).path.lower()
    except Exception:
        path = raw.lower().split("?", 1)[0]
    return path.endswith(".png")


def is_useful_hop(origin_url: str, dest_url: str) -> bool:
    """其它帖，或同一帖里不同消息（v2.0 常是后楼消息跳转），都算有效一跳。"""
    _og, oc, om = parse_discord_ids(origin_url)
    _dg, dc, dm = parse_discord_ids(dest_url)
    if not dc:
        return False
    if oc and dc != oc:
        return True
    if dm and dm not in {oc, om, dc}:
        return True
    return False



def extract_jumps_from_texts(thread_url: str, *texts: str) -> list[str]:
    """从已收集正文/React content 抽取「最新卡链接 / v2.0」discord 跳转。"""
    found: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if not text:
            continue
        if not RE_LATEST_JUMP.search(text):
            continue
        for m in RE_DISCORD_CHANNEL.finditer(text):
            href = normalize_discord_url(m.group(0))
            if href in seen or not is_useful_hop(thread_url, href):
                continue
            seen.add(href)
            found.append(href)
            print(f"  jump candidate: {href} label='text/react'")
    return found


def protect_no_resource_visible(page) -> bool:
    """/下载 后 bot 明确「暂无资源」——真实缺失，不是下拉/UI 故障。"""
    try:
        t = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 20000)") or ""
        if t and RE_NO_RESOURCE.search(t):
            return True
    except Exception:
        pass
    try:
        for label in ("暂无资源", "还没有可下载的资源", "没有可下载的资源", "暂无可下载"):
            if page.get_by_text(label, exact=False).count() > 0:
                return True
    except Exception:
        pass
    return False


def _protect_bot_status(page) -> str:
    """当前 protect 相关 UI：no_resource / delivery / version_ui / password / none。"""
    if protect_no_resource_visible(page):
        return "no_resource"
    try:
        if page.get_by_text("角色卡下载", exact=False).count() > 0:
            return "delivery"
    except Exception:
        pass
    if _version_ui_visible(page):
        return "version_ui"
    if password_ui_visible(page):
        return "password"
    return "none"


def scroll_thread_load_messages(page, rounds: int = FLOOR_SCROLL_ROUNDS) -> int:
    """反复滚动帖内消息列表，让更早/更晚楼层进入 DOM（含虚拟列表）。"""

    def _count() -> int:
        try:
            return int(
                page.evaluate(
                    """() => document.querySelectorAll(
                      'li[id^="chat-messages-"], li[class*="messageListItem"]'
                    ).length"""
                )
                or 0
            )
        except Exception:
            return 0

    def _scroll(dir_: str) -> None:
        try:
            page.evaluate(
                """(dir) => {
                  const candidates = [
                    document.querySelector('ol[data-list-id="chat-messages"]'),
                    document.querySelector('[class*="scrollerInner"]'),
                    document.querySelector('[class*="messagesWrapper"]'),
                    document.querySelector('main[class*="chat"]'),
                  ].filter(Boolean);
                  let start = candidates[0] || document.body;
                  let scroller = start;
                  while (scroller && scroller !== document.documentElement) {
                    const st = window.getComputedStyle(scroller);
                    const oy = st.overflowY;
                    if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay')
                        && scroller.scrollHeight > scroller.clientHeight + 8) {
                      break;
                    }
                    scroller = scroller.parentElement;
                  }
                  if (!scroller) scroller = document.scrollingElement || document.body;
                  if (dir === 'up') scroller.scrollTop = 0;
                  else scroller.scrollTop = scroller.scrollHeight;
                }""",
                dir_,
            )
        except Exception:
            pass

    last = _count()
    for i in range(max(2, rounds)):
        _scroll("up")
        _pace(page, PACE_SCROLL_MS)
        n = _count()
        if n > last:
            last = n
        if i % 2 == 1:
            _scroll("down")
            _pace(page, PACE_SCROLL_MS)
            n = _count()
            if n > last:
                last = n
    _scroll("up")
    _pace(page, PACE_SCROLL_MS)
    last = max(last, _count())
    print(f"  scroll_thread: loaded_msgs≈{last}")
    return last


def _att_url(att: dict) -> str:
    return (att.get("url") or "").strip()


def merge_atts(*groups: list) -> list[dict]:
    seen: dict[str, dict] = {}
    for group in groups:
        for att in group or []:
            u = _att_url(att)
            if u and u not in seen:
                seen[u] = att
    return list(seen.values())


def filter_message_pngs(atts: list | None) -> list[dict]:
    """只保留消息里的 PNG 附件。"""
    out: list[dict] = []
    seen: set[str] = set()
    for att in atts or []:
        url = canonicalize_media_url(_att_url(att))
        if not url or url in seen or not is_message_png_url(url):
            continue
        seen.add(url)
        item = dict(att)
        item["url"] = url
        out.append(item)
    return out


def score_floor_att(att: dict) -> int:
    url = (_att_url(att) or "").lower()
    name = (att.get("name") or "").lower()
    w = int(att.get("w") or 0)
    h = int(att.get("h") or 0)
    score = 0
    if ".png" in url or ".png" in name or url.endswith(".png"):
        score += 200
    if any(x in url or x in name for x in [".json", ".charx"]):
        score += 80
    if any(x in url for x in [".webp", ".jpg", ".jpeg", ".gif"]) and ".png" not in url:
        score -= 80
    if "/avatars/" in url or "/embed/avatars/" in url:
        score -= 200
    area = w * h
    if area >= 400 * 400:
        score += 40
    elif area >= 200 * 200:
        score += 15
    if any(k in name for k in ["卡", "card", "chara"]):
        score += 20
    kind = (att.get("kind") or "").lower()
    if kind in {"img", "embed", "bare"}:
        score += 60
    return score



def open_thread_starter(page, thread_url: str) -> None:
    """论坛帖虚拟列表常只留楼尾。跳到起始楼（threadId == 首条消息 id），收作者原帖卡图和跳转。

    收楼期间不要点「跳转至当前」，那会回到最新楼、把起始楼卸出 DOM。
    """
    target = starter_message_url(thread_url)
    starter_id = parse_discord_ids(thread_url)[1]
    visible = False
    try:
        visible = bool(
            page.evaluate(
                """(sid) => !!(sid && document.getElementById('chat-messages-' + sid + '-' + sid))""",
                starter_id,
            )
        )
    except Exception:
        visible = False
    if visible:
        return
    nav_state = getattr(page, "_starter_nav_state", None)
    if isinstance(nav_state, dict) and int(nav_state.get("navs") or 0) >= 2:
        print("  skip further starter jumps (already tried 2)")
        return
    try:
        if isinstance(nav_state, dict):
            nav_state["navs"] = int(nav_state.get("navs") or 0) + 1
        print(f"  跳到帖子起始楼 {target}")
        page.goto(target, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2000)
        dismiss_channel_gates(page)
        _pace(page, PACE_CLICK_MS)
    except Exception as e:
        print(f"  open_thread_starter: {e}")


def collect_react_thread_meta(page) -> list[dict]:
    """从 React fiber 取可见消息的 raw content 和 attachments（提及芯片往往没有 href）。"""
    try:
        rows = page.evaluate(
            """() => {
              const out = [];
              const msgs = document.querySelectorAll('li[id^="chat-messages-"], li[class*="messageListItem"]');
              const fiberKey = (el) => Object.keys(el).find(k => k.startsWith('__reactFiber') || k.startsWith('__reactInternalInstance'));
              const findMsg = (el) => {
                const k = fiberKey(el);
                let n = k ? el[k] : null;
                for (let d = 0; n && d < 30; n = n.return, d++) {
                  const p = n.memoizedProps || n.pendingProps;
                  if (p && p.message && (typeof p.message.content === 'string' || p.message.attachments)) {
                    return p.message;
                  }
                }
                return null;
              };
              msgs.forEach(el => {
                const m = findMsg(el);
                if (!m) return;
                const atts = (m.attachments || []).map(a => ({
                  url: a.url || a.proxy_url || '',
                  name: a.filename || a.name || '',
                  kind: 'react-att',
                }));
                out.push({
                  id: m.id || '',
                  channel_id: m.channel_id || '',
                  content: m.content || '',
                  attachments: atts,
                });
              });
              return out;
            }"""
        ) or []
    except Exception as e:
        print(f"  collect_react_thread_meta: {e}")
        rows = []
    return rows if isinstance(rows, list) else []



def _scroll_thread_viewport(page, direction: int) -> None:
    """Scroll the current message list to load adjacent messages."""
    try:
        page.evaluate(
            """direction => {
              const candidates = [
                document.querySelector('ol[data-list-id="chat-messages"]'),
                document.querySelector('[class*="scrollerInner"]'),
                document.querySelector('[class*="messagesWrapper"]'),
                document.querySelector('main[class*="chat"]'),
              ].filter(Boolean);
              let start = candidates[0] || document.body;
              let scroller = start;
              while (scroller && scroller !== document.documentElement) {
                const st = window.getComputedStyle(scroller);
                const oy = st.overflowY;
                if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay')
                    && scroller.scrollHeight > scroller.clientHeight + 8) {
                  break;
                }
                scroller = scroller.parentElement;
              }
              if (!scroller) scroller = document.scrollingElement || document.body;
              scroller.scrollTop += direction * Math.max(scroller.clientHeight * 0.8, 240);
            }""",
            direction,
        )
    except Exception:
        pass


def _scroll_thread_down_a_viewport(page) -> None:
    _scroll_thread_viewport(page, 1)


def load_thread_first_floors(page, thread_url: str, floors: int = ORIGIN_FIRST_FLOORS) -> int:
    """Return to the starter, then load only the first N floors. Do not scan the whole thread."""
    thread_url = canonicalize_thread_url(thread_url or "")
    if not thread_url:
        return 0
    open_thread_starter(page, thread_url)
    starter_id = parse_discord_ids(thread_url)[1] or thread_snowflake(thread_url)
    last = -1
    stagnant = 0
    loaded = 0
    for _ in range(8):
        try:
            state = page.evaluate(
                """({sid}) => {
                  const msgs = Array.from(document.querySelectorAll(
                    'li[id^="chat-messages-"], li[class*="messageListItem"]'
                  ));
                  const ids = [];
                  msgs.forEach(el => {
                    const id = el.id || '';
                    const m = id.match(/^chat-messages-(\\d+)-(\\d+)$/);
                    if (m && m[1] === sid) ids.push(m[2]);
                  });
                  const hasStarter = !!(sid && document.getElementById('chat-messages-' + sid + '-' + sid));
                  return {count: msgs.length, hasStarter, ids};
                }""",
                {"sid": starter_id or ""},
            ) or {}
        except Exception:
            state = {}
        ids = state.get("ids") or []
        has_starter = bool(state.get("hasStarter"))
        count = len(ids)
        n_from_start = 0
        if has_starter and starter_id and starter_id in ids:
            n_from_start = len(ids) - ids.index(starter_id)
        elif has_starter:
            n_from_start = count
        loaded = max(loaded, n_from_start)
        if not has_starter:
            first = ids[0] if ids else None
            stagnant = stagnant + 1 if first == last else 0
            if stagnant >= 3:
                break
            last = first
            _scroll_thread_viewport(page, -1)
            _pace(page, PACE_SCROLL_MS)
            continue
        if n_from_start >= int(floors or ORIGIN_FIRST_FLOORS):
            return n_from_start
        _scroll_thread_down_a_viewport(page)
        _pace(page, PACE_SCROLL_MS)
        if count == last:
            stagnant += 1
            if stagnant >= 3:
                break
        else:
            stagnant = 0
            last = count
    print(f"  first_floors: loaded_from_starter≈{loaded} want={floors}")
    return loaded


def collect_thread_atts_scrolled(page, thread_url: str | None = None) -> dict:
    """先到起始楼，只收帖子作者前 AUTHOR_FIRST_POSTS 条消息里的 PNG。不再跟跳转。

    原帖标题和楼主发言在起始前 ORIGIN_FIRST_FLOORS 楼里采集，并在后续搜 PNG 时保持不变。
    """
    thread_id = ""
    thread_title = ""
    origin_floor_preview: list[dict] = []
    if thread_url:
        _g, thread, msg = parse_discord_ids(thread_url)
        thread_id = thread or ""
        page._starter_nav_state = {"navs": 0}
        load_thread_first_floors(page, thread_url)
        thread_title = extract_thread_title(page)
    acc_cover: list[dict] = []
    acc_floor: list[dict] = []
    texts: list[str] = []
    all_texts: list[str] = []
    max_msgs = 0
    author_id = ""
    author_name = ""
    author_posts: list[dict] = []
    author_msg_count = 0
    locked_origin = False
    stagnant = 0
    last_author_n = -1
    for i in range(6):
        if i:
            if locked_origin:
                # 起始前十楼的楼主发言已锁定；向下只为搜作者前五条里的 PNG
                scroll_thread_load_messages(page, rounds=3)
            else:
                load_thread_first_floors(page, thread_url or "")
                if not thread_title:
                    thread_title = extract_thread_title(page)
        ctx = extract_author_early_context(page, thread_id=thread_id, limit=AUTHOR_FIRST_POSTS)
        acc_cover = merge_atts(acc_cover, ctx.get("cover") or [])
        acc_floor = merge_atts(acc_floor, ctx.get("floor") or [])
        if ctx.get("firstText"):
            texts.append(ctx.get("firstText") or "")
        if ctx.get("allText"):
            all_texts.append(ctx.get("allText") or "")
        max_msgs = max(max_msgs, int(ctx.get("msgCount") or 0))
        if ctx.get("originFloorPreview") and not origin_floor_preview:
            origin_floor_preview = ctx.get("originFloorPreview") or []
        if not locked_origin and not ctx.get("starterMissing"):
            if ctx.get("authorId") or ctx.get("authorName") or ctx.get("authorPosts"):
                author_id = ctx.get("authorId") or author_id
                author_name = ctx.get("authorName") or author_name
                posts = ctx.get("authorPosts") or []
                if isinstance(posts, list):
                    author_posts = posts
                locked_origin = True
                if not thread_title:
                    thread_title = extract_thread_title(page)
        visible_author_n = count_author_messages(
            ctx.get("messages") or [], author_id, author_name
        )
        author_msg_count = max(author_msg_count, visible_author_n, int(ctx.get("authorMsgCount") or 0) if locked_origin else 0)
        if locked_origin and author_msg_count >= AUTHOR_FIRST_POSTS:
            break
        if visible_author_n == last_author_n:
            stagnant += 1
            if stagnant >= 3:
                break
        else:
            stagnant = 0
            last_author_n = visible_author_n
    acc_cover = filter_message_pngs(acc_cover)
    acc_floor = filter_message_pngs(acc_floor)
    cover_urls = {_att_url(a) for a in acc_cover}
    floor_only = [a for a in acc_floor if _att_url(a) not in cover_urls]
    first_text = max(texts, key=len) if texts else ""
    all_text = max(all_texts, key=len) if all_texts else first_text
    print(
        f"  author_first{AUTHOR_FIRST_POSTS}: png_cover={len(acc_cover)} png_floor={len(floor_only)} "
        f"author_msgs={author_msg_count} author={author_id!r} msgs≈{max_msgs}"
    )
    return {
        "firstText": first_text,
        "allText": all_text,
        "cover": acc_cover,
        "floor": floor_only,
        "pin": [],
        "msgCount": max_msgs,
        "jumps": [],
        "authorId": author_id,
        "authorName": author_name,
        "authorMsgCount": author_msg_count,
        "authorPosts": author_posts[:AUTHOR_FIRST_POSTS],
        "threadTitle": thread_title,
        "originFloorPreview": origin_floor_preview,
    }


def find_latest_card_jumps(page, thread_url: str) -> list[str]:
    """「最新卡链接 / v2.0」：a[href]、React/正文里的 discord 链接、频道提及芯片附近文本。

    同一帖的其它消息跳转也保留（v2.0 常在后楼，芯片往往没有 href）。
    """
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str, label: str = "", near: str = "") -> None:
        raw = (raw or "").strip()
        if not raw:
            return
        if raw.startswith("/") and "/channels/" in raw:
            raw = "https://discord.com" + raw
        if "/channels/" not in raw:
            return
        href = normalize_discord_url(raw)
        if href in seen:
            return
        if not is_useful_hop(thread_url, href):
            return
        blob = f"{label} {near}"
        if not RE_LATEST_JUMP.search(blob):
            return
        seen.add(href)
        found.append(href)
        print(f"  jump candidate: {href} label={(label or '')[:40]!r}")

    try:
        rows = page.evaluate(
            """() => {
              const out = [];
              document.querySelectorAll(
                'li[id^="chat-messages-"], li[class*="messageListItem"]'
              ).forEach(m => {
                const t = m.innerText || '';
                m.querySelectorAll('a[href*="/channels/"]').forEach(a => {
                  out.push({
                    href: a.href || a.getAttribute('href') || '',
                    label: (a.textContent || '').trim(),
                    near: t.slice(0, 2500),
                  });
                });
                m.querySelectorAll('span.channelMention, span[role="link"], [class*="channelMention"]').forEach(el => {
                  out.push({
                    href: el.href || el.getAttribute('href') || '',
                    label: (el.textContent || '').trim(),
                    near: t.slice(0, 2500),
                  });
                });
              });
              return out;
            }"""
        ) or []
    except Exception as e:
        print(f"  find_latest_card_jumps: {e}")
        rows = []
    for row in rows:
        near = row.get("near") or ""
        label = row.get("label") or ""
        add(row.get("href") or "", label, near)
        for m in RE_DISCORD_CHANNEL.finditer(near):
            add(m.group(0), label, near)

    for meta in collect_react_thread_meta(page):
        content = meta.get("content") or ""
        if not content:
            continue
        for m in RE_DISCORD_CHANNEL.finditer(content):
            add(m.group(0), "react-content", content[:800])

    return found



def _save_verified_att(
    context, att: dict, thread_url: str, tid: str, via: str, page=None
) -> dict | None:
    url = canonicalize_media_url((att.get("url") or "").strip())
    if not url:
        return None
    if tid and "/attachments/" in url and tid not in url:
        # Discord attachment path 未必含 thread id；仅当明显是别的频道雪花时跳过较难，放行
        pass
    rejected, why = is_rejected_url(url)
    if rejected:
        print(f"  {via} skip {url[:90]} -> {why}")
        return None
    ext = guess_ext(url, None)
    if ext in SKIP_EXT:
        print(f"  {via} skip {url[:90]} -> skip_ext:{ext}")
        return None
    if ext not in ALLOWED_EXT and "attachments" not in url and not url.lower().endswith(".png"):
        print(f"  {via} skip {url[:90]} -> ext={ext or 'unknown'}")
        return None
    result = download_one(context, url, att.get("name") or "", tid, page=page)
    if result and result.get("ok"):
        with MANIFEST.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps({"thread_url": thread_url, "via": via, **result}, ensure_ascii=False)
                + "\n"
            )
        print(f"  {via} VERIFIED {result.get('path')} card={result.get('card_name')!r}")
        return result
    if result:
        print(f"  {via} reject {url[:70]} -> {result.get('error')}")
    return None


def try_atts_verified(
    page, context, thread_url: str, atts: list[dict], *, via: str, limit: int = 8
) -> list[dict]:
    """下载一组附件 URL，仅保留 card_verify 通过的真卡。"""
    tid = thread_id_from_url(thread_url)
    saved: list[dict] = []
    seen = set()
    for att in atts:
        url = (att.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        result = _save_verified_att(context, att, thread_url, tid, via, page=page)
        if result:
            saved.append(result)
            if len(saved) >= 1:
                # 一张真卡即够
                break
        if len(seen) >= limit:
            break
    return saved


def password_ui_visible(page) -> bool:
    try:
        if page.get_by_text("请输入密码", exact=False).count() > 0:
            return True
        if page.get_by_placeholder(re.compile(r"密码|password", re.I)).count() > 0:
            return True
        if page.locator('input[type="password"]').count() > 0:
            return True
        if page.get_by_text("密码错误", exact=False).count() > 0:
            return True
    except Exception:
        pass
    return False


def try_submit_passwords(page, candidates: list[str]) -> tuple[bool, str | None]:
    """若出现密码框，按候选依次填写提交，最多 MAX_PASSWORD_TRIES。不自动点赞。"""
    cands = [c for c in (candidates or []) if c][:1]
    if not cands:
        return False, None
    if not password_ui_visible(page):
        return False, None
    for cand in cands:
        print(f"  [pwd] try {cand!r}")
        try:
            inp = None
            loc = page.locator('input[type="password"]')
            if loc.count() > 0:
                inp = loc.last
            if inp is None:
                pl = page.get_by_placeholder(re.compile(r"密码|password|口令", re.I))
                if pl.count() > 0:
                    inp = pl.last
            if inp is None:
                # modal 内普通 text input
                modal = page.locator('[role="dialog"], [class*="modal"]')
                if modal.count() > 0:
                    tin = modal.last.locator("input")
                    if tin.count() > 0:
                        inp = tin.last
            if inp is None:
                print("  [pwd] no input found")
                return False, None
            inp.click(timeout=2500)
            try:
                inp.fill("")
            except Exception:
                pass
            inp.fill(cand)
            _pace(page, PACE_BRIEF_MS)
            submitted = False
            for label in ["确认", "提交", "确定", "解锁", "继续", "OK", "Submit", "Confirm"]:
                if try_click_text(page, [label], timeout=700):
                    submitted = True
                    break
            if not submitted:
                page.keyboard.press("Enter")
            page.wait_for_timeout(1800)
            # 成功迹象
            try:
                if page.get_by_text("同意并生成", exact=False).count() > 0:
                    print(f"  [pwd] accepted {cand!r} -> 同意并生成")
                    return True, cand
                if page.get_by_text("动态溯源告知", exact=False).count() > 0:
                    print(f"  [pwd] accepted {cand!r} -> 动态溯源")
                    return True, cand
                if page.get_by_text("角色卡下载", exact=False).count() > 0:
                    print(f"  [pwd] accepted {cand!r} -> 角色卡下载")
                    return True, cand
                if page.get_by_text("密码错误", exact=False).count() > 0:
                    print(f"  [pwd] rejected {cand!r}")
                    continue
                # 密码框消失也算可能成功
                if not password_ui_visible(page):
                    print(f"  [pwd] modal closed after {cand!r}")
                    return True, cand
            except Exception:
                pass
        except Exception as e:
            print(f"  [pwd] error: {e}")
    return False, None



def load_urls(path: Path) -> list[str]:
    urls = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)
    return urls


def append_urls(path: Path, new_urls: list[str]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = set()
    if path.exists():
        existing = set(load_urls(path))
    added = 0
    with path.open("a", encoding="utf-8") as f:
        for u in new_urls:
            u = u.strip()
            if not u or u in existing:
                continue
            f.write(u + "\n")
            existing.add(u)
            added += 1
    return added


def load_progress(path: Path = PROGRESS) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return {"done": {}, "failed": {}}


def save_progress(data: dict, path: Path = PROGRESS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def migrate_progress_keys(progress: dict) -> dict:
    """把进度里的三段错误链接改成两段 /guild/threadId，并去掉 done/failed 重复。"""
    if not isinstance(progress, dict):
        return {"done": {}, "failed": {}}
    for bucket in ("done", "failed"):
        src = progress.get(bucket) or {}
        if not isinstance(src, dict):
            src = {}
        new: dict = {}
        for k, v in src.items():
            ck = canonicalize_thread_url(k)
            if ck in new and bucket == "done" and new[ck].get("ok") and not (isinstance(v, dict) and v.get("ok")):
                continue
            new[ck] = v
        progress[bucket] = new
    for k in list(progress.get("failed", {})):
        if k in progress.get("done", {}):
            progress["failed"].pop(k, None)
    return progress


def record_protect_result(progress: dict, url: str, title: str, result: dict) -> None:
    """单帖成功必须从 failed 移到 done；URL 一律写成两段论坛帖链接。"""
    migrate_progress_keys(progress)
    url = canonicalize_thread_url(url)
    for bucket in ("done", "failed", "skipped"):
        for k in list((progress.get(bucket) or {})):
            if canonicalize_thread_url(k) == url:
                progress[bucket].pop(k, None)
    if result.get("ok"):
        progress.setdefault("done", {})[url] = result
        return
    rec = {
        "error": result.get("error") or "unknown",
        "title": title or result.get("title") or "",
        "round_id": os.environ.get("CARD_SAFETY_ROUND"),
        "password_tried": result.get("password_tried") or result.get("password_candidates") or [],
        "via": result.get("via"),
    }
    if result.get("no_retry"):
        rec["no_retry"] = True
    if result.get("skip_visit"):
        rec["skip_visit"] = True
    if result.get("reason"):
        rec["reason"] = result["reason"]
    if result.get("detail"):
        rec["detail"] = result["detail"]
    if rec["error"] == "thread_archived":
        rec["no_retry"] = True
        rec["skip_visit"] = True
        rec["reason"] = rec.get("reason") or "thread_archived"
    progress.setdefault("failed", {})[url] = rec
    if rec.get("skip_visit") or rec["error"] == "thread_archived":
        progress.setdefault("skipped", {})[url] = dict(rec)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def login_only(headless: bool) -> None:
    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            headless=headless,
            viewport={"width": 1400, "height": 900},
            accept_downloads=True,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://discord.com/login", wait_until="domcontentloaded")
        print("请在打开的窗口里登录 Discord。登录进服务器后，回到终端按 Enter。")
        input()
        context.close()
        print(f"登录态已保存到 {PROFILE}")


def ensure_logged_in(page) -> None:
    page.goto("https://discord.com/channels/@me", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    if "login" in page.url:
        raise SystemExit(
            f"未登录 Discord。请先本机运行: python {Path(__file__).name} --login\n"
            f"登录态目录: {PROFILE}"
        )


def open_browser(headless: bool):
    safety.ensure_unlocked()
    headless = False  # Always preserve an inspectable headed browser.
    PROFILE.mkdir(parents=True, exist_ok=True)
    CARDS.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    REJECTED.mkdir(parents=True, exist_ok=True)
    if not PROFILE.exists() or not any(PROFILE.iterdir()):
        raise SystemExit(
            f"浏览器配置目录为空: {PROFILE}\n请先: python {Path(__file__).name} --login"
        )
    pw = sync_playwright().start()
    context = pw.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE),
        headless=headless,
        viewport={"width": 1400, "height": 900},
        accept_downloads=True,
    )
    page = context.pages[0] if context.pages else context.new_page()
    context, page = safety.guarded_browser(context, page)
    return pw, context, page


def collect_attachment_urls(page) -> list[dict]:
    items = page.evaluate(
        """() => {
          const out = [];
          const clean = (u) => {
            try {
              const url = new URL(u, location.href);
              ['width','height','format','quality'].forEach(k => url.searchParams.delete(k));
              if (url.hostname === 'media.discordapp.net') url.hostname = 'cdn.discordapp.com';
              return url.toString();
            } catch (e) { return u; }
          };
          const rejectUrl = (u) => /avatars[/]|embed[/]avatars[/]|icons[/]|emojis[/]|stickers[/]|role-icons[/]|clan-badges[/]|collectibles-shop|external[/]/i.test(u || '');
          const interesting = (u) => /cdn[.]discordapp[.]com|media[.]discordapp[.]net|[.]png(?:$|[?])|[.]json(?:$|[?])|[.]charx(?:$|[?])/i.test(u || '');
          const push = (url, name, extra) => {
            if (!url || url.startsWith('data:')) return;
            url = clean(url);
            if (!url || rejectUrl(url) || !interesting(url)) return;
            out.push(Object.assign({ url, name: name || '' }, extra || {}));
          };
          const root =
            document.querySelector('[class*="chatContent"]') ||
            document.querySelector('main[class*="chat"]') ||
            document.querySelector('[class*="messageList"]') ||
            document.querySelector('ol[data-list-id="chat-messages"]') ||
            document.querySelector('[class*="chat"]') ||
            document.body;

          root.querySelectorAll('a[href]').forEach(a => {
            const href = a.href || '';
            if (interesting(href)) push(href, a.download || a.textContent || '', {kind:'a'});
          });

          root.querySelectorAll('img').forEach(img => {
            const cands = [img.currentSrc, img.src, img.getAttribute('data-safe-src'), img.getAttribute('data-src')];
            const srcset = img.getAttribute('srcset') || '';
            srcset.split(',').forEach(part => {
              const u = part.trim().split(/[ \t]+/)[0];
              if (u) cands.push(u);
            });
            cands.forEach(u => {
              if (u) push(u, img.alt || '', {kind:'img', w: img.naturalWidth||0, h: img.naturalHeight||0});
            });
          });

          root.querySelectorAll('a[href], code, pre').forEach(el => {
            const text = (el.href || el.textContent || '').trim();
            const m = text.match(/https?:[/][/][^ \t"'<>]+[.](?:png|json|charx)(?:[?][^ \t"'<>]*)?/i);
            if (m) push(m[0], '', {kind:'bare'});
          });

          const seen = new Set();
          return out.filter(x => {
            if (seen.has(x.url)) return false;
            seen.add(x.url);
            return true;
          });
        }"""
    )
    return items or []

def format_download_error(exc: BaseException) -> str:
    """Keep Playwright's useful message; type(e).__name__ is often just 'Error'."""
    name = type(exc).__name__ or "Error"
    msg = " ".join(str(exc).split())
    prefix = name.lower() + ":"
    if msg.lower().startswith(prefix):
        msg = msg[len(prefix):].strip()
    if msg:
        return f"download_error:{name}:{msg[:400]}"
    return f"download_error:{name}"


def _is_retained_download_error(error: str | None) -> bool:
    err = str(error or "")
    return err.startswith("download_error") or err.startswith("http_")


_TRANSIENT_NET_RE = re.compile(
    r"ETIMEDOUT|ECONNRESET|ConnectionReset|ConnectionError|Timeout|10054|"
    r"ERR_HTTP2|ERR_CONNECTION|ERR_NETWORK|ERR_TIMED_OUT|ERR_SOCKET|"
    r"Read timed out|ConnectTimeout|aborted",
    re.I,
)


def _is_transient_network_error(error: str | None) -> bool:
    err = str(error or "")
    if not err or err.startswith("http_"):
        return False
    return bool(_TRANSIENT_NET_RE.search(err))


def delivery_result_ok(saved: dict | None) -> bool:
    """try_save may return a failed download_error dict; only success should short-circuit."""
    return bool(saved and saved.get("ok"))


def _raw_playwright_context(context):
    raw = context
    for _ in range(4):
        nxt = getattr(raw, "_raw", None)
        if nxt is None or nxt is raw:
            break
        raw = nxt
    return raw


def _browser_cookie_header(context, url: str) -> str:
    raw = _raw_playwright_context(context)
    try:
        cookies = raw.cookies([url])
    except Exception:
        cookies = []
    parts = []
    for cookie in cookies or []:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        if not name:
            continue
        parts.append(f"{name}={cookie.get('value') or ''}")
    return "; ".join(parts)


def _http_get_bytes_requests(context, url: str, prior_err: str) -> tuple[bytes | None, str]:
    """Same URL via requests + the browser cookie jar. Not a URL retry after HTTP 403."""
    try:
        import requests
    except Exception as exc:
        return None, f"{prior_err}|fallback:{format_download_error(exc)}"
    headers = {
        "Referer": "https://discord.com/",
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    cookie_header = _browser_cookie_header(context, url)
    if cookie_header:
        headers["Cookie"] = cookie_header
    try:
        resp = requests.get(url, headers=headers, timeout=(6, 45), allow_redirects=True)
    except Exception as exc:
        return None, f"{prior_err}|fallback:{format_download_error(exc)}"
    safety.check_http(resp.status_code, resp.url or url, headers=resp.headers)
    if resp.status_code >= 400:
        return None, f"http_{resp.status_code}"
    ctype = (resp.headers.get("content-type") or "").lower()
    print(f"  download fallback after {prior_err}")
    return resp.content, ctype


def _http_get_bytes_in_page(page, url: str, prior_err: str) -> tuple[bytes | None, str]:
    """Same URL through the headed page fetch. Not a URL rewrite after HTTP 403."""
    if page is None:
        return None, prior_err
    try:
        payload = page.evaluate(
            """async (url) => {
              const ctrl = new AbortController();
              const timer = setTimeout(() => ctrl.abort(), 40000);
              try {
                const r = await fetch(url, {
                  credentials: 'include',
                  signal: ctrl.signal,
                  referrer: 'https://discord.com/',
                });
                if (!r.ok) return { ok: false, status: r.status };
                const buf = await r.arrayBuffer();
                const bytes = new Uint8Array(buf);
                const chunk = 0x8000;
                let binary = '';
                for (let i = 0; i < bytes.length; i += chunk) {
                  binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                }
                return { ok: true, ctype: r.headers.get('content-type') || '', b64: btoa(binary) };
              } catch (e) {
                return { ok: false, error: String((e && e.message) || e) };
              } finally {
                clearTimeout(timer);
              }
            }""",
            url,
        )
    except Exception as exc:
        return None, f"{prior_err}|page:{format_download_error(exc)}"
    if not isinstance(payload, dict) or not payload.get("ok"):
        if isinstance(payload, dict) and payload.get("status"):
            return None, f"http_{payload.get('status')}"
        err = (payload or {}).get("error") if isinstance(payload, dict) else "page_fetch_failed"
        return None, f"{prior_err}|page:download_error:{err}"
    try:
        import base64
        body = base64.b64decode(payload.get("b64") or "")
    except Exception as exc:
        return None, f"{prior_err}|page:{format_download_error(exc)}"
    if not body:
        return None, f"{prior_err}|page:download_error:empty"
    print(f"  download page-fetch after {prior_err}")
    return body, (payload.get("ctype") or "").lower()


def _http_get_bytes(context, url: str, page=None, attempts: int = 2) -> tuple[bytes | None, str]:
    # Do not change the URL or retry after an HTTP rejection (403/4xx).
    # Transient connect/reset errors may retry the same URL, then try a headed page fetch.
    parsed = urlparse(url)
    cdn_first = (page is not None and parsed.scheme == "https"
                 and parsed.netloc.lower() == "cdn.discordapp.com"
                 and parsed.path.startswith("/attachments/"))
    if cdn_first:
        body, outcome = _http_get_bytes_requests(context, url, "discord_cdn")
        if body is not None or not _is_transient_network_error(outcome):
            return body, outcome
        attempts = 1  # One alternate transport on the same URL.
    last = ""
    tries = max(1, int(attempts or 1))
    for i in range(tries):
        try:
            resp = context.request.get(
                url,
                timeout=45000,
                headers={"Referer": "https://discord.com/", "Accept": "*/*"},
            )
            if not resp.ok:
                return None, f"http_{resp.status}"
            return resp.body(), (resp.headers.get("content-type") or "").lower()
        except Exception as e:
            if isinstance(e, (safety.SafetySkip, safety.RoundStopped, safety.ThreadArchived)):
                raise
            first = format_download_error(e)
            print(f"  playwright request.get failed: {first}")
            if cdn_first:
                return None, first
            body, ctype = _http_get_bytes_requests(context, url, first)
            if body is not None:
                return body, ctype
            last = ctype or first
            if str(ctype or "").startswith("http_"):
                return None, ctype
            if i + 1 < tries and _is_transient_network_error(last):
                print(f"  download retry {i+2}/{tries} same URL after transient error")
                time.sleep(3)
                continue
            break
    if page is not None and _is_transient_network_error(last):
        body, ctype = _http_get_bytes_in_page(page, url, last)
        if body is not None:
            return body, ctype
        last = ctype or last
    return None, last



def download_one(context, url: str, suggested_name: str, thread_id: str, page=None) -> dict | None:
    url = canonicalize_media_url(url)
    rejected, why = is_rejected_url(url)
    if rejected:
        return {"ok": False, "url": url, "error": why}

    if not safety.claim_asset(url):
        return {"ok": False, "error": "asset_already_attempted_no_retry"}
    png_hint = guess_ext(url) == ".png" or suggested_name.lower().endswith(".png")
    if png_hint:
        safety.add_thread_metric("png_attempts")
    body, ctype = _http_get_bytes(context, url, page=page)
    if body is None:
        if _is_transient_network_error(ctype):
            safety.release_asset(url)
        return {"ok": False, "url": url, "error": ctype or "download_error"}
    ext = guess_ext(url, ctype)
    if not png_hint and (ext == ".png" or body.startswith(b"\x89PNG")):
        safety.add_thread_metric("png_attempts")

    if ext in SKIP_EXT:
        return {"ok": False, "url": url, "error": f"skip {ext}"}

    if not ext:
        if body.startswith(b"\x89PNG"):
            ext = ".png"
        else:
            try:
                text = body[:200].decode("utf-8", errors="ignore").lstrip()
                if text.startswith("{") or text.startswith("["):
                    ext = ".json"
            except Exception:
                pass
    if ext not in ALLOWED_EXT:
        return {"ok": False, "url": url, "error": f"unsupported ext={ext or 'unknown'} ctype={ctype}"}

    v = verify_bytes(body, hint_ext=ext)
    # media 转码或带 format/width 的图常丢掉 chara；换原 CDN 再验一次，不把转码失败当“一定不是卡”
    if not v.get("ok") and v.get("reason") in {"chunk_not_character_json", "no_card_chunk"}:
        alt = canonicalize_media_url(url)
        if alt != url:
            print(f"  retry original CDN after {v.get('reason')}")
            body2, ctype2 = _http_get_bytes(context, alt)
            if body2:
                ext2 = guess_ext(alt, ctype2) or ext
                v2 = verify_bytes(body2, hint_ext=ext2)
                if v2.get("ok"):
                    url, body, ctype, ext, v = alt, body2, ctype2, ext2, v2
    digest = sha256_bytes(body)
    short = digest[:16]
    raw_name = suggested_name.strip() or (v.get("name") if v.get("ok") else "") or Path(urlparse(url).path).name or "card"
    raw_name = re.sub(r"[^\w.\u4e00-\u9fff-]+", "_", str(raw_name))[:80] or "card"
    if not raw_name.lower().endswith(ext):
        raw_name = f"{raw_name}{ext}"

    out_name = f"{thread_id}_{short}_{raw_name}"
    out_path = CARDS / out_name

    if not v.get("ok"):
        # 落盘后移入 rejected
        tmp = CARDS / out_name
        if not tmp.exists():
            tmp.write_bytes(body)
        dest = reject_path(tmp, REJECTED, str(v.get("reason") or "verify_fail"))
        return {
            "ok": False,
            "url": url,
            "error": f"verify_fail:{v.get('reason')}",
            "rejected": str(dest),
            "verify": v,
        }

    if out_path.exists():
        return {
            "ok": True,
            "path": str(out_path),
            "deduped": True,
            "url": url,
            "card_name": v.get("name"),
            "verify_keys": v.get("keys"),
        }

    out_path.write_bytes(body)
    safety.note_verified_card(digest)
    return {
        "ok": True,
        "path": str(out_path),
        "sha256": digest,
        "bytes": len(body),
        "url": url,
        "name": out_name,
        "card_name": v.get("name"),
        "verify_keys": v.get("keys"),
    }


def thread_id_from_url(url: str) -> str:
    _g, thread, _m = parse_discord_ids(url)
    if thread:
        return thread
    parts = [p for p in urlparse(url).path.split("/") if p]
    return parts[-1] if parts else hashlib.sha1(url.encode()).hexdigest()[:12]


def normalize_discord_url(url: str) -> str:
    url = url.strip()
    url = url.replace("https://discordapp.com/", "https://discord.com/")
    url = url.replace("http://discord.com/", "https://discord.com/")
    return url.split("?")[0].rstrip("/")


def canonicalize_thread_url(url: str) -> str:
    """论坛帖链接必须是 /channels/{guild}/{threadId}，中间不插父论坛频道 id。"""
    url = normalize_discord_url(url or "")
    guild, thread, _msg = parse_discord_ids(url)
    if guild and thread:
        return f"https://discord.com/channels/{guild}/{thread}"
    return url



def _snowflake_int(mid: str) -> int:
    try:
        return int(str(mid or "0"))
    except ValueError:
        return 0


def is_browser_tab_title(text: str) -> bool:
    """Reject Discord browser-tab labels such as 'Discord' or '(2) Discord'."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return True
    return re.fullmatch(r"(?:\(\d+\)\s*)?discord", t, flags=re.I) is not None


def is_channel_label_title(text: str) -> bool:
    """Reject parent-channel names such as '💃︱女性向' or '📄丨纯文字'."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return True
    # This community uses ︱/丨 in channel names and ｜ in forum post titles.
    if re.search(r"[︱丨]", t) and "｜" not in t:
        return True
    return False


def polish_thread_title(text: str) -> str:
    """Strip channel header chrome such as '文字频道 … 子区:' and trailing '搜索 …'."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return ""
    if re.search(r"子区[:：]", t):
        t = re.split(r"子区[:：]", t)[-1].strip()
    t = re.split(r"\s+搜索\s+", t, maxsplit=1)[0].strip()
    idx = t.find("【")
    if idx > 0:
        t = t[idx:].strip()
    return t


def sanitize_thread_title(text: str) -> str:
    t = polish_thread_title(text)
    if not t or is_browser_tab_title(t) or is_channel_label_title(t):
        return ""
    return t[:500]


def choose_thread_title(candidates, document_title: str = "") -> str:
    """Pick the first usable thread-header title. Never use document.title / the tab label."""
    _ = document_title
    seen: set[str] = set()
    for raw in candidates or []:
        title = sanitize_thread_title(raw)
        if not title or title in seen:
            continue
        seen.add(title)
        return title
    return ""


def sort_messages_by_id(messages) -> list[dict]:
    infos = [m for m in (messages or []) if isinstance(m, dict)]
    infos.sort(key=lambda m: (_snowflake_int(m.get("id") or ""), str(m.get("id") or "")))
    return infos


def message_is_author(msg: dict, author_id: str, author_name: str) -> bool:
    if author_id and msg.get("authorId"):
        return str(msg.get("authorId")) == str(author_id)
    if author_name and msg.get("authorName"):
        return str(msg.get("authorName")) == str(author_name)
    return False


def count_author_messages(messages, author_id: str, author_name: str) -> int:
    return sum(1 for m in (messages or []) if isinstance(m, dict) and message_is_author(m, author_id, author_name))


def select_origin_from_messages(
    messages,
    thread_id: str = "",
    floor_limit: int = ORIGIN_FIRST_FLOORS,
    post_limit: int = AUTHOR_FIRST_POSTS,
) -> dict:
    """From the first `floor_limit` messages in time order, take up to `post_limit` OP texts.

    The OP is the thread starter (message id == thread id). If that starter is not in the
    first-floor window, do not guess a mid-thread speaker. Empty texts are skipped.
    """
    infos = sort_messages_by_id(messages)
    floor_limit = int(floor_limit or ORIGIN_FIRST_FLOORS)
    post_limit = int(post_limit or AUTHOR_FIRST_POSTS)
    tid = str(thread_id or "").strip()
    window = infos[:floor_limit]
    floor_preview = []
    for m in window:
        text = str((m.get("content") or "").strip() or (m.get("text") or "")).strip()
        floor_preview.append({
            "id": str(m.get("id") or ""),
            "authorId": str(m.get("authorId") or ""),
            "authorName": str(m.get("authorName") or ""),
            "text": text[:8000],
        })
    starter = None
    starter_missing = False
    if tid:
        for m in window:
            if str(m.get("id") or "") == tid:
                starter = m
                break
        starter_missing = starter is None
    else:
        starter = window[0] if window else None

    if starter_missing or not starter:
        return {
            "starterMissing": True if tid else (not starter),
            "authorId": "",
            "authorName": "",
            "authorMsgCount": 0,
            "authorPosts": [],
            "floorCount": len(floor_preview),
            "floorPreview": floor_preview,
        }

    author_id = str(starter.get("authorId") or "")
    author_name = str(starter.get("authorName") or "")
    raw_posts = []
    for m in window:
        if not message_is_author(m, author_id, author_name):
            continue
        text = str((m.get("content") or "").strip() or (m.get("text") or "")).strip()
        raw_posts.append({"messageId": str(m.get("id") or ""), "text": text})
    posts = normalize_author_posts(raw_posts, limit=post_limit)
    return {
        "starterMissing": False,
        "authorId": author_id or author_name,
        "authorName": author_name,
        "authorMsgCount": len(posts),
        "authorPosts": posts,
        "floorCount": len(floor_preview),
        "floorPreview": floor_preview,
    }



def recapture_thread_origin(page, thread_url: str) -> dict:
    """Collect thread title and OP texts from the first ORIGIN_FIRST_FLOORS messages only.

    Does not send slash commands, download attachments, or write workshop records.
    """
    thread_url = canonicalize_thread_url(thread_url or "")
    if not thread_url:
        return {"threadUrl": "", "threadTitle": "", "authorId": "", "authorName": "", "authorPosts": [], "starterMissing": True, "floorPreview": []}
    load_thread_first_floors(page, thread_url)
    title = extract_thread_title(page)
    thread_id = parse_discord_ids(thread_url)[1] or thread_snowflake(thread_url)
    ctx = extract_author_early_context(page, thread_id=thread_id, limit=AUTHOR_FIRST_POSTS)
    if not title:
        title = sanitize_thread_title(ctx.get("threadTitle") or "")
    origin = thread_origin_payload(thread_url, title, ctx)
    return {
        **origin,
        "starterMissing": bool(ctx.get("starterMissing")),
        "floorPreview": ctx.get("originFloorPreview") or [],
        "originFloorCount": int(ctx.get("originFloorCount") or 0),
    }


def extract_thread_title(page) -> str:
    """Thread title from the post header UI, never from the browser tab / document.title."""
    try:
        data = page.evaluate(
            """() => {
              const push = (arr, t) => {
                const s = String(t || '').replace(/\\s+/g, ' ').trim();
                if (s && s.length <= 500) arr.push(s);
              };
              const textOf = (el) => el.getAttribute('title') || el.getAttribute('aria-label') || el.innerText || el.textContent || '';
              const candidates = [];
              const selectors = [
                '[class*="forumPostTitle"]',
                '[class*="threadName"]',
                '[class*="inboxTitle"]',
                '[class*="headerTitle"]',
                '[class*="titleContainer"]',
                '[class*="threadHeader"] [class*="name"]',
                '[class*="container"][class*="header"] [class*="heading"]',
                'ol[data-list-id="chat-messages"] h1',
                '[class*="messagesWrapper"] h1',
                '[class*="titleWrapper"] h1',
                '[class*="titleWrapper"] [class*="title"]',
                '[class*="chatHeader"] h1',
                '[class*="headerBar"] h1',
                '[class*="header"] h1',
                'header h1',
                'h1',
              ];
              for (const sel of selectors) {
                document.querySelectorAll(sel).forEach(el => push(candidates, textOf(el)));
              }
              document.querySelectorAll(
                '[class*="titleWrapper"] [role="button"], [class*="titleWrapper"] span, [class*="threadHeader"] [class*="name"]'
              ).forEach(el => push(candidates, textOf(el)));
              document.querySelectorAll(
                '[class*="forumPostTitle"], [class*="threadSidebar"], [class*="chatContent"] header, [class*="container"][class*="header"], [class*="titleContainer"], [class*="messagesWrapper"]'
              ).forEach(root => {
                root.querySelectorAll('h1, h2, h3, strong, [class*="title"]').forEach(el => {
                  if (el.closest('li[id^="chat-messages-"], li[class*="messageListItem"]')) return;
                  push(candidates, textOf(el));
                });
              });
              return {candidates, documentTitle: (document.title || '').trim()};
            }"""
        )
        if isinstance(data, dict):
            return choose_thread_title(data.get("candidates") or [], data.get("documentTitle") or "")
        if isinstance(data, str):
            return choose_thread_title([data], "")
    except Exception as e:
        print(f"  extract_thread_title: {e}")
    return ""


def normalize_author_posts(posts, limit: int = AUTHOR_FIRST_POSTS) -> list[dict]:
    """Keep up to `limit` non-empty texts from the already-selected author messages."""
    out: list[dict] = []
    if not isinstance(posts, list):
        return out
    for post in posts:
        if len(out) >= int(limit or AUTHOR_FIRST_POSTS):
            break
        if isinstance(post, str):
            text, mid = post.strip(), ""
        elif isinstance(post, dict):
            text = str(post.get("text") or post.get("content") or post.get("body") or "").strip()
            mid = str(post.get("messageId") or post.get("message_id") or post.get("id") or "")
        else:
            continue
        if not text:
            continue
        item = {"text": text[:8000]}
        if mid:
            item["messageId"] = mid
        out.append(item)
    return out


def thread_origin_payload(thread_url: str, title: str, ctx: dict | None) -> dict:
    ctx = ctx or {}
    return {
        "threadUrl": canonicalize_thread_url(thread_url or ""),
        "threadTitle": (title or "").strip()[:500],
        "authorId": str(ctx.get("authorId") or ""),
        "authorName": str(ctx.get("authorName") or ""),
        "authorPosts": normalize_author_posts(ctx.get("authorPosts") or []),
    }


def origin_sidecar_path(card_path: Path | str) -> Path:
    return Path(str(card_path) + ".origin.json")


def write_origin_sidecar(card_path: Path | str, origin: dict) -> Path | None:
    path = Path(card_path)
    if not path or not origin:
        return None
    side = origin_sidecar_path(path)
    side.write_text(json.dumps(origin, ensure_ascii=False, indent=2), encoding="utf-8")
    return side


def attach_origin_metadata(result: dict, thread_url: str, title: str, ctx: dict | None) -> dict:
    """Persist origin next to verified cards and attach it to the thread result."""
    origin = thread_origin_payload(thread_url, title, ctx)
    result = dict(result or {})
    if origin.get("threadTitle"):
        result["title"] = origin["threadTitle"]
    result["origin"] = origin
    if result.get("ok"):
        for path in result.get("files") or []:
            if not path:
                continue
            try:
                write_origin_sidecar(path, origin)
            except Exception as e:
                print(f"  origin sidecar failed {path}: {e}")
    return result


# Confirmed skips only. User-named 2026-11-11 retries were removed from this list (2.24, V2.1, magic academy, Suiying).
KNOWN_PERM_FAIL = {
    "https://discord.com/channels/1134557553011998840/1428865001451421716": {
        "title": "李星河 / 双胞胎未婚夫",
        "error": "no_agree_button_no_delivery",
    },
    "https://discord.com/channels/1134557553011998840/1474604236766445578": {
        "title": "【10.4更新】你说你喜欢大哥所以和私生子二哥做了是吗？",
        "error": "thread_archived",
        "reason": "thread_archived",
        "skip_visit": True,
    },
    "https://discord.com/channels/1380075940285124724/1500124044345741342": {
        "title": "爱，死亡与大海原",
        "error": "protect_no_resource",
    },
}



def is_non_archive_http_403_record(rec) -> bool:
    """True when a progress row is a slash/channel HTTP 403, not a confirmed archive."""
    if not isinstance(rec, dict):
        return False
    if (rec.get("error") or "") == "thread_archived" or (rec.get("reason") or "") == "thread_archived":
        return False
    blob = " ".join(str(rec.get(k) or "") for k in ("error", "detail", "reason"))
    if "50083" in blob or safety.is_thread_archived_text(blob):
        return False
    return "403" in blob or "http_permission_or_auth_denied" in blob


def seed_known_skips(progress: dict | None = None) -> dict:
    """Write confirmed failures into progress without visiting them. Do not rewrite a slash/HTTP 403 row back to thread_archived."""
    progress = migrate_progress_keys(progress if isinstance(progress, dict) else load_progress(PROTECT_PROGRESS))
    progress.setdefault("done", {})
    progress.setdefault("failed", {})
    progress.setdefault("skipped", {})
    for raw, meta in KNOWN_PERM_FAIL.items():
        url = canonicalize_thread_url(raw)
        if url in progress["done"]:
            continue
        rec = {
            "error": meta.get("error") or "known_skip",
            "title": meta.get("title") or "",
            "via": None,
            "no_retry": True,
        }
        if meta.get("reason"):
            rec["reason"] = meta["reason"]
        if meta.get("skip_visit"):
            rec["skip_visit"] = True
        existing_failed = progress["failed"].get(url)
        if existing_failed is None:
            rec = dict(rec)
            rec["seeded"] = True
            progress["failed"][url] = rec
        else:
            merged = {**existing_failed, **rec}
            if meta.get("title"):
                merged["title"] = meta["title"]
            if meta.get("error") == "thread_archived":
                if is_non_archive_http_403_record(existing_failed):
                    merged["error"] = existing_failed.get("error") or merged.get("error")
                    if existing_failed.get("reason"):
                        merged["reason"] = existing_failed["reason"]
                    else:
                        merged.pop("reason", None)
                    merged["no_retry"] = bool(existing_failed.get("no_retry"))
                    merged.pop("skip_visit", None)
                    if existing_failed.get("skip_visit"):
                        merged["skip_visit"] = True
                else:
                    merged["error"] = "thread_archived"
                    merged["reason"] = "thread_archived"
                    merged["no_retry"] = True
                    merged["skip_visit"] = True
            progress["failed"][url] = merged
        failed_now = progress["failed"].get(url) or {}
        if is_non_archive_http_403_record(failed_now):
            progress.get("skipped", {}).pop(url, None)
            continue
        if rec.get("skip_visit") or failed_now.get("error") == "thread_archived":
            existing = progress["skipped"].get(url) or progress["failed"].get(url) or {}
            seeded = dict(existing)
            seeded.update(rec)
            if meta.get("title"):
                seeded["title"] = meta["title"]
            if not existing:
                seeded["seeded"] = True
            progress["skipped"][url] = seeded
    return progress


def thread_already_handled(url: str, progress: dict | None = None) -> str | None:
    """If this thread must not be attempted again, return the skip reason."""
    url = canonicalize_thread_url(url)
    if not url:
        return "empty"
    try:
        if safety.is_complete(url):
            return "already_verified_card"
    except Exception:
        pass
    progress = migrate_progress_keys(progress if isinstance(progress, dict) else {"done": {}, "failed": {}})
    if url in (progress.get("done") or {}):
        return "progress_done"
    if url in (progress.get("skipped") or {}):
        return "progress_skipped"
    if url in (progress.get("failed") or {}):
        return "progress_failed"
    if url in {canonicalize_thread_url(k) for k in KNOWN_PERM_FAIL}:
        return "known_permanent_skip"
    return None


def scan_forum_channel(channel_url: str, max_n: int, delay: float, headless: bool, urls_out: Path) -> int:
    pw, context, page = open_browser(headless)
    try:
        ensure_logged_in(page)
        skip = known_skip_urls(ODY_MANIFEST, urls_out, load_progress())
        collected = collect_channel_thread_urls(page, channel_url, max_n, delay, skip)
        added = append_urls(urls_out, collected)
        print(f"扫描到 {len(collected)} 条，新增写入 {added} 条 -> {urls_out}")
        return added
    finally:
        context.close()
        pw.stop()



def collect_channel_thread_urls(
    page, channel_url: str, max_n: int, delay: float, skip: set[str], *, metadata=None
) -> list[str]:
    """在已打开的浏览器里扫一个论坛频道，收集尚未见过的帖链接（规范成 /guild/threadId）。"""
    channel_url = canonicalize_thread_url(channel_url)
    guild_id, channel_id, _ = parse_discord_ids(channel_url)
    if not guild_id or not channel_id or max_n <= 0:
        return []
    print(f"打开频道: {channel_url}")
    page.goto(channel_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(4000)
    dismiss_channel_gates(page)
    _pace(page, PACE_COMMIT_MS)
    collected: list[str] = []
    skipped = []
    seen = set(skip)
    stagnant = 0
    while len(collected) < max_n and stagnant < 4:
        rows = page.evaluate(
            """() => Array.from(document.querySelectorAll(
              '[role="grid"] [data-grid-item-id^="forum-grid-view___card-"]'
            ), node => {
              const card = node.closest('li') || node;
              return {
                id: node.getAttribute('data-grid-item-id'),
                title: card.querySelector('h3[class*="title"], h3')?.innerText || '',
                tags: [...card.querySelectorAll('[class*="tagPill"]')].map(tag => tag.innerText || '')
              };
            })"""
        ) or []
        if not rows and not collected:
            print("当前频道未发现论坛帖子卡片，跳过")
            break
        before = len(collected)
        for row in rows:
            if not isinstance(row, dict):
                continue
            card_id = re.fullmatch(r"forum-grid-view___card-\d+-(\d{16,22})", row.get("id") or "")
            if not card_id or card_id[1] == channel_id:
                continue
            u = f"https://discord.com/channels/{guild_id}/{card_id[1]}"
            if u in seen:
                continue
            seen.add(u)
            title = (row.get("title") or "").strip()
            tags = row.get("tags") or []
            reason = skip_candidate_reason(title, tags)
            if reason:
                skipped.append((u, title, reason))
                continue
            if metadata is not None:
                metadata[u] = {"thread_url": u, "title": title, "tags": tags}
            collected.append(u)
            if len(collected) >= max_n:
                break
        if len(collected) == before:
            stagnant += 1
        else:
            stagnant = 0
        if len(collected) < max_n and stagnant < 4:
            page.mouse.wheel(0, 2400)
            page.wait_for_timeout(int(max(delay, 1.0) * 1000))
    safety.note_candidate_skips(skipped)
    print(f"  本频道新收集 {len(collected)} 帖，过滤公告等 {len(skipped)} 帖")
    return collected


def append_manifest_scan_rows(manifest_path: Path, urls: list[str], *, metadata=None) -> int:
    """把频道补搜到的帖追加进清单，标 needs_protect，供 B --from-manifest 取用。"""
    if not urls:
        return 0
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    existing = set()
    if manifest_path.exists():
        for line in manifest_path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            u = canonicalize_thread_url((row.get("thread_url") or "").strip())
            if u:
                existing.add(u)
    added = 0
    with manifest_path.open("a", encoding="utf-8") as f:
        for u in urls:
            u = canonicalize_thread_url(u)
            if not u or u in existing:
                continue
            _g, tid, _m = parse_discord_ids(u)
            candidate = (metadata or {}).get(u, {})
            row = {
                "thread_id": tid,
                "guild_id": _g,
                "thread_url": u,
                "title": candidate.get("title") or "",
                "tags": candidate.get("tags") or [],
                "source": "channel_scan",
                "needs_protect": True,
                "verified_files": [],
            }
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            existing.add(u)
            added += 1
    return added


def iter_manifest_thread_urls(manifest_path: Path) -> list[str]:
    if not manifest_path.exists():
        return []
    out: list[str] = []
    seen: set[str] = set()
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        u = canonicalize_thread_url((row.get("thread_url") or "").strip())
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def count_undone_pending(
    manifest_path: Path,
    progress: dict,
    cap: int,
    *,
    only_needs_protect: bool = True,
) -> int:
    """从清单末尾往前数尚未成功下载的待处理帖，最多 cap。"""
    if not manifest_path.exists() or cap <= 0:
        return 0
    progress = migrate_progress_keys(progress if isinstance(progress, dict) else {"done": {}, "failed": {}})
    done = progress.get("done") or {}
    seen: set[str] = set()
    n = 0
    for line in reversed(manifest_path.read_text(encoding="utf-8").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if only_needs_protect and not row.get("needs_protect", True):
            if row.get("verified_files"):
                continue
        u = canonicalize_thread_url((row.get("thread_url") or "").strip())
        if not u or u in seen or thread_already_handled(u, progress):
            continue
        seen.add(u)
        n += 1
        if n >= cap:
            break
    return n


def known_skip_urls(manifest_path: Path, urls_file: Path, progress: dict) -> set[str]:
    skip: set[str] = set()
    for u in iter_manifest_thread_urls(manifest_path):
        skip.add(u)
    if urls_file.exists():
        for u in load_urls(urls_file):
            cu = canonicalize_thread_url(u)
            if cu:
                skip.add(cu)
    progress = migrate_progress_keys(progress if isinstance(progress, dict) else {"done": {}, "failed": {}})
    for bucket in ("done", "failed"):
        for k in (progress.get(bucket) or {}):
            cu = canonicalize_thread_url(k)
            if cu:
                skip.add(cu)
    return skip


def scan_fallback_channels(
    need: int,
    *,
    delay: float,
    headless: bool,
    urls_out: Path,
    manifest_path: Path,
    progress_path: Path = PROTECT_PROGRESS,
    download_found: bool = False,
) -> int:
    """当前待下帖不够时，按 CHANNEL_FALLBACK_PRIORITY 依次扫频道补帖，直到凑够 need 条新帖。"""
    if need <= 0:
        print("待下帖已够，跳过频道补搜")
        return 0
    progress = migrate_progress_keys(load_progress(progress_path))
    skip = known_skip_urls(manifest_path, urls_out, progress)
    collected: list[str] = []
    deferred = []
    metadata = {}
    pw, context, page = open_browser(headless)
    try:
        ensure_logged_in(page)
        for ch in dict.fromkeys(CHANNEL_FALLBACK_PRIORITY):
            if len(collected) >= need or (download_found and not safety.b_work_available()):
                break
            want = need - len(collected)
            if download_found:
                want = min(want, safety.remaining())
            if want <= 0:
                break
            print(f"补搜频道 {ch} ，还需 {want} 帖")
            found = collect_channel_thread_urls(page, ch, want, delay, skip, metadata=metadata)
            for u in found:
                if u in skip:
                    continue
                skip.add(u)
                collected.append(u)
                if len(collected) >= need:
                    break
            added_u = append_urls(urls_out, found)
            added_m = append_manifest_scan_rows(manifest_path, found, metadata=metadata)
            print(f"频道补搜写入 urls+{added_u} manifest+{added_m}")
            if download_found:
                ready = []
                for u in found:
                    item = metadata.get(u) or {"thread_url": u, "title": ""}
                    (deferred if candidate_priority(item["title"]) else ready).append(item)
                if ready:
                    run_download(ready, delay, headless, force_protect=True, allow_floor_fallback=True,
                                 progress_path=progress_path, browser=(pw, context, page))
        if download_found and deferred and safety.b_work_available():
            run_download(deferred, delay, headless, force_protect=True, allow_floor_fallback=True,
                         progress_path=progress_path, browser=(pw, context, page))
    finally:
        try:
            context.close()
        finally:
            pw.stop()
    print(f"频道补搜新增 {len(collected)} 帖")
    return len(collected)


def try_click_text(page, texts: list[str], timeout: int = 2000) -> bool:
    for t in texts:
        try:
            loc = page.get_by_text(t, exact=False)
            if loc.count() > 0:
                loc.first.click(timeout=timeout)
                return True
        except Exception:
            continue
    return False


def _gate_modal_visible(page) -> str | None:
    """若存在频道门禁弹窗，返回 kind：nsfw / spoiler / unknown；否则 None。"""
    try:
        return page.evaluate(
            """() => {
              const t = document.body.innerText || '';
              if (/有年龄限制的频道/.test(t)) return 'nsfw';
              if (/此频道可能包含剧透|是否希望查看此频道的内容|may contain spoilers/i.test(t)) return 'spoiler';
              // 仅有「继续」「返回」成对按钮的遮罩也当成 gate
              const btns = [...document.querySelectorAll('button')].map(b => (b.innerText||'').trim());
              if (btns.includes('继续') && btns.includes('返回')) return 'unknown';
              return null;
            }"""
        )
    except Exception:
        return None


def dismiss_spoiler_gate(page) -> bool:
    """剧透警告：「此频道可能包含剧透…」→ 只点蓝色「继续」，绝不点「返回」。"""
    kind = _gate_modal_visible(page)
    if kind not in ("spoiler", "unknown", None):
        # 仍尝试：文案可能被截断
        pass
    try:
        has = page.evaluate(
            """() => /此频道可能包含剧透|是否希望查看此频道的内容|may contain spoilers/i.test(document.body.innerText||'')"""
        )
    except Exception:
        has = False
    if not has and kind != "unknown":
        return False
    return _click_continue_never_back(page, reason="剧透警告")


def _click_continue_never_back(page, reason: str = "门禁") -> bool:
    """只点「继续」/Continue，跳过「返回」/Go Back。"""
    clicked = False
    # 优先：可见按钮且文案恰好是继续
    for _ in range(3):
        try:
            btns = page.locator("button")
            n = min(btns.count(), 30)
            cont = None
            for i in range(n):
                b = btns.nth(i)
                try:
                    if not b.is_visible():
                        continue
                    t = (b.inner_text(timeout=400) or "").strip()
                except Exception:
                    continue
                if t in ("返回", "Go Back", "Back", "取消", "Cancel"):
                    continue
                if t in ("继续", "Continue") or t == "Continue":
                    cont = b
                    break
            if cont is not None:
                cont.click(timeout=3000)
                _pace(page, PACE_COMMIT_MS)
                print(f"  已点「继续」（{reason}）")
                clicked = True
                # 若门禁还在，继续点
                if _gate_modal_visible(page):
                    continue
                break
        except Exception:
            pass
        # 文案兜底：get_by_role 精确「继续」
        try:
            loc = page.get_by_role("button", name=re.compile(r"^(继续|Continue)$"))
            if loc.count() > 0:
                loc.first.click(timeout=3000)
                _pace(page, PACE_COMMIT_MS)
                print(f"  已点「继续」（{reason}, role）")
                clicked = True
                if _gate_modal_visible(page):
                    continue
                break
        except Exception:
            pass
        break
    return clicked


def dismiss_channel_gates(page) -> bool:
    """统一处理：年龄限制 NSFW + 剧透 spoiler。只点「继续」，绝不点「返回」。"""
    clicked_any = False
    for _ in range(4):
        kind = _gate_modal_visible(page)
        if not kind:
            # 也扫一次明确剧透文案（_gate 可能因 DOM 延迟漏检）
            try:
                spoiler = page.get_by_text("此频道可能包含剧透", exact=False).count() > 0
                age = page.get_by_text("有年龄限制的频道", exact=False).count() > 0
            except Exception:
                spoiler, age = False, False
            if not spoiler and not age:
                break
            kind = "spoiler" if spoiler else "nsfw"
        reason = {"nsfw": "年龄限制频道", "spoiler": "剧透警告", "unknown": "频道门禁"}.get(kind, "门禁")
        if _click_continue_never_back(page, reason=reason):
            clicked_any = True
            _pace(page, PACE_CLICK_MS)
            continue
        break
    # 关掉可能误开的搜索面板（Escape）；门禁还在时不要 Esc（可能等同返回）
    if not _gate_modal_visible(page):
        try:
            page.keyboard.press("Escape")
            _pace(page, PACE_BRIEF_MS)
        except Exception:
            pass
    return clicked_any


def dismiss_nsfw_gate(page) -> bool:
    """兼容旧名：等同 dismiss_channel_gates（年龄限制 + 剧透）。"""
    return dismiss_channel_gates(page)


def ensure_thread_open(page, thread_url: str, title_hint: str | None = None) -> str | None:
    """先确认现有深链，帖子内容未加载时再使用原有兜底。"""
    thread_url = normalize_discord_url(thread_url)
    tid = thread_id_from_url(thread_url)
    guild, _, _ = parse_discord_ids(thread_url)
    parts = [p for p in urlparse(thread_url).path.split("/") if p]
    forum_url = thread_url
    if len(parts) >= 4 and parts[0] == "channels":
        forum_url = f"https://discord.com/channels/{parts[1]}/{parts[2]}"

    def on_thread(require_message: bool = False) -> bool:
        return page.evaluate(
            """({guild, tid, requireMessage}) => {
              const path = location.pathname.split('/').filter(Boolean);
              if (location.hostname !== 'discord.com' || !guild || !tid ||
                  path[0] !== 'channels' || path[1] !== guild) return false;
              const matches = path[2] === tid || (!requireMessage &&
                ((path.length === 4 && path[3] === tid) ||
                 (path.length === 5 && path[3] === 'threads' && path[4] === tid)));
              if (!matches) return false;
              const text = document.body.innerText || '';
              if (text.includes('有年龄限制的频道')) return false;
              if (text.includes('此频道可能包含剧透') || text.includes('是否希望查看此频道的内容')) return false;
              const visibleMessage = [...document.querySelectorAll(
                '[data-list-id="chat-messages"] [id^="chat-messages-"]'
              )].some(el => {
                if (!el.id.startsWith('chat-messages-' + tid + '-')) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && !el.closest('[aria-hidden="true"]');
              });
              if (visibleMessage || requireMessage) return visibleMessage;
              const looksForumGrid = text.includes('新帖') && (text.includes('排序') || text.includes('筛选')) && !text.includes('关注');
              if (looksForumGrid) return false;
              const hasFollow = text.includes('关注') || text.includes('已关注');
              // 回复框：帖面板底部 slate，排除顶部搜索（aria 含搜索）
              const editors = [...document.querySelectorAll('[data-slate-editor="true"], div[role="textbox"]')];
              const reply = editors.find(el => {
                const aria = (el.getAttribute('aria-label') || '') + (el.getAttribute('placeholder') || '');
                if (/搜索|Search/i.test(aria)) return false;
                const r = el.getBoundingClientRect();
                return r.width > 100 && r.y > 200;
              });
              return hasFollow && !!reply;
            }""",
            {"guild": guild, "tid": tid, "requireMessage": require_message},
        )

    if on_thread(require_message=True):
        print(f"  已确认帖子深链，跳过标题点击 url={page.url}")
        return "verified_deep_link"

    # 1) 深链页面尚未确认时，沿用标题兜底。
    page.goto(forum_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2500)
    dismiss_channel_gates(page)
    page.wait_for_timeout(2000)
    if on_thread(require_message=True):
        print(f"  已确认帖子内容，跳过标题点击 url={page.url}")
        return "verified_after_reload"

    hints = []
    if title_hint:
        # 取较有辨识度的片段
        t = re.sub(r"\s+", "", title_hint)
        if len(t) >= 12:
            hints.append(t[:18])
        hints.append(title_hint[:24])
        hints.append(title_hint[:12])
    for hint in hints:
        if not hint:
            continue
        try:
            loc = page.get_by_text(hint, exact=False)
            if loc.count() > 0:
                loc.first.click(timeout=4000)
                page.wait_for_timeout(3000)
                if on_thread():
                    print(f"  已打开帖子面板（标题 {hint!r}） url={page.url}")
                    return "title_click"
        except Exception as e:
            print(f"  标题点击失败 {hint!r}: {e}")

    # 2) 离开再深链
    try:
        page.goto("https://discord.com/channels/@me", wait_until="domcontentloaded", timeout=60000)
        _pace(page, PACE_COMMIT_MS)
    except Exception:
        pass
    page.goto(thread_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2500)
    if dismiss_channel_gates(page):
        _pace(page, PACE_COMMIT_MS)
        page.goto(thread_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
    if on_thread():
        print(f"  已进入帖子（深链） url={page.url}")
        return "deep_link_fallback"

    # 3) /threads/ URL
    if len(parts) >= 4:
        alt = f"https://discord.com/channels/{parts[1]}/{parts[2]}/threads/{tid}"
        page.goto(alt, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
        dismiss_channel_gates(page)
        page.wait_for_timeout(1500)
        if on_thread():
            print(f"  已进入帖子（/threads/） url={page.url}")
            return "threads_path_fallback"

    if dismiss_channel_gates(page):
        print("  警告路径上点掉了门禁（继续），再等帖面板…")
        page.wait_for_timeout(2000)
        if on_thread():
            print(f"  已进入帖子（门禁后） url={page.url}")
            return "gate_fallback"
    print(f"  警告: 可能未进入帖子详情 url={page.url}")


def try_floor_verified(page, context, thread_url: str) -> list[dict]:
    """滚动后扫描全部已加载楼层附件（不限于二楼），仅保留验真卡。"""
    ctx = collect_thread_atts_scrolled(page, thread_url)
    atts = list(ctx.get("floor") or []) + list(ctx.get("cover") or [])
    if not atts:
        atts = collect_attachment_urls(page)
    atts = sorted(atts, key=score_floor_att, reverse=True)
    return try_atts_verified(page, context, thread_url, atts, via="floor", limit=16)


def try_cover_verified(page, context, thread_url: str, cover_atts: list[dict] | None = None) -> list[dict]:
    """封面即卡：优先一楼大图 PNG。"""
    atts = list(cover_atts or [])
    if not atts:
        ctx = extract_thread_share_context(page)
        atts = list(ctx.get("cover") or [])
    # 大图优先（naturalWidth 大的在前）；无尺寸的保持原序靠后
    def _key(a):
        w = int(a.get("w") or 0)
        h = int(a.get("h") or 0)
        return (-(w * h), 0 if str(a.get("url", "")).lower().endswith(".png") or ".png?" in str(a.get("url", "")).lower() else 1)

    atts = sorted(atts, key=_key)
    return try_atts_verified(page, context, thread_url, atts, via="cover")


def try_pin_verified(page, context, thread_url: str, pin_atts: list[dict] | None = None) -> list[dict]:
    """消息标注 / 置顶附件。"""
    atts = list(pin_atts or [])
    if not atts:
        ctx = extract_thread_share_context(page)
        atts = list(ctx.get("pin") or [])
    return try_atts_verified(page, context, thread_url, atts, via="pin")


def _focus_message_box(page) -> bool:
    """聚焦帖子底部消息输入框（绝不能进 Discord 顶部搜索）。"""
    # 先关掉搜索侧栏 / 弹层
    try:
        page.keyboard.press("Escape")
        _pace(page, PACE_BRIEF_MS)
        page.keyboard.press("Escape")
        _pace(page, PACE_BRIEF_MS)
    except Exception:
        pass
    # 选 y 最大、非搜索的 slate/textbox
    try:
        handle = page.evaluate_handle(
            """() => {
              const editors = [...document.querySelectorAll('[data-slate-editor="true"], div[role="textbox"]')];
              let best = null, bestY = -1;
              for (const el of editors) {
                const aria = (el.getAttribute('aria-label') || '') + (el.getAttribute('placeholder') || '');
                if (/搜索|Search/i.test(aria)) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 80 || r.height < 10) continue;
                if (r.y > bestY) { bestY = r.y; best = el; }
              }
              return best;
            }"""
        )
        el = handle.as_element()
        if el:
            el.click(timeout=3000)
            _pace(page, PACE_BRIEF_MS)
            return True
    except Exception as e:
        print(f"  focus evaluate: {e}")
    # 兜底：点窗口右下（帖面板回复区）
    try:
        vp = page.viewport_size or {"width": 1400, "height": 900}
        page.mouse.click(int(vp["width"] * 0.72), vp["height"] - 70)
        _pace(page, PACE_BRIEF_MS)
        return True
    except Exception:
        return False


def _detect_search_focus(page) -> bool:
    """判断当前是否误入 Discord 搜索（而非 slash 菜单）。"""
    try:
        return bool(
            page.evaluate(
                """() => {
                  const t = document.body.innerText || '';
                  const hasSearchPanel = !!(
                    document.querySelector('[class*="searchResults"], [class*="SearchResults"], [aria-label*="搜索"], [aria-label*="Search"]')
                  );
                  const looksLikeSearch = /条结果|搜索结果|Search Results/i.test(t);
                  const slashMenu = /符合\\s*\\/.*的命令|Commands matching/i.test(t);
                  return hasSearchPanel && looksLikeSearch && !slashMenu;
                }"""
            )
        )
    except Exception:
        return False


def _click_protect_slash_option(page, command: str = PROTECT_SLASH) -> bool:
    """在「符合 /下载 的命令」菜单里点 odysseia-protect-new 的 /下载。"""
    # 1) 描述文案最稳：获取本帖资源的下载列表
    try:
        desc = page.get_by_text("获取本帖资源的下载列表", exact=False)
        if desc.count() > 0:
            desc.first.click(timeout=2500)
            _pace(page, PACE_MENU_MS)
            print("  slash 已选(描述): 获取本帖资源的下载列表")
            return True
    except Exception:
        pass

    # 2) option 同时含 bot 名 + /下载，排除加长命令
    skip_re = re.compile(r"冲水|知识库|标记-|上传|管理")
    exact_cmd = re.compile(rf"(^|\n)\s*/?{re.escape(command)}\s*(\n|$)")
    selectors = ['[role="option"]', '[class*="autocomplete"] [class*="option"]', '[class*="option"]']
    for sel in selectors:
        try:
            opts = page.locator(sel)
            n = min(opts.count(), 24)
            for i in range(n):
                opt = opts.nth(i)
                try:
                    txt = (opt.inner_text(timeout=800) or "").strip()
                except Exception:
                    continue
                if PROTECT_BOT.lower() not in txt.lower():
                    continue
                if command not in txt:
                    continue
                if skip_re.search(txt) and not exact_cmd.search(txt):
                    continue
                # 拒绝「xxx下载yyy」这类把「下载」嵌进更长命令名、且不是独立 /下载
                first = (txt.splitlines() or [""])[0].strip()
                if first not in (f"/{command}", command) and re.search(
                    rf"/{re.escape(command)}\w+|\w+{re.escape(command)}\w+", first
                ):
                    continue
                opt.click(timeout=2500)
                _pace(page, PACE_MENU_MS)
                print(f"  slash 已选: {PROTECT_BOT} /{command}")
                return True
        except Exception:
            continue

    # 3) filter 兜底
    try:
        opt = (
            page.locator('[role="option"], [class*="option"]')
            .filter(has_text=re.compile(r"odysseia-protect", re.I))
            .filter(has_text=re.compile(re.escape(command)))
            .first
        )
        if opt.count() > 0:
            opt.click(timeout=2500)
            _pace(page, PACE_MENU_MS)
            print(f"  slash 已选(filter): protect + {command}")
            return True
    except Exception:
        pass
    return False


def _run_protect_slash(page, command: str = PROTECT_SLASH) -> None:
    """输入 /{command}，选 odysseia-protect-new，再 Enter 发送。"""
    archived, archived_ev = safety.thread_archived_state(page)
    if archived:
        raise safety.ThreadArchived(archived_ev or "thread_archived")
    dismiss_channel_gates(page)
    if not _focus_message_box(page):
        raise RuntimeError("找不到消息输入框")
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    _pace(page, PACE_BRIEF_MS)

    page.keyboard.type("/", delay=PACE_TYPE_MS)
    _pace(page, PACE_MENU_MS)
    if _detect_search_focus(page):
        print("  警告: slash 误入搜索，Esc 后重试消息框…")
        page.keyboard.press("Escape")
        _pace(page, PACE_BRIEF_MS)
        page.keyboard.press("Escape")
        _pace(page, PACE_BRIEF_MS)
        if not _focus_message_box(page):
            raise RuntimeError("slash 误入搜索且无法回到消息框")
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        page.keyboard.type("/", delay=PACE_TYPE_MS)
        _pace(page, PACE_MENU_MS)

    page.keyboard.type(command, delay=PACE_TYPE_MS)
    page.wait_for_timeout(1800)

    # 等待「符合 /下载 的命令」菜单
    for _ in range(8):
        try:
            if page.get_by_text("符合", exact=False).count() > 0:
                break
            if page.locator('[role="option"]').count() > 0:
                break
        except Exception:
            pass
        _pace(page, PACE_POLL_MS)

    clicked_opt = _click_protect_slash_option(page, command=command)
    if not clicked_opt:
        raise RuntimeError("未明确选中 protect 命令，不回车兜底、不发送普通消息")
    # 发送命令
    page.keyboard.press("Enter")
    page.wait_for_timeout(2500)
    guard = getattr(page, "_guard", None)
    if guard is not None:
        guard.check()
    archived, archived_ev = safety.thread_archived_state(page)
    if archived:
        raise safety.ThreadArchived(archived_ev or "thread_archived")


def _click_jump_to_present(page) -> bool:
    """若出现「您正在查看历史消息」横幅，点「跳转至当前」。"""
    clicked = False
    for label in ["跳转至当前", "Jump to Present", "Jump to present"]:
        try:
            btn = page.locator("button").filter(has_text=re.compile(re.escape(label))).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=2500)
                _pace(page, PACE_COMMIT_MS)
                print(f"  已点「{label}」")
                clicked = True
                break
        except Exception:
            pass
        if try_click_text(page, [label], timeout=1200):
            _pace(page, PACE_COMMIT_MS)
            print(f"  已点「{label}」(text)")
            clicked = True
            break
    return clicked


def _version_ui_visible(page) -> bool:
    """版本选择 ephemeral / 下拉是否已出现（不强制同时出现两句文案）。"""
    try:
        return bool(
            page.evaluate(
                """() => {
                  const t = document.body.innerText || '';
                  if (/版本选择/.test(t)) return true;
                  if (/请选择一个?资源版本/.test(t)) return true;
                  if (/请选择/.test(t) && /资源版本|版本进行下载/.test(t)) return true;
                  const combos = document.querySelectorAll('[role="combobox"], [aria-haspopup="listbox"]');
                  for (const c of combos) {
                    const root = c.closest(
                      'li[id^="chat-messages-"], li[class*="messageListItem"], [class*="embed"], article, [class*="container__"]'
                    ) || c.parentElement;
                    const rt = ((root && root.innerText) || '') + ' ' + (c.innerText || '')
                      + ' ' + (c.getAttribute('placeholder') || '') + ' ' + (c.getAttribute('aria-label') || '');
                    if (/版本选择|资源版本|受保护资源|请选择一个资源版本/.test(rt)) return true;
                  }
                  const opts = document.querySelectorAll('[role="option"], [role="menuitem"]');
                  let pngish = 0;
                  opts.forEach(o => {
                    const ot = o.innerText || '';
                    if (/\\.png\\b/i.test(ot)) pngish++;
                  });
                  if (pngish >= 1 && opts.length > 0 && opts.length <= 40) return true;
                  return false;
                }"""
            )
        )
    except Exception:
        return False


def _wait_version_ui(page, timeout_ms: int = 18000) -> str:
    """等待 /下载 后的 bot 反应。返回 version_ui / no_resource / delivery / none。"""
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        if protect_no_resource_visible(page):
            return "no_resource"
        st = _protect_bot_status(page)
        if st in ("no_resource", "delivery", "version_ui"):
            return st
        try:
            if page.get_by_text("请选择一个资源版本进行下载", exact=False).count() > 0:
                return "version_ui"
            if page.locator('[role="combobox"]').count() > 0 and page.get_by_text("受保护资源", exact=False).count() > 0:
                return "version_ui"
            if page.locator('[role="option"]').count() > 0 and (
                page.get_by_text("版本选择", exact=False).count() > 0
                or page.get_by_text("受保护资源", exact=False).count() > 0
            ):
                return "version_ui"
        except Exception:
            pass
        _pace(page, PACE_POLL_MS)
    if protect_no_resource_visible(page):
        return "no_resource"
    if _version_ui_visible(page):
        return "version_ui"
    try:
        if page.get_by_text("角色卡下载", exact=False).count() > 0:
            return "delivery"
    except Exception:
        pass
    return "none"


def _version_options_visible(page) -> bool:
    try:
        return page.locator('[role="option"], [role="menuitem"]').count() > 0
    except Exception:
        return False


def _open_version_dropdown(page) -> bool:
    """在「版本选择」消息范围内打开下拉，避免点到搜索/筛选 combobox。"""
    for attempt in range(1):
        try:
            clicked = page.evaluate(
                """() => {
                  const isVer = (t) => /版本选择|请选择一个?资源版本|受保护资源/.test(t || '');
                  const roots = Array.from(document.querySelectorAll(
                    'li[id^="chat-messages-"], li[class*="messageListItem"], [class*="embed"], article, [class*="container__"]'
                  ));
                  const root = [...roots].reverse().find(el => isVer(el.innerText || '')) || null;
                  const scope = root || document.body;
                  const combo = scope.querySelector('[role="combobox"], [aria-haspopup="listbox"], [aria-expanded]');
                  if (combo) { combo.click(); return 'combo'; }
                  const nodes = Array.from(scope.querySelectorAll('div,span,input,button,label'));
                  const ph = nodes.find(el => /请选择一个资源版本/.test(
                    (el.textContent || '') + ' ' + (el.getAttribute('placeholder') || '')
                  ));
                  if (ph) { ph.click(); return 'placeholder'; }
                  return null;
                }"""
            )
            _pace(page, PACE_MENU_MS)
            if _version_options_visible(page):
                print(f"  打开下拉: {clicked or 'js'} (options visible, try={attempt+1})")
                return True
            if clicked:
                print(f"  打开下拉点击了 {clicked}，但尚未见到 option（try={attempt+1}）")
        except Exception as e:
            print(f"  open dropdown js: {e}")

        for label in [
            "请选择一个资源版本进行下载",
            "请选择一个资源版本",
            "请选择",
            "选择版本",
        ]:
            try:
                loc = page.get_by_text(label, exact=False)
                if loc.count() > 0:
                    loc.last.click(timeout=3000)
                    _pace(page, PACE_MENU_MS)
                    if _version_options_visible(page):
                        print(f"  打开下拉: {label[:20]}…")
                        return True
            except Exception:
                continue
        try:
            combo = page.locator(
                'li[id^="chat-messages-"]:has-text("版本选择") [role="combobox"], '
                'li[id^="chat-messages-"]:has-text("受保护资源") [role="combobox"], '
                'li[id^="chat-messages-"]:has-text("版本选择") [aria-haspopup="listbox"]'
            ).last
            if combo.count() > 0:
                combo.click(timeout=4000)
                _pace(page, PACE_MENU_MS)
                if _version_options_visible(page):
                    print("  打开下拉: scoped combobox")
                    return True
        except Exception as e:
            print(f"  scoped combobox open: {e}")
        try:
            if _version_ui_visible(page):
                combo = page.locator('[role="combobox"], [aria-haspopup="listbox"]').last
                if combo.count() > 0:
                    combo.click(timeout=4000)
                    _pace(page, PACE_MENU_MS)
                    if _version_options_visible(page):
                        print("  打开下拉: last combobox")
                        return True
        except Exception as e:
            print(f"  combobox open: {e}")
        _pace(page, PACE_POLL_MS)
    return _version_options_visible(page)


def _confirm_version_label(page, expected: str | None) -> str | None:
    """选后读 combobox / 版本消息上的当前文案，避免键盘误选也报成功。"""
    try:
        txt = page.evaluate(
            """() => {
              const isVer = (t) => /版本选择|请选择一个?资源版本|受保护资源|角色卡下载/.test(t || '');
              const roots = Array.from(document.querySelectorAll(
                'li[id^="chat-messages-"], li[class*="messageListItem"], [class*="embed"], article'
              ));
              const root = [...roots].reverse().find(el => isVer(el.innerText || '')) || document.body;
              const combo = root.querySelector('[role="combobox"], [aria-haspopup="listbox"]');
              const ct = ((combo && (combo.innerText || combo.textContent)) || '').trim();
              return (ct || '').slice(0, 120);
            }"""
        ) or ""
    except Exception:
        txt = ""
    txt = (txt or "").strip()
    if expected and expected not in ("keyboard", "first") and expected[:20] in txt:
        return txt[:80] or expected
    if re.search(r"\.png|\.json|\.charx|版本\s*:|文件名\s*:", txt, re.I):
        return txt[:80]
    if expected and expected not in ("keyboard", "first"):
        return expected
    return None


def _select_latest_version(page) -> tuple[bool, str | None]:
    """打开版本下拉，优先选含 .png 的靠前选项。
    返回 (ok, selected_label)；未真正点到选项时返回 False（键盘兜底不再假成功）。
    """
    opened = _open_version_dropdown(page)
    if not opened:
        _pace(page, PACE_MENU_MS)
        opened = _version_options_visible(page) or _version_ui_visible(page)
    if not opened and not _version_options_visible(page):
        print("  版本下拉未能打开（无 option）")
        return False, None

    _pace(page, PACE_BRIEF_MS)

    try:
        opts = page.locator('[role="option"], [role="menuitem"]')
        n = min(opts.count(), 30)
        scored: list[tuple[int, int, str]] = []  # (score, index, text)
        png_only: list[tuple[int, int, str]] = []
        for i in range(n):
            try:
                txt = (opts.nth(i).inner_text(timeout=800) or "").strip()
            except Exception:
                continue
            if not txt:
                continue
            low = txt.lower()
            score = 0
            # 用户演示：下拉里「🔒 受保护资源」是分类标题，选项本身常带 .png；
            # 选靠前 .png 后同消息直接出「角色卡下载」CDN，不必因为 🔒 就跳过或降权。
            if ".png" in low:
                score += 200
            elif any(x in low for x in [".json", ".charx"]):
                score += 40  # 无 png 时才考虑 json/charx
            if "最新" in txt or "latest" in low or "更新" in txt:
                score += 30
            if "版本" in txt or "◆" in txt or re.search(r"\d+\.\d+", txt):
                score += 10
            if re.search(r"需要密码|请输入密码|password\s*required", txt, re.I):
                score -= 40
            if any(x in low for x in [".zip", ".txt", ".webp", ".jpg", ".jpeg", ".gif"]) and ".png" not in low:
                score -= 80
            if "心愿" in txt or "拒绝" in txt:
                score -= 100
            score += max(0, 20 - i)
            scored.append((score, i, txt[:80]))
        scored.sort(key=lambda x: (-x[0], x[1]))
        png_only = [s for s in scored if ".png" in s[2].lower()]
        if png_only:
            scored = png_only
        if scored and scored[0][0] > 0:
            best_i = scored[0][1]
            label = scored[0][2]
            clicked = False
            try:
                opts.nth(best_i).click(timeout=3000)
                clicked = True
            except Exception as e:
                print(f"  option click playwright: {e}")
                try:
                    clicked = bool(
                        page.evaluate(
                            """(i) => {
                              const opts = document.querySelectorAll('[role="option"], [role="menuitem"]');
                              if (!opts[i]) return false;
                              opts[i].click();
                              return true;
                            }""",
                            best_i,
                        )
                    )
                except Exception as e2:
                    print(f"  option click js: {e2}")
            _pace(page, PACE_COMMIT_MS)
            if clicked:
                confirmed = _confirm_version_label(page, label) or label
                print(f"  已选版本: {confirmed!r} (score={scored[0][0]})")
                return True, confirmed
        if n > 0 and not png_only:
            try:
                first_label = (opts.first.inner_text(timeout=800) or "").strip()[:80]
            except Exception:
                first_label = "first"
            try:
                opts.first.click(timeout=3000)
                _pace(page, PACE_COMMIT_MS)
                confirmed = _confirm_version_label(page, first_label) or first_label
                print(f"  已选版本: 第一项(无 png 兜底) {confirmed!r}")
                return True, confirmed or first_label
            except Exception as e:
                print(f"  first option: {e}")
    except Exception as e:
        print(f"  option pick: {e}")

    # 键盘兜底：仅当 option 列表可见，且选后能确认到 .png/版本文案才算成功
    if _version_options_visible(page):
        try:
            page.keyboard.press("ArrowDown")
            _pace(page, PACE_BRIEF_MS)
            page.keyboard.press("Enter")
            _pace(page, PACE_MENU_MS)
            confirmed = _confirm_version_label(page, None)
            if confirmed:
                print(f"  已选版本: 键盘确认 {confirmed!r}")
                return True, confirmed
            print("  键盘兜底未确认到版本标签，视为未选中")
        except Exception as e:
            print(f"  keyboard fallback: {e}")
    return False, None


def _click_agree_generate(page) -> bool:
    """只点绿色「同意并生成」，绝不点「拒绝」。"""
    # 等「动态溯源告知」出现
    for _ in range(20):
        try:
            if page.get_by_text("同意并生成", exact=False).count() > 0:
                break
            if page.get_by_text("动态溯源告知", exact=False).count() > 0:
                break
        except Exception:
            pass
        _pace(page, PACE_POLL_MS)

    for label in ["同意并生成", "同意並生成"]:
        try:
            btn = page.locator("button").filter(has_text=re.compile(f"^{re.escape(label)}$")).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=4000)
                _pace(page, PACE_COMMIT_MS)
                print(f"  已点「{label}」")
                return True
        except Exception:
            pass
        try:
            loc = page.get_by_role("button", name=re.compile(label))
            if loc.count() > 0:
                loc.first.click(timeout=4000)
                _pace(page, PACE_COMMIT_MS)
                print(f"  已点「{label}」(role)")
                return True
        except Exception:
            pass
        if try_click_text(page, [label], timeout=2500):
            # 二次确认没点到拒绝：拒绝二字不应被 exact 匹配同意并生成
            _pace(page, PACE_COMMIT_MS)
            print(f"  已点「{label}」(text)")
            return True

    # 宽松：按钮含「同意」但不含「拒绝」
    try:
        btns = page.locator("button")
        n = min(btns.count(), 40)
        for i in range(n):
            b = btns.nth(i)
            try:
                t = (b.inner_text(timeout=500) or "").strip()
            except Exception:
                continue
            if "拒绝" in t or "Reject" in t:
                continue
            if "同意" in t and ("生成" in t or "下载" in t or "下載" in t):
                b.click(timeout=3000)
                _pace(page, PACE_COMMIT_MS)
                print(f"  已点同意按钮: {t!r}")
                return True
    except Exception:
        pass
    return False


def _collect_protect_urls(page, selected_label: str | None = None) -> list[str]:
    """只从 protect 交付消息抓链，绝不扫楼内其它帖的 cdn.discordapp 附件。

    优先消息特征：角色卡下载 / 打开下载链接 / 动态溯源 / odysseia-protect-new。
    优先主机：forum.shimmerday.top、cloudflarestorage.com；
    仅当链接落在上述交付消息内时，才接受 discord attachments。
    """
    selected_fname = ""
    if selected_label:
        m = re.search(r"([\w.\-\u4e00-\u9fff]+\.(?:png|json|charx))", selected_label, re.I)
        if m:
            selected_fname = m.group(1).lower()

    payload = page.evaluate(
        """(selectedFname) => {
          const MARK = /角色卡下载|打開下載|打开下载链接|打开下載連結|辅助链接|輔助連結|SillyTavern|动态溯源|受保护资源|odysseia-protect/i;
          const HOST_OK = /forum\\.shimmerday\\.top|cloudflarestorage\\.com|r2\\.cloudflarestorage\\.com|odysseia-trace|trace-deliver/i;
          const roots = [];
          const candidates = document.querySelectorAll(
            'li[id*="chat-messages"], [class*="messageListItem"], [class*="message__"], article, [class*="embed"], [class*="container__"]'
          );
          candidates.forEach(el => {
            const t = (el.innerText || el.textContent || '');
            if (MARK.test(t)) roots.push(el);
          });
          // 若无明确交付消息，不扫整页（避免其它频道楼层 CDN）
          if (!roots.length) {
            return { urls: [], scoped: false, rootCount: 0 };
          }

          const out = [];
          const push = (u, meta) => {
            if (!u || !/^https?:/i.test(u)) return;
            out.push({ url: u, ...meta });
          };

          roots.forEach(root => {
            const rootText = root.innerText || root.textContent || '';
            const hasDelivery = /角色卡下载|打开下载链接|打开下載連結|辅助链接|SillyTavern/i.test(rootText);
            const hasProtectBot = /odysseia-protect/i.test(rootText);
            root.querySelectorAll('a[href]').forEach(a => {
              const href = a.href || '';
              const t = ((a.textContent || '') + ' ' + href);
              const isOpen = /打开下载|打開下載|下載連結|download|辅助链接|SillyTavern/i.test(t);
              const hostOk = HOST_OK.test(href);
              const isPng = /\\.(png|json|charx)(\\?|$)/i.test(href);
              const isCdnAttach = /cdn\\.discordapp\\.com\\/attachments|media\\.discordapp\\.net\\/attachments/i.test(href);
              // 交付消息内的 shimmerday/cloudflare/打开下载：一律收
              if (hostOk || isOpen) {
                push(href, { hasDelivery, hasProtectBot, isOpen, hostOk, isPng, isCdnAttach, from: 'delivery-a' });
                return;
              }
              // 仅交付消息内的 attachments，且像卡文件
              if (hasDelivery && isCdnAttach && isPng) {
                push(href, { hasDelivery, hasProtectBot, isOpen, hostOk, isPng, isCdnAttach, from: 'delivery-cdn' });
              }
            });
            // 文本里的 URL
            const ms = rootText.match(/https?:\\/\\/[^\\s"'<>]+/g) || [];
            ms.forEach(u => {
              const hostOk = HOST_OK.test(u);
              const isPng = /\\.(png|json|charx)(\\?|$)/i.test(u);
              const isCdnAttach = /cdn\\.discordapp\\.com\\/attachments|media\\.discordapp\\.net\\/attachments/i.test(u);
              if (hostOk) {
                push(u, { hasDelivery, hasProtectBot, hostOk, isPng, isCdnAttach, from: 'delivery-text' });
              } else if (hasDelivery && isCdnAttach && isPng) {
                push(u, { hasDelivery, hasProtectBot, hostOk, isPng, isCdnAttach, from: 'delivery-text-cdn' });
              }
            });
          });

          // 去重保序
          const seen = new Set();
          const urls = [];
          for (const item of out) {
            if (seen.has(item.url)) continue;
            seen.add(item.url);
            urls.push(item);
          }
          return { urls, scoped: true, rootCount: roots.length, selectedFname };
        }""",
        selected_fname,
    )

    items = payload.get("urls") or []
    if not payload.get("scoped"):
        print("  [B] collect: 未找到「角色卡下载/打开下载链接」交付消息，拒绝扫楼层 CDN")
        return []

    def rank(item: dict) -> int:
        u = item.get("url") or ""
        low = u.lower()
        score = 0
        if item.get("hostOk") or "forum.shimmerday.top" in low:
            score += 200
        if "cloudflarestorage.com" in low or "r2.cloudflarestorage.com" in low:
            score += 180
        if "/api/v1/attachments" in low:
            score += 160
        if "odysseia-trace" in low or "trace-deliver" in low:
            score += 140
        if item.get("isOpen"):
            score += 120
        if item.get("hasDelivery"):
            score += 80
        if item.get("hasProtectBot"):
            score += 40
        if selected_fname and selected_fname in low:
            score += 100
        if ".png" in low:
            score += 50
        if any(x in low for x in [".json", ".charx"]):
            score += 40
        # 同消息「角色卡下载」里的 SillyTavern CDN 是主路径之一（选 png 后常直接出现）
        if item.get("isCdnAttach") and item.get("hasDelivery"):
            score += 170
        elif item.get("isCdnAttach") and not item.get("hostOk"):
            score += 10
        if any(x in low for x in [".webp", ".jpg", ".jpeg", ".gif"]) and ".png" not in low:
            score -= 100
        if "/avatars/" in low or "/embed/avatars/" in low:
            score -= 200
        if "support.discord.com" in low:
            score -= 200
        if "/channels/" in low and "attachments" not in low:
            score -= 150
        return score

    prefer: list[str] = []
    scored_rows: list[tuple[int, str]] = []
    for item in items:
        u = item.get("url") or ""
        low = u.lower()
        if "support.discord.com" in low or low.rstrip("/").endswith("discord.com"):
            continue
        if "github.com" in low or "gitlab.com" in low or "docs.sillytavern.app" in low:
            continue
        if "/channels/" in low and "attachments" not in low and "shimmerday" not in low:
            continue
        if "/avatars/" in low or "/embed/avatars/" in low:
            continue
        if any(x in low for x in [".webp", ".jpg", ".jpeg", ".gif"]) and ".png" not in low:
            continue
        # 硬规则：非交付主机的 discord CDN，必须 hasDelivery
        is_cdn = "cdn.discordapp.com/attachments" in low or "media.discordapp.net/attachments" in low
        is_protect_host = any(
            x in low
            for x in [
                "forum.shimmerday.top",
                "cloudflarestorage.com",
                "odysseia-trace",
                "trace-deliver",
            ]
        )
        if is_cdn and not is_protect_host and not item.get("hasDelivery"):
            continue
        s = rank(item)
        if s <= 0 and not is_protect_host:
            continue
        scored_rows.append((s, u))

    scored_rows.sort(key=lambda x: -x[0])
    seen = set()
    for s, u in scored_rows:
        if u in seen:
            continue
        seen.add(u)
        prefer.append(u)
    if prefer:
        print(
            f"  [B] collect: {len(prefer)} 条交付链 (roots={payload.get('rootCount')}"
            f"{', match=' + selected_fname if selected_fname else ''})"
        )
        print(f"  [B] top: {prefer[0][:110]}")
    return prefer



def _wait_direct_png_delivery(page, selected_label: str | None, timeout_ms: int = 12000, *,
                              allow_jump: bool = False, transition_on_prompt: bool = False) -> list[str]:
    """选版本后优先等同消息「角色卡下载」+ CDN（用户演示主路径，无需同意并生成）。"""
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        if allow_jump:
            _click_jump_to_present(page)
        urls = _collect_protect_urls(page, selected_label)
        if urls:
            print("  [B] 已收集到交付链（直链路径）")
            return urls
        if protect_no_resource_visible(page):
            return []
        if transition_on_prompt and (
            page.get_by_role("button", name=re.compile(r"^同意[并並]生成$")).first.is_visible()
            or password_ui_visible(page)
        ):
            return []
        _pace(page, PACE_POLL_MS)
    return []


def try_save_delivery_urls(
    page,
    context,
    thread_url: str,
    urls: list[str],
    *,
    via: str,
    selected_label: str | None = None,
) -> dict | None:
    """下载并验真一组 protect 交付链，成功则返回结果 dict。"""
    tid = thread_id_from_url(thread_url)
    last_fail = None
    for u in (urls or [])[:5]:
        print(f"  [B] try {u[:110]}")
        result = download_one(context, u, "protect_card", tid, page=page)
        if result and result.get("ok"):
            with MANIFEST.open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps({"thread_url": thread_url, "via": via, **result}, ensure_ascii=False)
                    + "\n"
                )
            print(f"  {via} VERIFIED {result.get('path')} card={result.get('card_name')!r}")
            return {
                "ok": True,
                "via": via,
                "count": 1,
                "files": [result.get("path")],
                "card_names": [result.get("card_name")],
                "selected_label": selected_label,
                "agreed": False,
            }
        print(f"  {via} skip {(u or '')[:90]} -> {result}")
        if result and _is_retained_download_error(result.get("error")):
            last_fail = result
    if last_fail:
        return {
            "ok": False,
            "error": last_fail.get("error") or "download_error",
            "url": last_fail.get("url"),
            "via": via,
            "selected_label": selected_label,
        }
    return None


def harvest_existing_delivery(page, context, thread_url: str) -> dict | None:
    """用户或先前 /下载 可能已留下「角色卡下载」+ CDN，先收再发新指令。"""
    _click_jump_to_present(page)
    urls = _collect_protect_urls(page, None)
    if not urls:
        return None
    print(f"  发现已有「角色卡下载」交付 {len(urls)} 条，先收")
    saved = try_save_delivery_urls(
        page, context, thread_url, urls, via="protect_existing_delivery"
    )
    if saved and saved.get("ok"):
        return saved
    return None


def harvest_local_cards(page, context, thread_url: str, ctx: dict, methods: dict) -> dict | None:
    """作者前五条消息里的 PNG 验真；不试其它格式。"""
    cover_atts = filter_message_pngs(ctx.get("cover") or [])
    floor_atts = filter_message_pngs(ctx.get("floor") or [])
    if cover_atts:
        print(f"  [A] try author starter PNG… ({len(cover_atts)})")
        cover_atts = sorted(cover_atts, key=score_floor_att, reverse=True)
        saved = try_cover_verified(page, context, thread_url, cover_atts)
        if saved:
            return {
                "ok": True,
                "via": "cover",
                "count": len(saved),
                "files": [x.get("path") for x in saved],
                "card_names": [x.get("card_name") for x in saved],
                "share_hints": methods.get("hints"),
            }
        print("  [A] starter miss")

    if floor_atts:
        print(f"  [A] try author next posts ({len(floor_atts)} PNG)…")
        floor_atts = sorted(floor_atts, key=score_floor_att, reverse=True)
        saved = try_atts_verified(
            page, context, thread_url, floor_atts, via="floor", limit=16
        )
        if saved:
            return {
                "ok": True,
                "via": "floor",
                "count": len(saved),
                "files": [x.get("path") for x in saved],
                "card_names": [x.get("card_name") for x in saved],
                "share_hints": methods.get("hints"),
            }
    return None


def _restore_thread(page, thread_url: str, title_hint: str | None = None) -> None:
    try:
        page.goto(thread_url, wait_until="domcontentloaded", timeout=60000)
        _pace(page, PACE_COMMIT_MS)
        dismiss_channel_gates(page)
        ensure_thread_open(page, thread_url, title_hint=title_hint)
        _pace(page, PACE_CLICK_MS)
        dismiss_channel_gates(page)
    except Exception as e:
        print(f"  restore thread: {e}")


def try_hop_latest_card(
    page,
    context,
    origin_url: str,
    jump_url: str,
    delay: float,
    *,
    budget_s: float,
) -> dict | None:
    """跟随「最新卡链接 / v2.0」一跳（可到其它帖，或同一帖后楼消息）：只收目标楼/交付，必要时 /下载，不再递归。"""
    print(f"  [hop] one hop -> {jump_url} (budget={budget_s:.0f}s)")
    try:
        page.goto(jump_url, wait_until="domcontentloaded", timeout=60000)
        _pace(page, PACE_COMMIT_MS)
        if dismiss_channel_gates(page):
            print("  [hop] 已点掉门禁")
        _g, hop_thread, hop_msg = parse_discord_ids(jump_url)
        if hop_msg and hop_thread and hop_msg != hop_thread:
            # 同一帖后楼消息：不要让 ensure_thread_open 回到帖根/楼尾
            _pace(page, PACE_COMMIT_MS)
        else:
            ensure_thread_open(page, jump_url)
            _pace(page, PACE_CLICK_MS)
        # 消息跳转被深链逻辑冲掉时再定位一次
        if hop_msg and hop_thread and hop_msg != hop_thread:
            if hop_msg not in (page.url or ""):
                print(f"  [hop] re-anchor message {jump_url}")
                page.goto(jump_url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1500)
        ctx = collect_thread_atts_scrolled(page, jump_url)
        methods = detect_share_methods(
            (ctx.get("firstText") or "") + "\n" + (ctx.get("allText") or "")
        )
        print(
            f"  [hop] hints={methods.get('hints')} cover={len(ctx.get('cover') or [])} "
            f"floor={len(ctx.get('floor') or [])} msgs={ctx.get('msgCount')}"
        )
        local = harvest_local_cards(page, context, jump_url, ctx, methods)
        if local:
            local["via"] = f"{local.get('via') or 'floor'}_hop"
            local["hop_from"] = origin_url
            return local
        existed = harvest_existing_delivery(page, context, jump_url)
        if existed:
            existed["via"] = "protect_existing_delivery_hop"
            existed["hop_from"] = origin_url
            return existed
        if budget_s > 25:
            result = protect_interact(
                page,
                context,
                jump_url,
                delay,
                password_candidates=extract_password_candidates(
                    ctx.get("firstText") or "", ""
                ),
                budget_s=min(PROTECT_BUDGET_S, budget_s),
            )
            if result.get("ok"):
                result["via"] = f"{result.get('via') or 'protect'}_hop"
                result["hop_from"] = origin_url
                return result
            print(f"  [hop] protect miss: {result.get('error')}")
    except Exception as e:
        print(f"  [hop] failed: {e}")
    return None


def should_timeout_before_version_select(version_ok: bool, remaining_s: float, need: float = 12.0) -> bool:
    """If the version UI is already visible, never spend leftover budget jumping away; always try select."""
    if version_ok:
        return False
    try:
        return float(remaining_s) <= float(need)
    except (TypeError, ValueError):
        return True


def protect_interact(
    page,
    context,
    thread_url: str,
    delay: float,
    *,
    password_candidates: list[str] | None = None,
    budget_s: float | None = None,
) -> dict:
    """B 路完整流程（用户演示）：
    先收已有「角色卡下载」→ /下载(odysseia-protect-new) → 跳转至当前
    → 若「暂无资源」则终端失败 protect_no_resource（不点同意/密码）
    → 更稳地打开版本下拉，优先靠前 .png
    → 同消息出现「📥 角色卡下载」+ CDN 则直接抓链（无需「同意并生成」）
    → 若无直接交付，再试密码框 / 「同意并生成」路径。

    硬规则：版本已选但既无直接交付也无同意路径时，重试等待/重选下拉；
    仍失败则明确报错，绝不把楼层其它帖的 CDN 当成 protect 成功。
    下拉里的「🔒 受保护资源」是分类，不等于必须密码；仅出现真实密码框才填候选。
    """
    t0 = time.time()

    def remaining() -> float:
        if not budget_s:
            return 10_000.0
        return budget_s - (time.time() - t0)

    def budget_left(need: float = 8.0) -> bool:
        return remaining() > need

    def timeout_result(**extra):
        out = {
            "ok": False,
            "error": "protect_timeout",
            "version_ui": extra.get("version_ui", False),
            "selected": extra.get("selected", False),
            "selected_label": extra.get("selected_label"),
            "agreed": False,
        }
        out.update(extra)
        return out

    def no_resource_result(**extra):
        print("  [B] 帖子暂无资源（终端失败 protect_no_resource，跳过同意/密码）")
        out = {
            "ok": False,
            "error": "protect_no_resource",
            "version_ui": False,
            "selected": False,
            "selected_label": None,
            "agreed": False,
        }
        out.update(extra)
        return out

    tid = thread_id_from_url(thread_url)
    pw_cands = list(password_candidates or [])[:MAX_PASSWORD_TRIES]
    last_direct_fail = None

    def take_saved(saved):
        nonlocal last_direct_fail
        if delivery_result_ok(saved):
            return saved
        if saved and _is_retained_download_error(saved.get("error")):
            last_direct_fail = saved
        return None

    def fail_or_last(default_error, **extra):
        if last_direct_fail:
            out = dict(last_direct_fail)
            out.update(extra)
            out["ok"] = False
            out.pop("no_retry", None)
            return out
        out = {"ok": False, "error": default_error}
        if default_error == "no_agree_button_no_delivery":
            out["no_retry"] = True
        out.update(extra)
        return out

    print("  [B] /下载 保护流程开始…")
    if budget_s:
        print(f"  [B] protect budget={budget_s:.0f}s")
    if pw_cands:
        print("  [B] resource password candidate present (redacted)")
    if dismiss_channel_gates(page):
        print("  [B] 流程前已点掉门禁（继续）")

    # 用户或先前 /下载 可能已留下交付
    existed = harvest_existing_delivery(page, context, thread_url)
    if existed:
        return existed

    archived, archived_ev = safety.thread_archived_state(page)
    if archived:
        print(f"  [B] 帖子已归档，不发送 /{PROTECT_SLASH}: {archived_ev}")
        return {
            "ok": False,
            "error": "thread_archived",
            "no_retry": True,
            "skip_visit": True,
            "detail": archived_ev,
        }

    max_slash_attempts = 1
    version_ok = False
    bot_status = "none"
    for attempt in range(1, max_slash_attempts + 1):
        if not budget_left(20):
            return timeout_result()
        print(f"  [B] step1 发送 /{PROTECT_SLASH} (attempt {attempt}/{max_slash_attempts})")
        dismiss_channel_gates(page)
        try:
            archived, archived_ev = safety.thread_archived_state(page)
            if archived:
                print(f"  [B] 发送前发现帖子已归档，取消 /{PROTECT_SLASH}: {archived_ev}")
                return {
                    "ok": False,
                    "error": "thread_archived",
                    "no_retry": True,
                    "skip_visit": True,
                    "detail": archived_ev,
                }
            _run_protect_slash(page, command=PROTECT_SLASH)
        except safety.ThreadArchived as e:
            print(f"  [B] 帖子已归档，不锁定: {e}")
            return {
                "ok": False,
                "error": "thread_archived",
                "no_retry": True,
                "skip_visit": True,
                "detail": str(e)[:500],
            }
        except safety.SafetySkip as e:
            ev = (e.evidence or str(e))[:500]
            print(f"  [B] slash send rejected, not archived: {e.reason}: {ev}")
            return {
                "ok": False,
                "error": ev or e.reason,
                "reason": e.reason,
                "no_retry": False,
                "skip_visit": False,
            }
        except Exception as e:
            archived, archived_ev = safety.thread_archived_state(page)
            if archived:
                print(f"  [B] /{PROTECT_SLASH} 失败且帖子已归档，跳过本帖: {archived_ev}")
                return {
                    "ok": False,
                    "error": "thread_archived",
                    "no_retry": True,
                    "skip_visit": True,
                    "detail": archived_ev or str(e)[:500],
                }
            print(f"  [B] 输入 /{PROTECT_SLASH} 失败: {e}")
            return {"ok": False, "error": "slash_failed_no_retry"}

        print("  [B] step2 检查「跳转至当前」…")
        _click_jump_to_present(page)
        _pace(page, PACE_COMMIT_MS)
        _click_jump_to_present(page)

        if protect_no_resource_visible(page):
            return no_resource_result()

        wait_ms = 18000
        if budget_s:
            wait_ms = int(max(6000, min(18000, (remaining() - 12) * 1000)))
        print(f"  [B] step3 等待版本选择 / 暂无资源 / 已有交付（{wait_ms}ms）…")
        bot_status = _wait_version_ui(page, timeout_ms=wait_ms)
        print(f"  [B] bot status={bot_status}")
        if bot_status == "no_resource":
            return no_resource_result()
        if bot_status == "delivery":
            urls = _collect_protect_urls(page, None)
            saved = try_save_delivery_urls(
                page, context, thread_url, urls, via="protect_existing_delivery"
            )
            ok_saved = take_saved(saved)
            if ok_saved:
                return ok_saved
        if bot_status == "version_ui":
            version_ok = True
            print("  [B] 已出现版本选择 UI")
            break
        print("  [B] 版本选择未出现，将重试 /下载" if attempt < max_slash_attempts else "  [B] 版本选择仍未出现")

    if not version_ok and bot_status not in ("delivery", "no_resource"):
        _click_jump_to_present(page)
        bot_status = _wait_version_ui(page, timeout_ms=5000)
        if bot_status == "no_resource":
            return no_resource_result()
        if bot_status == "delivery":
            urls = _collect_protect_urls(page, None)
            saved = try_save_delivery_urls(
                page, context, thread_url, urls, via="protect_existing_delivery"
            )
            ok_saved = take_saved(saved)
            if ok_saved:
                return ok_saved
        version_ok = bot_status == "version_ui"
        if version_ok:
            print("  [B] 已出现版本选择 UI（补等）")

    if should_timeout_before_version_select(version_ok, remaining(), 12.0):
        return timeout_result(version_ui=version_ok)

    print("  [B] step4 打开下拉并选靠前 .png …")
    selected, selected_label = False, None
    for sel_try in range(1):
        if (not version_ok) and (not budget_left(10)):
            break
        selected, selected_label = _select_latest_version(page)
        if selected and selected_label:
            bad = re.search(r"来自特定用户|来自:|用户|搜索|Search|筛选|过滤", selected_label)
            if bad and ".png" not in selected_label.lower():
                print(f"  [B] 忽略误点的非版本下拉: {selected_label!r}")
                selected, selected_label = False, None
                continue
            break
        print(f"  [B] 选版本未成功，重试打开下拉（{sel_try+1}/3）")
        _pace(page, PACE_MENU_MS)
    print(f"  [B] 选择版本: {'ok' if selected else 'fail'} label={selected_label!r} version_ui={version_ok}")
    _pace(page, PACE_COMMIT_MS)
    dismiss_channel_gates(page)

    if protect_no_resource_visible(page):
        return no_resource_result(selected=selected, selected_label=selected_label, version_ui=version_ok)

    # —— 主路径：选 .png 后同消息直接出「角色卡下载」CDN（无需同意并生成）——
    print("  [B] step5 优先等同消息「角色卡下载」CDN（无需同意）…")
    wait_deliv = 12000 if selected else 6000
    if budget_s:
        wait_deliv = int(max(4000, min(wait_deliv, (remaining() - 10) * 1000)))
    direct_urls = _wait_direct_png_delivery(
        page, selected_label, timeout_ms=wait_deliv, transition_on_prompt=True
    )
    clicked = False
    if direct_urls:
        print("  [B] 直链路径命中，跳过同意并生成")
        saved = try_save_delivery_urls(
            page, context, thread_url, direct_urls, via="protect_direct_png", selected_label=selected_label
        )
        ok_saved = take_saved(saved)
        if ok_saved:
            return ok_saved
        print("  [B] 直链下载验真失败，继续尝试同意/密码路径…")

    if password_ui_visible(page) and pw_cands:
        print("  [B] step5b 出现真实密码框…")
        ok_pw, used = try_submit_passwords(page, pw_cands)
        print(f"  [B] step5b password={'ok (redacted)' if ok_pw else 'fail'}")
        _pace(page, PACE_COMMIT_MS)
        direct_urls = _wait_direct_png_delivery(page, selected_label, timeout_ms=6000)
        if direct_urls:
            print("  [B] 密码后出现交付链，按直链下载")
            saved = try_save_delivery_urls(
                page, context, thread_url, direct_urls, via="protect_direct_png", selected_label=selected_label
            )
            ok_saved = take_saved(saved)
            if ok_saved:
                return ok_saved

    if protect_no_resource_visible(page):
        return no_resource_result(selected=selected, selected_label=selected_label, version_ui=version_ok)

    if not budget_left(8):
        return timeout_result(version_ui=version_ok, selected=selected, selected_label=selected_label)

    print("  [B] step6 无直链交付，尝试「同意并生成」(永不点拒绝)…")
    clicked = _click_agree_generate(page)

    if not clicked:
        early = _collect_protect_urls(page, selected_label)
        if early:
            saved = try_save_delivery_urls(page, context, thread_url, early,
                                           via="protect_existing_delivery", selected_label=selected_label)
            ok_saved = take_saved(saved)
            if ok_saved:
                return ok_saved
        return fail_or_last("no_agree_button_no_delivery")

    print("  [B] step6 已同意，等待「角色卡下载」链接…")
    delivery_wait = min(12000, int(max(0, remaining() - 3) * 1000))
    prefer = _wait_direct_png_delivery(page, selected_label, timeout_ms=delivery_wait, allow_jump=True)

    if not prefer and protect_no_resource_visible(page):
        return no_resource_result(selected=selected, selected_label=selected_label, version_ui=version_ok)

    if not prefer and clicked:
        # 再点一次「打开下载链接」文案（若已出现）
        try_click_text(page, ["打开下载链接", "打开下載連結", "Download"], timeout=2000)
        page.wait_for_timeout(1500)
        prefer = _collect_protect_urls(page, selected_label)

    if not prefer:
        return {
            "ok": False,
            "error": "no_protect_delivery_url",
            "version_ui": version_ok,
            "selected": selected,
            "selected_label": selected_label,
            "agreed": clicked,
        }

    print("  [B] step7 下载并 card_verify…")
    for u in prefer[:3]:
        print(f"  [B] try {u[:110]}")

    saved = []
    for u in prefer[:5]:
        result = download_one(context, u, "protect_card", tid, page=page)
        if result and result.get("ok"):
            saved.append(result)
            with MANIFEST.open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps({"thread_url": thread_url, "via": "protect", **result}, ensure_ascii=False)
                    + "\n"
                )
            print(f"  protect VERIFIED {result.get('path')} card={result.get('card_name')!r}")
            break
        else:
            print(f"  protect skip {u[:90]} -> {result}")

    if saved:
        return {
            "ok": True,
            "via": "protect",
            "count": len(saved),
            "files": [x.get("path") for x in saved],
            "card_names": [x.get("card_name") for x in saved],
            "selected_label": selected_label,
            "agreed": clicked,
        }
    return {
        "ok": False,
        "error": "protect_download_failed",
        "tried": prefer[:5],
        "selected_label": selected_label,
        "agreed": clicked,
    }



def set_thread_phase(name: str | None) -> None:
    timing = safety.THREAD_METRICS.get()
    if timing is None:
        return
    now = time.perf_counter()
    previous = timing.get("_phase")
    if previous:
        durations = timing["timings_seconds"]
        durations[previous] = durations.get(previous, 0) + now - timing["_phase_started"]
    timing["_phase"] = name
    timing["_phase_started"] = now


def measured_protect_download(page, context, thread_url, *args, **kwargs) -> dict:
    started = time.perf_counter()
    timing = {
        "url": canonicalize_thread_url(thread_url),
        "title": safety.safe_text(kwargs.get("title_hint") or ""),
        "timings_seconds": {},
        "png_attempts": 0,
        "retry_after_waits": 0,
        "retry_after_seconds": 0,
    }
    scope = safety.THREAD_METRICS.set(timing)
    try:
        set_thread_phase("open")
        result = protect_download_one(page, context, thread_url, *args, **kwargs)
        timing.update(
            status="verified" if result.get("ok") else "failed",
            title=safety.safe_text(result.get("title") or timing["title"]),
            via=result.get("via") or "",
            reason=safety.safe_text(result.get("error") or ""),
        )
        return result
    except BaseException as exc:
        timing.update(status="interrupted", reason=type(exc).__name__)
        raise
    finally:
        set_thread_phase(None)
        safety.THREAD_METRICS.reset(scope)
        timing.pop("_phase")
        timing.pop("_phase_started")
        timing["timings_seconds"] = {
            **{key: round(seconds, 2) for key, seconds in timing["timings_seconds"].items()},
            "total": round(time.perf_counter() - started, 2),
        }
        round_id = os.environ.get("CARD_SAFETY_ROUND")
        if round_id:
            try:
                data = safety.budget()
                if data.get("id") == round_id:
                    data.setdefault("discord_threads", []).append(timing)
                    safety.write_json(safety.ROUND, data)
            except (OSError, ValueError) as exc:
                print(f"  单帖计时保存失败: {type(exc).__name__}", flush=True)


def protect_download_one(
    page,
    context,
    thread_url: str,
    delay: float,
    *,
    force_protect: bool = True,
    allow_floor_fallback: bool = True,
    title_hint: str | None = None,
    thread_budget_s: float = THREAD_BUDGET_S,
    allow_jump: bool = False,
) -> dict:
    """按类脑「怎样获取角色卡」顺序尝试：

    a) 到起始楼后，只收帖子作者前五条消息里的 PNG 并验真
    a2) 不跟随「最新卡链接 / v2.0」
    a3) 已有「角色卡下载」交付先收
    b) /下载 protect；「暂无资源」记为 protect_no_resource
    c) 普通失败结束本帖，不重试。

    force_protect=True：a 失败后一定走 b。
    allow_floor_fallback：protect 结束后是否再扫楼下（验真仍挡错卡）。
    """
    t0 = time.time()
    thread_url = canonicalize_thread_url(thread_url)
    safety.clear_thread_archived(page)
    page.goto(starter_message_url(thread_url), wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(1500)
    if dismiss_channel_gates(page):
        print("  已确认频道门禁（年龄/剧透 → 继续）")
    entry_path = ensure_thread_open(page, thread_url, title_hint=title_hint)
    timing = safety.THREAD_METRICS.get()
    if timing is not None:
        timing["entry_path"] = entry_path if isinstance(entry_path, str) else "unconfirmed"
    _pace(page, PACE_COMMIT_MS)
    if dismiss_channel_gates(page):
        print("  进帖后再次确认门禁（继续）")
    _pace(page, PACE_COMMIT_MS)

    title = sanitize_thread_title(title_hint or "")
    archived, archived_ev = safety.thread_archived_state(page)
    if archived:
        print(f"  帖子已归档，立即跳过且不占用本轮额度: {archived_ev}")
        return {
            "ok": False,
            "error": "thread_archived",
            "no_retry": True,
            "skip_visit": True,
            "detail": archived_ev,
            "title": title,
        }

    if not safety.claim(thread_url, 'B'):
        return {"ok": False, "error": "round_budget_or_already_attempted", "no_retry": True, "title": title}

    set_thread_phase("collect")
    print(f"  搜楼：只看作者前 {AUTHOR_FIRST_POSTS} 条消息里的 PNG；原帖信息只看起始前 {ORIGIN_FIRST_FLOORS} 楼…")
    ctx = collect_thread_atts_scrolled(page, thread_url)
    page_title = sanitize_thread_title(ctx.get("threadTitle") or "") or extract_thread_title(page)
    if page_title:
        title = page_title
    if timing is not None:
        timing["title"] = safety.safe_text(title)
    methods = detect_share_methods(
        (ctx.get("firstText") or "") + "\n" + (ctx.get("allText") or "")
    )
    pw_cands = extract_password_candidates(
        (ctx.get("firstText") or "") + "\n" + (ctx.get("allText") or ""), title
    )
    print(
        f"  share_methods hints={methods.get('hints')} "
        f"cover_atts={len(ctx.get('cover') or [])} "
        f"floor_atts={len(ctx.get('floor') or [])} "
        f"pin_atts={len(ctx.get('pin') or [])} "
        f"msgs={ctx.get('msgCount')}"
    )
    if pw_cands:
        print("  resource password candidate present (redacted)")
    first_preview = (ctx.get("firstText") or "").replace("\n", " ")[:120]
    if first_preview:
        print(f"  first_text: {safety.safe_text(first_preview)!r}…")

    # 先在当前帖验真起始楼/楼层图，再跟「最新卡链接」一跳（不要跳完再回来才验起始楼）
    set_thread_phase("author_images")
    local = harvest_local_cards(page, context, thread_url, ctx, methods)
    if local:
        print(f"  [A] 当前帖已验真 via={local.get('via')} cards={local.get('card_names')}")
        set_thread_phase("save_origin")
        return attach_origin_metadata(local, thread_url, title, ctx)

    # 跳转链接完全不跟随；本地已验真立即返回。
    set_thread_phase("existing_delivery")
    existed = harvest_existing_delivery(page, context, thread_url)
    if existed:
        existed["share_hints"] = methods.get("hints")
        set_thread_phase("save_origin")
        return attach_origin_metadata(existed, thread_url, title, ctx)

    archived, archived_ev = safety.thread_archived_state(page)
    if archived:
        print(f"  帖子已归档，跳过 /下载（楼层搜过）且释放额度: {archived_ev}")
        safety.release_claim(thread_url)
        return {
            "ok": False,
            "error": "thread_archived",
            "no_retry": True,
            "skip_visit": True,
            "detail": archived_ev,
            "title": title,
            "share_hints": methods.get("hints"),
        }

    # --- protect /下载 ---
    remain = thread_budget_s - (time.time() - t0)
    print(f"  [B] cover/floor/pin 未拿到真卡 → protect /下载… (remain={remain:.0f}s)")
    result: dict = {"ok": False, "error": "protect_skipped"}
    if remain > 20 and force_protect:
        set_thread_phase("protect")
        try:
            result = protect_interact(
                page,
                context,
                thread_url,
                delay,
                password_candidates=pw_cands,
                budget_s=max(20.0, min(PROTECT_BUDGET_S, remain - 10)),
            )
        except safety.ThreadArchived as e:
            print(f"  [B] 帖子已归档，跳过本帖，不锁定: {e}")
            safety.release_claim(thread_url)
            result = {
                "ok": False,
                "error": "thread_archived",
                "no_retry": True,
                "skip_visit": True,
                "detail": str(e)[:500],
                "title": title,
            }
        except safety.SafetySkip as e:
            ev = (e.evidence or str(e))[:500]
            print(f"  [B] protect skipped, not archived: {e.reason}: {ev}")
            result = {
                "ok": False,
                "error": ev or e.reason,
                "reason": e.reason,
                "no_retry": False,
                "skip_visit": False,
                "title": title,
            }
        except PlaywrightTimeout as e:
            print(f"  [B] protect PlaywrightTimeout: {e}")
            result = {"ok": False, "error": "protect_timeout", "detail": "playwright"}
        except Exception as e:
            archived, archived_ev = safety.thread_archived_state(page)
            if archived:
                print(f"  [B] protect 出错且帖子已归档，跳过本帖: {archived_ev}")
                safety.release_claim(thread_url)
                result = {
                    "ok": False,
                    "error": "thread_archived",
                    "no_retry": True,
                    "skip_visit": True,
                    "detail": archived_ev or str(e)[:500],
                    "title": title,
                }
            else:
                print(f"  [B] protect error: {e}")
                result = {"ok": False, "error": "protect_error", "detail": str(e)[:200]}
    elif remain <= 20:
        result = {"ok": False, "error": "protect_timeout", "detail": "budget_before_protect"}

    if result.get("ok"):
        result["share_hints"] = methods.get("hints")
        set_thread_phase("save_origin")
        return attach_origin_metadata(result, thread_url, title, ctx)

    # Ordinary failure ends this thread. No repeat slash submission.
    # Exception: /download reported no resource, but author-floor PNGs were seen — retry them.
    if (not result.get("ok")) and result.get("error") == "protect_no_resource":
        author_pngs = filter_message_pngs((ctx.get("cover") or []) + (ctx.get("floor") or []))
        if author_pngs:
            set_thread_phase("author_images")
            print("  [A2] /download no resource; retry author-floor PNGs (do not abandon them)")
            for att in author_pngs:
                url = canonicalize_media_url(_att_url(att))
                if url:
                    safety.release_asset(url)
            local_retry = harvest_local_cards(page, context, thread_url, ctx, methods)
            if local_retry:
                print(f"  [A2] verified after no-resource via={local_retry.get('via')} cards={local_retry.get('card_names')}")
                set_thread_phase("save_origin")
                return attach_origin_metadata(local_retry, thread_url, title, ctx)
    result["share_hints"] = methods.get("hints")
    if title and not result.get("title"):
        result["title"] = title
    return result


def pending_candidate_cap(limit: int | None) -> int:
    """Allow extra visits so archived threads can be replaced up to `limit`."""
    n = max(int(limit or 5), 1)
    return max(n * 20, 20)


def pending_candidates(pending: list, limit: int | None) -> list:
    if not pending:
        return []
    cap = pending_candidate_cap(limit)
    return list(pending)[:cap]


def urls_from_manifest(path: Path, *, only_needs_protect: bool, limit: int) -> list[dict]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    rows_out = []
    seen = set()
    skips = []
    progress = load_progress(PROTECT_PROGRESS)
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if only_needs_protect and not row.get("needs_protect", True):
            if row.get("verified_files"):
                continue
        u = canonicalize_thread_url((row.get("thread_url") or "").strip())
        if not u or u in seen or thread_already_handled(u, progress):
            continue
        parts = [p for p in urlparse(u).path.split("/") if p]
        # 允许 channels/<guild>/<threadId>（论坛帖）
        if not (len(parts) >= 3 and parts[0] == "channels"):
            continue
        seen.add(u)
        title = row.get("title") or ""
        tags = row.get("tags") or []
        reason = skip_candidate_reason(title, tags)
        if reason:
            skips.append((u, title, reason))
            continue
        rows_out.append({"thread_url": u, "title": title, "tags": tags})
        cap = pending_candidate_cap(limit)
        if cap and len(rows_out) >= cap:
            break
    safety.note_candidate_skips(skips)
    return sorted(rows_out, key=lambda item: candidate_priority(item["title"]))


def run_download(
    urls: list,
    delay: float,
    headless: bool,
    *,
    force_protect: bool,
    allow_floor_fallback: bool,
    progress_path: Path,
    thread_budget_s: float = THREAD_BUDGET_S,
    allow_jump: bool = False,
    browser=None,
) -> dict:
    if not urls:
        print("没有待处理帖子，跳过浏览器。")
        return load_progress(progress_path)

    # Normalize candidates and apply known metadata before opening the browser.
    items = []
    skips = []
    for u in urls:
        item = u if isinstance(u, dict) else {"thread_url": str(u)}
        url = canonicalize_thread_url(item.get("thread_url") or "")
        title = item.get("title") or ""
        reason = skip_candidate_reason(title, item.get("tags") or [])
        if reason:
            skips.append((url, title, reason))
        else:
            items.append({"thread_url": url, "title": title})
    safety.note_candidate_skips(skips)
    items.sort(key=lambda item: candidate_priority(item["title"]))

    progress = seed_known_skips(migrate_progress_keys(load_progress(progress_path)))
    save_progress(progress, progress_path)
    items = [item for item in items
             if not thread_already_handled(item['thread_url'], progress)
             and 'B' not in safety.budget()['claims'].get(safety.thread_key(item['thread_url']), [])]
    if not items or not safety.b_work_available():
        print('无新的待处理帖子或全轮预算耗尽，跳过浏览器。')
        return progress
    pw, context, page = browser if browser is not None else open_browser(headless)
    try:
        try:
            if browser is None:
                ensure_logged_in(page)
        except safety.SafetySkip as e:
            print('登录/验证等原熔断情况，整批锁定已关闭，本轮浏览器阶段结束（未写 SAFETY-HALTED）： %s' % e, flush=True)
            return progress
        for i, item in enumerate(items, 1):
            d = safety.budget()
            if safety.card_target_reached(d):
                print("本轮已达到新验真卡目标，结束下载")
                break
            url = canonicalize_thread_url(item["thread_url"])
            title = item.get("title") or ""
            migrate_progress_keys(progress)
            skip_why = thread_already_handled(url, progress)
            if skip_why:
                print(f"[{i}/{len(items)}] skip {skip_why} {url}")
                continue
            known = KNOWN_PERM_FAIL.get(url) or {}
            if known.get("skip_visit"):
                print(f"[{i}/{len(items)}] skip_visit {url} title={known.get('title')!r} error={known.get('error')}")
                record_protect_result(progress, url, known.get("title") or title, {
                    "ok": False,
                    "error": known.get("error") or "http_permission_or_auth_denied",
                    "reason": known.get("reason") or "http_permission_or_auth_denied",
                    "no_retry": True,
                    "skip_visit": True,
                })
                save_progress(progress, progress_path)
                continue
            previous = d['claims'].get(safety.thread_key(url), [])
            if 'B' in previous or (not previous and len(d['claims']) >= d['limit']):
                continue
            print(f"[{i}/{len(items)}] open {url} title={title[:40]!r}")
            try:
                safety.clear_thread_archived(page)
                result = measured_protect_download(
                    page,
                    context,
                    url,
                    delay,
                    force_protect=force_protect,
                    allow_floor_fallback=allow_floor_fallback,
                    title_hint=title or None,
                    thread_budget_s=thread_budget_s,
                    allow_jump=allow_jump,
                )
                record_protect_result(progress, url, title or result.get("title") or "", result)
                if result.get("ok"):
                    safety.complete(url)
                    print(f"  OK via={result.get('via')} cards={result.get('card_names')}")
                elif (result.get("error") or "") == "thread_archived":
                    print(f"  帖子已归档，跳过且不占用额度: {result}")
                else:
                    print(f"  failed: {result}")
            except safety.ThreadArchived as e:
                safety.release_claim(url)
                record_protect_result(progress, url, title, {
                    "ok": False,
                    "error": "thread_archived",
                    "detail": str(e)[:500],
                    "no_retry": True,
                    "skip_visit": True,
                })
                print(f"  帖子已归档，跳过本帖，不锁定: {e}")
            except PlaywrightTimeout:
                record_protect_result(progress, url, title, {"ok": False, "error": "protect_timeout"})
                print("  timeout")
            except safety.SafetySkip as e:
                ev = (e.evidence or str(e))[:500]
                perm = e.reason in (
                    "http_permission_or_auth_denied",
                    "document_permission_denied",
                    "ui_permission_denied",
                    "service_permission_denied",
                )
                slash_http_403 = (
                    e.reason == "http_permission_or_auth_denied"
                    and ("403" in ev or "403" in (e.reason or ""))
                )
                record_protect_result(progress, url, title, {
                    "ok": False,
                    "error": ev or e.reason,
                    "detail": ev,
                    "reason": e.reason,
                    "no_retry": bool(perm) and not slash_http_403,
                    "skip_visit": bool(perm) and not slash_http_403,
                })
                print('原熔断情况已记录，跳过本帖，继续后续： %s' % e, flush=True)
            except safety.RoundStopped as e:
                record_protect_result(progress, url, title, {"ok": False, "error": "page_uninspectable", "detail": str(e)[:200], "no_retry": True})
                print(f"  本轮停止（页面无法检查，未整号锁定）: {e}")
                save_progress(progress, progress_path)
                raise
            except Exception as e:
                record_protect_result(progress, url, title, {"ok": False, "error": str(e)[:200]})
                print(f"  error: {e}")
            save_progress(progress, progress_path)
            if safety.b_work_available() and i < len(items):
                time.sleep(delay)
    finally:
        if browser is None:
            try:
                context.close()
            finally:
                pw.stop()

    print("完成。成功:", len(progress["done"]), "失败:", len(progress["failed"]))
    print("文件目录:", CARDS)
    return progress


def main() -> None:
    parser = argparse.ArgumentParser(description="Discord 角色卡：优先 /下载 保护流程 + 验真")
    parser.add_argument("--login", action="store_true")
    parser.add_argument("--urls", default=str(URLS_FILE))
    parser.add_argument("--delay", type=float, default=5.0)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--scan-channel", default=None)
    parser.add_argument(
        "--scan-fallback",
        action="store_true",
        help="当前清单不够时，按指定频道优先顺序补搜帖子",
    )
    parser.add_argument("--need", type=int, default=0, help="补搜目标新帖数（配合 --scan-fallback）")
    parser.add_argument("--download-found", action="store_true", help="补搜后复用浏览器下载新找到的帖子")
    parser.add_argument(
        "--follow-jump",
        action="store_true",
        help="兼容旧参数；保护模式不再跟随跳转",
    )
    parser.add_argument("--max", type=int, default=20)
    parser.add_argument("--protect", action="store_true", help="对 URL 列表走 protect（默认 force）")
    parser.add_argument(
        "--protect-url",
        default=None,
        help="单帖 Discord URL，例: https://discord.com/channels/1134557553011998840/<threadId> (ΟΔΥΣΣΕΙΑ)",
    )
    parser.add_argument(
        "--force-protect",
        action="store_true",
        default=True,
        help="优先 /下载（默认开）",
    )
    parser.add_argument(
        "--no-force-protect",
        action="store_true",
        help="先楼下再 protect",
    )
    parser.add_argument(
        "--no-floor-fallback",
        action="store_true",
        help="protect 失败后不再试楼下",
    )
    parser.add_argument(
        "--from-manifest",
        default=None,
        help="从 ody_manifest.jsonl 批量取帖（默认只取 needs_protect）",
    )
    parser.add_argument(
        "--all-manifest",
        action="store_true",
        help="manifest 中全部帖都跑 protect，不只 needs_protect",
    )
    parser.add_argument("--limit", type=int, default=5, help="本轮跨阶段最多5帖；0也按5处理")
    parser.add_argument(
        "--thread-budget",
        type=float,
        default=THREAD_BUDGET_S,
        help=f"单帖总秒数（默认 {int(THREAD_BUDGET_S)}，先收楼再 /下载）",
    )
    parser.add_argument("--clean-cards", action="store_true")
    parser.add_argument("--clean-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    safety.start_round(args.limit)
    args.limit = max(1, min(args.limit or 5, 5))
    args.max = min(args.max, 5)
    args.headless = False
    args.follow_jump = False

    force_protect = not args.no_force_protect
    allow_floor = not args.no_floor_fallback
    allow_jump = False

    if args.clean_cards or args.clean_only:
        stats = clean_cards_dir(CARDS, dry_run=args.dry_run)
        print(f"clean: kept={stats['kept']} rejected={stats['rejected']}")
        if args.clean_only:
            return

    if args.login:
        login_only(headless=False)
        return

    if args.scan_fallback:
        need = min(args.need or args.limit or args.max or 5, safety.remaining())
        if need <= 0:
            return
        scan_fallback_channels(
            need,
            delay=args.delay,
            headless=args.headless,
            urls_out=Path(args.urls),
            manifest_path=ODY_MANIFEST,
            download_found=args.download_found,
        )
        return

    if args.scan_channel:
        scan_forum_channel(
            args.scan_channel, args.max, delay=args.delay, headless=args.headless, urls_out=Path(args.urls)
        )
        return

    if args.protect_url:
        url = canonicalize_thread_url(args.protect_url)
        progress = migrate_progress_keys(load_progress(PROTECT_PROGRESS))
        title = ""
        prev = progress.get("failed", {}).get(url) or progress.get("done", {}).get(url) or {}
        if isinstance(prev, dict):
            title = prev.get("title") or ""
        pw, context, page = open_browser(args.headless)
        try:
            ensure_logged_in(page)
            result = measured_protect_download(
                page,
                context,
                url,
                args.delay,
                force_protect=force_protect,
                allow_floor_fallback=allow_floor,
                title_hint=title or None,
                thread_budget_s=args.thread_budget,
                allow_jump=allow_jump,
            )
            record_protect_result(progress, url, title, result)
            if result.get("ok"):
                safety.complete(url)
            save_progress(progress, PROTECT_PROGRESS)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except Exception:
            try:
                save_progress(progress, PROTECT_PROGRESS)
            except Exception:
                pass
            raise
        finally:
            context.close()
            pw.stop()
        return

    items: list = []
    if args.from_manifest:
        mpath = Path(args.from_manifest)
        items = urls_from_manifest(
            mpath,
            only_needs_protect=not args.all_manifest,
            limit=args.limit or 50,
        )
        print(f"from manifest {mpath}: {len(items)} urls")
    else:
        urls = load_urls(Path(args.urls))
        items = [{"thread_url": u, "title": ""} for u in urls]

    filtered = []
    for it in items:
        u = canonicalize_thread_url(it.get("thread_url") or "")
        parts = [p for p in urlparse(u).path.split("/") if p]
        # channels/<guild>/<threadId>（论坛帖；错误三段会先被 canonicalize）
        if parts and parts[0] == "channels" and len(parts) >= 3 and all(x.isdigit() for x in parts[1:3]):
            filtered.append({"thread_url": u, "title": it.get("title") or "", "tags": it.get("tags") or []})
        else:
            print(f"skip non-thread url: {u}")
    progress = seed_known_skips(migrate_progress_keys(load_progress(PROTECT_PROGRESS)))
    save_progress(progress, PROTECT_PROGRESS)
    pending = []
    for it in filtered:
        why = thread_already_handled(it["thread_url"], progress)
        if why:
            print(f"skip {why} {it['thread_url']}")
            continue
        pending.append(it)
    # Keep extra candidates so archived skips can be replaced up to --limit.
    items = pending_candidates(pending, args.limit)
    print(f"pending candidates={len(items)} (budget limit={args.limit}; archived skips do not consume it)")

    if args.dry_run:
        print("DRY-RUN urls:")
        for it in items:
            print(" ", it["thread_url"], it.get("title", "")[:40])
        return

    run_download(
        items,
        delay=args.delay,
        headless=args.headless,
        force_protect=force_protect,
        allow_floor_fallback=allow_floor,
        progress_path=PROTECT_PROGRESS if (args.protect or args.from_manifest) else PROGRESS,
        thread_budget_s=args.thread_budget,
        allow_jump=allow_jump,
    )


if __name__ == "__main__":
    try:
        main()
    except safety.Halted:
        raise SystemExit(75)
    except safety.SafetySkip as e:
        print('整批锁定已关闭，阶段以普通失败结束（未写 SAFETY-HALTED）： %s' % e, flush=True)
        raise SystemExit(0)
    except safety.RoundStopped:
        raise SystemExit(76)
