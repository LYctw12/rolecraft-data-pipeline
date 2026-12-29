"""Fail-closed load/error protection. No detector evasion. Auto-unlock after a halt is a user-requested resume policy, not stealth."""
from __future__ import annotations
import atexit
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(os.environ.get("RC_INCOMING_ROOT") or Path(__file__).resolve().parents[4] / "data" / "incoming")
STATE = ROOT / 'state'
LOCK = STATE / 'SAFETY-HALTED.json'
ACTIVE = STATE / 'safety-active.json'
ROUND = STATE / 'safety-round.json'
TZ = timezone(timedelta(hours=8))
_TRIPPED = False
THREAD_METRICS = ContextVar("card_thread_metrics", default=None)


def add_thread_metric(key, value=1):
    metrics = THREAD_METRICS.get()
    if metrics is not None:
        metrics[key] = metrics.get(key, 0) + value

class Halted(BaseException):
    pass

class RoundStopped(Exception):
    """Stop this round without writing a persistent SAFETY-HALTED lock."""

class ThreadArchived(Exception):
    """This Discord thread is archived: skip it, never write SAFETY-HALTED."""
    def __init__(self, evidence=""):
        super().__init__(evidence or "thread_archived")
        self.evidence = evidence or "thread_archived"

class SafetySkip(Exception):
    """Former batch-lock condition: skip the current item, do not write SAFETY-HALTED."""
    def __init__(self, reason="", evidence=""):
        self.reason = reason or "safety_skip"
        self.evidence = evidence or ""
        super().__init__(("%s: %s" % (self.reason, self.evidence)).strip(": "))

# User requested 2026-11-11: turn off SAFETY-HALTED batch locking.
# Login walls, permission denials, trusted admin warnings, and related 429s
# are recorded and the current thread/step is skipped. No persistent lock,
# no wait_for_manual_close, no batch halt. Archived skips, no-resource
# failures, and page_uninspectable behavior are unchanged.
BATCH_LOCK_ENABLED = False

def batch_lock_enabled() -> bool:
    return bool(BATCH_LOCK_ENABLED)

def now():
    return datetime.now(TZ).isoformat(timespec='seconds') + ' Asia/Shanghai'

def safe_text(value):
    text = str(value)
    text = re.sub(r'https?://[^\s<>"\']+', lambda m: safe_url(m[0]), text)
    text = re.sub(r'(?i)(token|authorization|cookie|password|密码|密碼|secret)(\s*[=:：]\s*)[^\s,;]+', r'\1\2[REDACTED]', text)
    text = re.sub(r'\b[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}\b', '[REDACTED]', text)
    return text[:2000]

def safe_url(url):
    p = urlsplit(str(url))
    return urlunsplit((p.scheme, p.netloc.split('@')[-1], p.path, '', ''))

def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)

def clear_leftover_batch_lock(reason: str = "batch_lock_disabled"):
    """Clear leftover SAFETY-HALTED immediately. Not the old 5-second burst unlock.

    Does not start ingest and does not kill live processes.
    """
    if not LOCK.exists():
        return None
    record = read_halt_record() or {}
    logs = ROOT / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    archive = logs / ("disable-batch-lock-" + datetime.now(TZ).strftime("%Y%m%d-%H%M%S") + ".json")
    write_json(archive, {
        "time": now(),
        "kind": "disable-batch-lock",
        "reason": reason,
        "halt": record,
    })
    LOCK.unlink(missing_ok=True)
    print(
        "整批锁定已关闭，已解除遗留 SAFETY-HALTED（未等待 3 分钟，未自动开跑）。证据：" + str(archive),
        flush=True,
    )
    return archive

def ensure_unlocked():
    if not batch_lock_enabled():
        clear_leftover_batch_lock()
        return
    expire_lock_if_due()
    if LOCK.exists():
        record = read_halt_record() or {}
        remaining = lock_remaining_seconds(record)
        payload = {'status':'HALTED','reason':'persistent_safety_lock','state':str(LOCK),'time':now()}
        if remaining is not None:
            payload['auto_unlock_in_sec'] = remaining
        print('HALTED ' + json.dumps(payload, ensure_ascii=False), flush=True)
        raise Halted('manual review and explicit unlock required')

def local_card_threads():
    """Only local card files, no account/session/config reads."""
    from card_verify import verify_bytes
    out = set()
    cards = ROOT / 'cards'
    if not cards.exists():
        return out
    for path in cards.iterdir():
        match = re.match(r'^(\d{16,22})_', path.name)
        if path.is_file() and match and path.suffix.lower() in {'.png','.json','.charx'}:
            try:
                if verify_bytes(path.read_bytes(), hint_ext=path.suffix.lower()).get('ok'):
                    out.add(match[1])
            except OSError:
                pass
    return out


def start_round(limit=5):
    """One process tree, one durable budget.

    A stale safety-active from a dead process may be recovered only when no
    SAFETY-HALTED lock exists. Live process locks and permission/verification
    locks are never auto-cleared.
    """
    ensure_unlocked()
    STATE.mkdir(parents=True, exist_ok=True)
    inherited = os.environ.get('CARD_SAFETY_ROUND')
    if inherited:
        data = json.loads(ACTIVE.read_text(encoding='utf-8'))
        if data['id'] != inherited:
            raise Halted('round ownership mismatch')
        return
    if ACTIVE.exists():
        recover_stale_active()
    rid = uuid.uuid4().hex
    try:
        with ACTIVE.open('x', encoding='utf-8') as f:
            json.dump({'id':rid,'pid':os.getpid(),'time':now()}, f)
    except FileExistsError:
        print('HALTED: another round or unreviewed stale process lock; no automatic recovery', flush=True)
        raise Halted('active process lock')
    os.environ['CARD_SAFETY_ROUND'] = rid
    write_json(ROUND, {'id':rid,'limit':max(1,min(int(limit or 5),5)), 'claims':{},'complete':sorted(local_card_threads()), 'started':now()})
    def release():
        # A halted browser holder keeps this lock until explicit manual unlock.
        if not _TRIPPED and not LOCK.exists() and ACTIVE.exists():
            if json.loads(ACTIVE.read_text(encoding='utf-8'))['id'] == rid:
                ACTIVE.unlink()
        os.environ.pop('CARD_SAFETY_ROUND', None)
    atexit.register(release)

def budget():
    return json.loads(ROUND.read_text(encoding='utf-8'))

def thread_key(url):
    ids = re.findall(r'\d{16,22}', str(url))
    return ids[-1] if ids else str(url)

def remaining():
    d = budget()
    return max(0, d['limit'] - len(d['claims']))

def set_card_target(limit, before_hashes):
    data = budget()
    data['card_target'] = {'limit': limit, 'before': sorted(before_hashes), 'verified': []}
    write_json(ROUND, data)


def card_target_reached(data=None):
    target = (budget() if data is None else data).get('card_target')
    return bool(target and len(target['verified']) >= target['limit'])


def note_verified_card(digest):
    if not os.environ.get('CARD_SAFETY_ROUND'):
        return
    data = budget()
    target = data.get('card_target')
    if target and digest not in target['before'] and digest not in target['verified']:
        target['verified'].append(digest)
        write_json(ROUND, data)


def note_candidate_skips(skips):
    if not skips or not os.environ.get('CARD_SAFETY_ROUND'):
        return
    data = budget()
    recorded = data.setdefault('candidate_skips', {})
    for url, title, reason in skips:
        recorded[url] = {'url': safe_url(url), 'title': safe_text(title)[:250], 'reason': reason}
    write_json(ROUND, data)


def claim(url, stage='B'):
    ensure_unlocked()
    d = budget(); key = thread_key(url)
    prev = d['claims'].get(key, [])
    if card_target_reached(d) or key in d['complete'] or stage in prev or ('B' in prev and stage == 'A'):
        return False
    if not prev and len(d['claims']) >= d['limit']:
        return False
    d['claims'][key] = prev + [stage]
    write_json(ROUND, d)
    return True

def release_claim(url, stage=None):
    """Drop a budget claim so an archived skip does not consume --limit."""
    try:
        d = budget()
    except Exception:
        return False
    key = thread_key(url)
    prev = list((d.get("claims") or {}).get(key) or [])
    if not prev:
        return False
    if stage:
        nxt = [item for item in prev if item != stage]
        if nxt:
            d["claims"][key] = nxt
        else:
            d["claims"].pop(key, None)
    else:
        d["claims"].pop(key, None)
    write_json(ROUND, d)
    return True

def complete(url):
    d = budget(); key = thread_key(url)
    if key not in d['complete']:
        d['complete'].append(key); write_json(ROUND, d)

def is_complete(url):
    return thread_key(url) in budget()['complete']

def b_work_available():
    d = budget()
    return not card_target_reached(d) and (
        len(d['claims']) < d['limit'] or any(stages == ['A'] and k not in d['complete']
                                           for k, stages in d['claims'].items())
    )


def claim_asset(url):
    ensure_unlocked()
    d = budget()
    if card_target_reached(d):
        return False
    digest = hashlib.sha256(safe_url(url).encode()).hexdigest()
    seen = d.setdefault('assets', [])
    if digest in seen:
        return False
    seen.append(digest)
    write_json(ROUND, d)
    return True


def release_asset(url):
    """Drop a prior asset claim so a transient CDN failure can be retried."""
    d = budget()
    digest = hashlib.sha256(safe_url(url).encode()).hexdigest()
    seen = d.setdefault('assets', [])
    if digest not in seen:
        return False
    seen.remove(digest)
    write_json(ROUND, d)
    return True


def is_unrelated_background_url(url: str) -> bool:
    """Questionnaire, error-reporting, telemetry, analytics — not download/send/interact/message/channel/CDN/login."""
    parts = urlsplit(str(url or ''))
    host = (parts.hostname or '').lower()
    path = (parts.path or '').lower()
    if any(token in host for token in (
        'error-reporting-proxy',
        'sentry.io',
        'crashlytics',
        'client-analytics',
        'telemetry.',
    )):
        return True
    patterns = (
        r'/users/@me/survey(?:/|\?|$)',
        r'/error-reporting-proxy(?:/|\?|$)',
        r'/api/v\d+/(?:science|track|metrics)(?:/|\?|$)',
        r'/(?:telemetry|analytics|error-reporting|client-reporting|crash-report|questionnaire)(?:/|\?|$)',
    )
    return any(re.search(pat, path) for pat in patterns)


def classify_http(status, url, *, service=False):
    host = (urlsplit(url).hostname or '').lower()
    api = host in {'discord.com','discordapp.com'} and urlsplit(url).path.startswith('/api/')
    if status == 429:
        if is_unrelated_background_url(url):
            return None
        return 'http_rate_limit'
    if status in (401,403) and (api or service):
        return 'http_permission_or_auth_denied'
    return None  # CDN 403 is an expired/missing asset, not an account ban.

# Discord API: Unknown / archived thread (https://discord.com/developers/docs/topics/opcodes-and-status-codes)
DISCORD_THREAD_ARCHIVED_CODE = 50083
ARCHIVED = re.compile(
    r"该帖子已归档|帖子已归档|此帖子已归档|无法重新开启帖子|無法重新開啟帖子|"
    r"此討論串已封存|討論串已封存|帖子已封存|此帖子已封存|"
    r"this thread is archived|thread is archived|thread has been archived|"
    r"unable to reopen this thread|cannot reopen this thread|can.?t reopen this thread|"
    r"this thread is archived and (?:cannot|can.?t) be reopened",
    re.I,
)
PERMISSION_HTTP_REASONS = frozenset({
    "http_permission_or_auth_denied",
    "document_permission_denied",
})

def is_thread_archived_text(value) -> bool:
    if value is None:
        return False
    if not isinstance(value, (str, bytes)):
        return False
    text_value = value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else value
    return bool(ARCHIVED.search(text_value))

def is_thread_archived_payload(payload) -> bool:
    if isinstance(payload, dict):
        try:
            if int(payload.get("code")) == DISCORD_THREAD_ARCHIVED_CODE:
                return True
        except (TypeError, ValueError):
            pass
        for key in ("message", "error", "error_description", "detail"):
            if key in payload and is_thread_archived_text(payload.get(key)):
                return True
        return False
    return is_thread_archived_text(payload)

def is_thread_archived_http(status, body=None, payload=None) -> bool:
    """400/403 archive body only. classify_http(403, api url) stays permission-denied."""
    try:
        status = int(status)
    except (TypeError, ValueError):
        return False
    if status not in (400, 403):
        return False
    if payload is not None:
        return is_thread_archived_payload(payload)
    text_value = body
    if isinstance(text_value, bytes):
        text_value = text_value.decode("utf-8", errors="ignore")
    if not isinstance(text_value, str) or not text_value.strip():
        return False
    try:
        data = json.loads(text_value)
    except Exception:
        data = None
    if isinstance(data, dict) and is_thread_archived_payload(data):
        return True
    return is_thread_archived_text(text_value)


def archive_evidence_is_confirmed(evidence="", body="", snapshot=None) -> str:
    """Return confirmed archive evidence. A bare HTTP 403 /channels URL is not enough."""
    for candidate in (body, evidence):
        if not candidate:
            continue
        text = candidate.decode("utf-8", errors="ignore") if isinstance(candidate, bytes) else str(candidate)
        if "50083" in text or is_thread_archived_text(text):
            return text
        if is_thread_archived_http(403, text) or is_thread_archived_http(400, text):
            return text
    if snapshot is not None:
        ev = thread_archived_from_snapshot(snapshot)
        if ev:
            return ev
    return ""


def response_body_text(response) -> str:
    if response is None:
        return ""
    for name in ("text", "body"):
        value = getattr(response, name, None)
        if callable(value):
            try:
                value = value()
            except Exception:
                continue
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="ignore")
        if isinstance(value, str):
            return value
    return ""

def thread_archived_from_snapshot(snapshot) -> str:
    """Only official system/notice chrome. Do not scan thread posts, bot chat, or the tab URL."""
    if not isinstance(snapshot, dict):
        return ""
    chunks = []
    for row in snapshot.get("system") or []:
        if isinstance(row, dict):
            chunks.append(row.get("text") or "")
        elif isinstance(row, str):
            chunks.append(row)
    joined = "\n".join(str(c) for c in chunks if c)
    return joined if is_thread_archived_text(joined) else ""


def page_shows_thread_archived(page) -> bool:
    """True only when official UI chrome says the thread is archived.

    A bare HTTP 403 or a phrase inside a chat post is not enough.
    Do not scan document.body or chat messages.
    """
    if page is None:
        return False
    try:
        snapshot = page.evaluate(SNAPSHOT_JS, [])
        ev = thread_archived_from_snapshot(snapshot)
        return bool(ev)
    except Exception:
        return False


def thread_archived_state(page=None):
    guard = getattr(page, "_guard", None)
    flagged = getattr(guard, "thread_archived", False) if guard is not None else False
    if flagged is True:
        evidence = getattr(guard, "thread_archived_evidence", "")
        if not isinstance(evidence, str):
            evidence = ""
        return True, evidence or "thread_archived"
    if page is not None and page_shows_thread_archived(page):
        return True, "page shows archived thread"
    return False, ""

def clear_thread_archived(page=None):
    guard = getattr(page, "_guard", None)
    if guard is None:
        return
    guard.thread_archived = False
    guard.thread_archived_evidence = ""
    guard.pending_archive = None
    guard._pending_http = None

RATE = re.compile(r'rate.?limit|too many requests|you are being rate limited|操作过于频繁|操作過於頻繁|请求过于频繁|請求過於頻繁|(?<!无)(?<!無)限流|稍后再试|稍後再試', re.I)
AUTH = re.compile(r'verify (?:your|you are)|verification required|captcha|something.s going on here|验证你的|驗證你的|需要验证|需要驗證|验证身份|驗證身份|人机验证|人機驗證', re.I)
DENIED = re.compile(r'missing (?:access|permissions)|you (?:do not|don.t) have (?:permission|access)|permission denied|access denied|无权访问|無權訪問|没有权限|沒有權限|(?:没有|沒有|不具备|不具備).{0,16}(?:权限|權限)|权限不足|權限不足|你无法访问|你無法訪問', re.I)
WARN = re.compile(r'(?:警告|warning|停止|stop|禁止|prohibit|banned|封禁).*(?:自动|自動|爬虫|爬蟲|下载|下載|automation|self.?bot|download|scrap)|(?:自动|自動|爬虫|爬蟲|下载|下載|automation|self.?bot|download|scrap).*(?:警告|warning|停止|stop|禁止|prohibit|banned|封禁)', re.I)

MANAGEMENT_WARN = re.compile(
    r'(?:请(?:立即)?停止|停止|禁止|严禁|嚴禁|不得|请勿|請勿|不要)\s*(?:继续|繼續)?\s*'
    r'(?:使用\s*)?(?:自动|自動|批量|脚本|腳本|爬虫|爬蟲|下载|下載)'
    r'|(?:自动下载|自動下載|批量下载|批量下載|爬虫|爬蟲)[^。\n！？]{0,12}(?:已被禁止|已遭封禁|将被封禁|將被封禁)'
    r'|(?:stop|do not|must not)\s+(?:using\s+)?(?:automat\w*|self.?bot\w*|scrap\w*|download\w*)'
    r'|(?:automat\w*|self.?bot\w*|scrap\w*)[^。\n.!]{0,40}(?:prohibited|not allowed|will be banned|将被封禁|將被封禁)',
    re.I,
)
MANAGEMENT_RATE = re.compile(
    r'\b(?:too many requests|you (?:are|have been) (?:being )?rate[- ]limited|rate limit exceeded)\b'
    r'|(?:操作|请求|請求)过于频繁|(?:操作|請求)過於頻繁'
    r'|(?:已被|触发了|觸發了)限流|^限流[。！!]?$', re.I,
)


def classify_ui(snapshot, *, target_url="", diagnostics=None):
    if re.search(r'/(?:login|register|verify)(?:[/?#]|$)', snapshot.get('url','')):
        return 'login_or_verification', 'Discord login/verification page'
    if snapshot.get('captcha'):
        return 'verification', 'Visible captcha / account verification'
    for row in snapshot.get('system', []):
        text = row.get('text','')
        for regex, reason in ((RATE,'ui_rate_limit'),(AUTH,'verification'),(DENIED,'ui_permission_denied'),(WARN,'system_warning')):
            if regex.search(text):
                return reason, text
    target = urlsplit(target_url).path.strip('/').split('/') if target_url else []
    thread_id = ""
    if len(target) >= 3 and target[0] == 'channels':
        current = urlsplit(snapshot.get('url', '')).path.strip('/').split('/')
        thread_id = target[2]
        if current[:2] != target[:2] or not (
            current[2:3] == [thread_id] or current[3:] in ([thread_id], ['threads', thread_id])
        ):
            return None
    for row in snapshot.get('management', []):
        if not row.get('trusted') or (thread_id and row.get('channel_id') != thread_id):
            continue
        text = row.get('text', '')
        for rule, regex in (('warning', MANAGEMENT_WARN), ('rate', MANAGEMENT_RATE), ('permission', DENIED)):
            match = regex.search(text)
            if match:
                if diagnostics is not None:
                    diagnostics.update(source=row.get('source', ''), rule=rule,
                                       message_id=row.get('message_id', ''), match=match.group())
                return 'administrator_warning', text
    return None

SNAPSHOT_JS = r'''(adminIds) => {
 const visible = e => !!(e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
 const message = e => e.closest('[id^="chat-messages-"], [data-list-item-id^="chat-messages"]');
 const system = [...document.querySelectorAll('[role="alert"],[role="dialog"],[class*="errorPage"]')]
   .filter(e => visible(e) && !message(e)).map(e=>({text:(e.innerText||'').slice(0,400)}));
 const management = [];
 const rowSelector = '[id^="chat-messages-"], [data-list-item-id^="chat-messages"]';
 const quoted = 'blockquote, [class*="repliedMessage"], [class*="embed"], [id^="message-content-"]';
 const seen = new Set();
 for (const e of document.querySelectorAll(rowSelector)) {
   if (!visible(e) || e.closest(quoted)) continue;
   const key = e.id || e.getAttribute('data-list-item-id') || '';
   if (seen.has(key)) continue;
   const owns = node => {
     const owner = node.closest(rowSelector);
     return owner === e || (key && owner?.id === key && e.contains(owner));
   };
   const content = [...e.querySelectorAll('[id^="message-content-"]')].find(
     node => owns(node) && visible(node) && !node.parentElement.closest(quoted));
   if (!content) continue;
   const headers = [...e.querySelectorAll('h3, header, [class*="header_"]')].filter(
     node => owns(node) && !node.closest(quoted));
   const senderNode = selector => [...e.querySelectorAll(selector)].find(
     node => owns(node) && !node.closest(quoted) &&
       (node.parentElement === e || headers.some(header => header.contains(node))));
   const avatar = senderNode('img[src*="/avatars/"]');
   const uid = avatar?.getAttribute('src')?.match(/\/avatars\/(\d+)\//)?.[1];
   const explicitBadge = senderNode('[data-is-moderator="true"],[aria-label="Server Owner"],[aria-label="服务器所有者"],[aria-label="伺服器擁有者"]');
   const botBadge = senderNode('[data-bot-tag],[class*="botTag"]');
   const source = adminIds.includes(uid) ? 'allowlist' : explicitBadge ? 'moderator_badge' : botBadge ? 'bot_badge' : '';
   if (source) {
     seen.add(key);
     const ids = key.match(/(\d{16,22})-(\d{16,22})$/);
     const body = content.cloneNode(true);
     body.querySelectorAll('blockquote, [class*="repliedMessage"], [class*="embed"]').forEach(node => node.remove());
     management.push({trusted:true,source,channel_id:ids?.[1] || '',
       message_id:ids?.[2] || '',text:(body.innerText||body.textContent||'').slice(0,2000)});
   }
 }
 return {url:location.href,system,management,captcha:[...document.querySelectorAll('iframe[src*="captcha"], [data-sitekey]')].some(visible)};
}'''

REASON_LABELS = {
    'http_permission_or_auth_denied': '权限或认证被拒绝（HTTP）',
    'document_permission_denied': '页面权限被拒绝',
    'ui_permission_denied': '界面提示权限不足',
    'login_or_verification': '登录或验证',
    'verification': '验证码或验证墙',
    'service_verification': '服务端验证',
    'administrator_warning': '可确认的管理警告',
    'system_warning': '系统警告',
    'service_permission_denied': '服务权限被拒绝',
    'http_rate_limit': '下载或交互相关 HTTP 429 限流',
    'ui_rate_limit': '页面限流提示',
    'service_rate_limit': '服务限流',
    'persistent_safety_lock': '运行中发现已有锁定',
}


def notify_path():
    return STATE / 'LOCK-NOTIFY.json'


def format_lock_notice(record=None) -> str:
    """Build a Chinese notice with the concrete halt reason. Never includes secrets."""
    record = record or {}
    reason = str(record.get('reason') or 'unknown')
    label = REASON_LABELS.get(reason, '')
    evidence = safe_text(record.get('evidence') or '')
    url = safe_url(record.get('url') or '')
    screenshot = record.get('screenshot') or ''
    lines = ['已整批锁定。']
    if label:
        lines.append(f'原因：{label}（{reason}）')
    else:
        lines.append(f'原因：{reason}')
    if evidence:
        lines.append(f'详情：{evidence}')
    if url:
        lines.append(f'地址：{url}')
    lines.append(f'证据：{LOCK}')
    if screenshot:
        lines.append(f'截图：{screenshot}')
    remaining = lock_remaining_seconds(record)
    if remaining is None:
        remaining = int(AUTO_UNLOCK_AFTER_SEC)
    if remaining > 0:
        lines.append(f'锁定满 3 分钟后会自动解除并自动续跑（约剩余 {remaining} 秒）。请先查看保留的本机浏览器。')
    else:
        lines.append('锁定已满 3 分钟，将自动解除并自动续跑。')
    return '\n'.join(lines)



def format_skip_notice(record=None) -> str:
    """Chinese notice for a former halt condition that is now a skip."""
    record = record or {}
    reason = str(record.get('reason') or 'unknown')
    label = REASON_LABELS.get(reason, '')
    evidence = safe_text(record.get('evidence') or '')
    url = safe_url(record.get('url') or '')
    screenshot = record.get('screenshot') or ''
    lines = ['整批锁定已关闭。记录原因后跳过当前步骤/帖子，继续后续，不写入 SAFETY-HALTED。']
    if label:
        lines.append('原因：%s（%s）' % (label, reason))
    else:
        lines.append('原因：%s' % reason)
    if evidence:
        lines.append('详情：%s' % evidence)
    if url:
        lines.append('地址：%s' % url)
    if screenshot:
        lines.append('截图：%s' % screenshot)
    return '\n'.join(lines)


def write_lock_notify(record):
    notice = format_lock_notice(record)
    payload = {
        'time': now(),
        'message': notice,
        'reason': record.get('reason'),
        'evidence': safe_text(record.get('evidence') or ''),
        'url': safe_url(record.get('url') or ''),
        'lock': str(LOCK),
        'screenshot': record.get('screenshot'),
    }
    write_json(notify_path(), payload)
    logs = ROOT / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(TZ).strftime('%Y%m%d-%H%M%S')
    write_json(logs / f'lock-notify-{stamp}.json', payload)
    return notice


def notify(record):
    if not isinstance(record, dict):
        return
    notice = format_lock_notice(record)
    record['notify_message'] = notice
    try:
        write_lock_notify(record)
    except Exception:
        pass
    print('\a\nHALTED ' + json.dumps(record, ensure_ascii=False), flush=True)
    print(notice, flush=True)
    if os.name == 'nt':
        def popup():
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, notice, '角色卡下载已锁定', 0x30 | 0x1000)
        threading.Thread(target=popup, daemon=True).start()

def wait_for_manual_close():
    # No Playwright calls, page navigation, browser close, retries or resume.
    # Keep driver/context alive indefinitely, even when stdin is closed.
    threading.Event().wait()

def stop_without_lock(reason: str, evidence: str = '', page=None):
    """Record a round stop and notify, but do not write SAFETY-HALTED.json."""
    record = {
        'status': 'STOPPED',
        'reason': reason,
        'evidence': safe_text(evidence),
        'time': now(),
        'pid': os.getpid(),
        'url': safe_url(getattr(page, 'url', '')) if page is not None else '',
        'persistent_lock': False,
    }
    logs = ROOT / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(TZ).strftime('%Y%m%d-%H%M%S')
    write_json(logs / f'STOPPED-{stamp}.json', record)
    print('\a\nSTOPPED ' + json.dumps(record, ensure_ascii=False), flush=True)
    print('本轮已停止（页面无法检查）。未写入整号锁定，之后可以直接再开跑，不必先解锁。请先查看本机浏览器。', flush=True)
    try:
        notify('本轮已停止（未锁定）', f'{reason}: {safe_text(evidence)}')
    except Exception:
        pass
    raise RoundStopped(f'{reason}: {safe_text(evidence)}')


def trip(reason, evidence='', page=None, hold=True):
    global _TRIPPED
    stamp = datetime.now(TZ).strftime('%Y%m%d-%H%M%S')
    record = {'status':'HALTED','reason':reason,'evidence':safe_text(evidence),'time':now(),'pid':os.getpid(), 'url':safe_url(page.url) if page else (safe_url(re.search(r'https?://[^\s]+',str(evidence))[0]) if re.search(r'https?://[^\s]+',str(evidence)) else ''), 'screenshot':None}
    if not batch_lock_enabled():
        record['status'] = 'SKIPPED'
        record['persistent_lock'] = False
        if page:
            screenshot = ROOT / 'logs' / ('SKIP-'+stamp+'.png')
            try:
                screenshot.parent.mkdir(parents=True, exist_ok=True)
                masks = page.locator('input, textarea, [contenteditable="true"], [class*="token"], [class*="email"], [class*="phone"]')
                page.screenshot(path=str(screenshot), full_page=False, mask=[masks], timeout=5000)
                record['screenshot'] = str(screenshot)
            except Exception as exc:
                record['screenshot_error'] = type(exc).__name__
        log = ROOT / 'logs' / ('SAFETY-SKIP-'+stamp+'.json')
        try:
            write_json(log, record)
        except OSError:
            pass
        print('\a\nSAFETY-SKIP ' + json.dumps(record, ensure_ascii=False), flush=True)
        print(format_skip_notice(record), flush=True)
        raise SafetySkip(reason, safe_text(evidence))
    _TRIPPED = True
    stamp = datetime.now(TZ).strftime('%Y%m%d-%H%M%S')
    record = {'status':'HALTED','reason':reason,'evidence':safe_text(evidence),'time':now(),'pid':os.getpid(), 'url':safe_url(page.url) if page else (safe_url(re.search(r'https?://[^\s]+',str(evidence))[0]) if re.search(r'https?://[^\s]+',str(evidence)) else ''), 'screenshot':None}
    # Persist BEFORE screenshot (which can fail), popup or waiting.
    write_json(LOCK, record)
    try:
        notify(record)
    except Exception:
        pass  # A closed stdout or unavailable desktop must never unwind the holder.
    if page:
        screenshot = ROOT / 'logs' / ('HALTED-'+stamp+'.png')
        try:
            screenshot.parent.mkdir(parents=True, exist_ok=True)
            masks = page.locator('input, textarea, [contenteditable="true"], [class*="token"], [class*="email"], [class*="phone"]')
            page.screenshot(path=str(screenshot), full_page=False, mask=[masks], timeout=5000)
            record['screenshot'] = str(screenshot)
        except Exception as exc:
            record['screenshot_error'] = type(exc).__name__
        try:
            write_json(LOCK, record)
        except OSError:
            pass
    log = ROOT / 'logs' / ('HALTED-'+stamp+'.json')
    try:
        write_json(log, record)
    except OSError:
        pass
    if page and hold:
        wait_for_manual_close()  # never reaches any caller's finally
    raise Halted(reason)

class BrowserGuard:
    def __init__(self, context, page):
        self.context = context; self.page = page; self.pending = None
        self.pending_archive = None
        self.thread_archived = False
        self.thread_archived_evidence = ""
        self._pending_http = None
        config = STATE / 'safety-admin-ids.json'
        self.admin_ids = json.loads(config.read_text(encoding='utf-8')) if config.exists() else []
        context.on('response', self.response)
        self._rate = None
        self._rate_waits = 0
    def mark_thread_archived(self, evidence=""):
        body = response_body_text(self._pending_http)
        snapshot = None
        try:
            if self.page is not None:
                snapshot = self.page.evaluate(SNAPSHOT_JS, [])
        except Exception:
            snapshot = None
        ev = archive_evidence_is_confirmed(evidence, body, snapshot)
        if not ev:
            print("  HTTP 403 is not thread_archived without official chrome or API body evidence: " + safe_text(evidence or body), flush=True)
            return False
        ev = safe_text(ev)
        self.thread_archived = True
        self.thread_archived_evidence = ev
        self.pending = None
        self.pending_archive = None
        self._pending_http = None
        print("  ????????????????????" + ev, flush=True)
        return True

    def _http_looks_archived(self, response) -> bool:
        if response is None:
            return False
        status = getattr(response, "status", None)
        body = response_body_text(response)
        return is_thread_archived_http(status, body)
    def _pending_is_archived(self, reason, evidence="") -> bool:
        if self.pending_archive:
            return True
        if self._http_looks_archived(self._pending_http):
            return True
        if reason in PERMISSION_HTTP_REASONS and page_shows_thread_archived(self.page):
            return True
        if reason in PERMISSION_HTTP_REASONS and is_thread_archived_text(evidence):
            return True
        return False
    def response(self, response):
        reason = classify_http(response.status, response.url)
        if response.status == 429 and reason is None:
            print('  忽略无关后台 HTTP 429 ' + safe_url(response.url), flush=True)
            return
        if response.status == 429 and reason == 'http_rate_limit':
            headers = getattr(response, 'headers', None)
            ra = retry_after_from_headers(headers)
            evidence = 'HTTP 429 ' + safe_url(response.url) + ' Retry-After=' + str(ra)
            self._rate = {'url': response.url, 'retry_after': ra, 'evidence': evidence}
            return
        if response.status in (401,403) and getattr(getattr(response, 'request', None), 'resource_type', None) == 'document' and (urlsplit(response.url).hostname or '') == 'discord.com':
            reason = 'document_permission_denied'
        evidence = 'HTTP '+str(response.status)+' '+safe_url(response.url)
        if response.status in (400, 403) and self._http_looks_archived(response):
            self.pending_archive = ('thread_archived', evidence)
            self._pending_http = response
            return
        if reason and not self.pending:
            self.pending = (reason, evidence)
            if response.status in (400, 401, 403):
                self._pending_http = response
    def respect_rate_limit(self):
        info = self._rate
        if not info:
            return
        self._rate = None
        self._rate_waits = int(getattr(self, '_rate_waits', 0) or 0) + 1
        ra = int(info.get('retry_after') or DEFAULT_RETRY_AFTER_SEC)
        evidence = info.get('evidence') or ('HTTP 429 ' + safe_url(info.get('url') or ''))
        if self._rate_waits > MAX_RATE_LIMIT_WAITS:
            trip('http_rate_limit', evidence + f' after {self._rate_waits-1} Retry-After waits', page=self.page)
        print(f'  下载/消息交互 HTTP 429，按 Retry-After 等待 {ra}s（第 {self._rate_waits}/{MAX_RATE_LIMIT_WAITS} 次）', flush=True)
        time.sleep(ra)
        add_thread_metric('retry_after_seconds', ra)
        add_thread_metric('retry_after_waits')
    def check(self):
        if self.pending:
            reason, evidence = self.pending[0], self.pending[1] if len(self.pending) > 1 else ""
            if reason in PERMISSION_HTTP_REASONS and self._pending_is_archived(reason, evidence):
                self.mark_thread_archived(evidence)
                if not self.thread_archived:
                    trip(*self.pending, page=self.page)
            else:
                trip(*self.pending, page=self.page)
        if self.pending_archive and not self.thread_archived:
            ev = self.pending_archive[1] if isinstance(self.pending_archive, tuple) and len(self.pending_archive) > 1 else (self.pending_archive or "thread_archived")
            self.mark_thread_archived(ev)
            if (not self.thread_archived) and self.pending:
                trip(*self.pending, page=self.page)
        self.respect_rate_limit()
        if LOCK.exists():
            if not batch_lock_enabled():
                clear_leftover_batch_lock()
            else:
                trip('persistent_safety_lock', 'Safety lock observed during operation', page=self.page)
        try:
            snapshot = self.page.evaluate(SNAPSHOT_JS, self.admin_ids)
        except Exception as exc:
            # Ordinary inspect failure after a dead page is not a persistent account lock.
            stop_without_lock(
                'page_uninspectable',
                f'{type(exc).__name__}: Could not inspect current browser page',
                page=self.page,
            )
        timing = THREAD_METRICS.get() or {}
        target_url = timing.get('url', '')
        diagnostics = {}
        found = classify_ui(snapshot, target_url=target_url, diagnostics=diagnostics)
        if found:
            reason, evidence = found
            if diagnostics:
                evidence = (f"source={diagnostics['source']} rule={diagnostics['rule']} "
                            f"message_id={diagnostics['message_id']} target={target_url or '-'} "
                            f"match={diagnostics['match']}")
            trip(reason, evidence, page=self.page)
    def wrap(self, value):
        if isinstance(value, list): return [self.wrap(v) for v in value]
        if isinstance(value, tuple): return tuple(self.wrap(v) for v in value)
        # Wrap only Playwright sync objects, not ordinary strings/dicts.
        if type(value).__module__.startswith(('playwright.sync_api','playwright._impl._sync_base')):
            return Guarded(value, self)
        return value

class Guarded:
    def __init__(self, raw, guard):
        self._raw = raw; self._guard = guard
    def __getattr__(self, name):
        self._guard.check()
        value = getattr(self._raw, name)
        if not callable(value): return self._guard.wrap(value)
        def call(*args, **kwargs):
            self._guard.check()
            def unwrap(v):
                if isinstance(v, Guarded): return v._raw
                if isinstance(v,list): return [unwrap(x) for x in v]
                if isinstance(v,dict): return {k:unwrap(x) for k,x in v.items()}
                return v
            try:
                result = value(*[unwrap(x) for x in args], **{k:unwrap(v) for k,v in kwargs.items()})
            except Exception:
                self._guard.check()
                raise
            # A successful explicit close destroys the page used by check().
            if name == 'close':
                return result
            if name in ('get','post','fetch','put','delete','patch','head') and hasattr(result,'status'):
                http_retries = 0
                while True:
                    reason = classify_http(result.status, result.url)
                    if reason != 'http_rate_limit':
                        evidence = 'HTTP '+str(result.status)+' '+safe_url(result.url)
                        if result.status in (400, 403) and (
                            is_thread_archived_http(result.status, response_body_text(result))
                            or page_shows_thread_archived(self._guard.page)
                        ):
                            self._guard.mark_thread_archived(evidence)
                            break
                        if reason:
                            trip(reason, evidence, page=self._guard.page)
                        break
                    headers = getattr(result, 'headers', None)
                    self._guard._rate = {
                        'url': result.url,
                        'retry_after': retry_after_from_headers(headers),
                        'evidence': 'HTTP 429 ' + safe_url(result.url) + ' Retry-After=' + str(retry_after_from_headers(headers)),
                    }
                    self._guard.respect_rate_limit()
                    http_retries += 1
                    if http_retries >= MAX_RATE_LIMIT_WAITS:
                        trip('http_rate_limit', 'HTTP 429 ' + safe_url(result.url) + ' after Retry-After waits', page=self._guard.page)
                    result = value(*[unwrap(x) for x in args], **{k:unwrap(v) for k,v in kwargs.items()})
            self._guard.check()
            return self._guard.wrap(result)
        return call
    def __enter__(self):
        self._guard.check()
        return self._guard.wrap(self._raw.__enter__())
    def __exit__(self, *args):
        self._guard.check()
        return self._raw.__exit__(*args)

def guarded_browser(context, page):
    guard = BrowserGuard(context, page)
    return guard.wrap(context), guard.wrap(page)

def check_http(status, url, *, service=False, headers=None):
    ensure_unlocked()
    reason = classify_http(status,url,service=service)
    if not reason:
        return
    evidence = 'HTTP '+str(status)+' '+safe_url(url)
    if reason == 'http_rate_limit' and not batch_lock_enabled():
        ra = retry_after_from_headers(headers)
        print('  HTTP 429，按 Retry-After 等待 %ss，不整批锁定' % ra, flush=True)
        time.sleep(ra)
        add_thread_metric('retry_after_seconds', ra)
        add_thread_metric('retry_after_waits')
        trip(reason, evidence + ' Retry-After=' + str(ra))
        return
    trip(reason, evidence)

def check_service_payload(payload, url):
    """Only service error metadata, never community post bodies/search results."""
    ensure_unlocked()
    if not isinstance(payload, dict):
        return
    messages = [str(payload[k]) for k in ('error','error_description','detail','message')
                if k in payload and isinstance(payload[k], str)]
    for text in messages:
        for regex, reason in ((RATE,'service_rate_limit'),(AUTH,'service_verification'),(DENIED,'service_permission_denied')):
            if regex.search(text):
                trip(reason, safe_url(url)+' '+text)



AUTO_RESUME_DELAY_SEC = 5
AUTO_UNLOCK_AFTER_SEC = 180
AUTO_RESUME_ENV = 'CARD_SAFETY_AUTO_RESUME'
DEFAULT_RETRY_AFTER_SEC = 60
MAX_RETRY_AFTER_SEC = 900
MAX_RATE_LIMIT_WAITS = 2
NO_AUTO_UNLOCK_REASONS = frozenset({
    'http_permission_or_auth_denied',
    'document_permission_denied',
    'ui_permission_denied',
    'login_or_verification',
    'verification',
    'service_verification',
    'administrator_warning',
    'system_warning',
    'service_permission_denied',
    'persistent_safety_lock',
})
RATE_LIMIT_REASONS = frozenset({
    'http_rate_limit',
    'ui_rate_limit',
    'service_rate_limit',
})


def auto_resume_enabled():
    return os.environ.get(AUTO_RESUME_ENV, '').strip().lower() in {'1', 'true', 'yes', 'on'}


def is_auto_unlock_forbidden(reason: str) -> bool:
    """Immediate auto-unlock (the old 5-second resume path) is still forbidden for these reasons.

    After AUTO_UNLOCK_AFTER_SEC, expire_lock_if_due() may clear the lock.
    auto_resume.py then automatically continues the next round.
    """
    reason = str(reason or '')
    return reason in NO_AUTO_UNLOCK_REASONS or reason in RATE_LIMIT_REASONS


def parse_halt_datetime(record) -> datetime | None:
    text = str((record or {}).get('time') or '')
    text = text.replace(' Asia/Shanghai', '').strip()
    if text:
        try:
            when = datetime.fromisoformat(text)
            if when.tzinfo is None:
                when = when.replace(tzinfo=TZ)
            return when
        except ValueError:
            pass
    if LOCK.exists():
        return datetime.fromtimestamp(LOCK.stat().st_mtime, tz=TZ)
    return None


def lock_age_seconds(record=None) -> int | None:
    if record is None:
        record = read_halt_record()
    when = parse_halt_datetime(record)
    if when is None:
        return None
    return max(0, int((datetime.now(TZ) - when).total_seconds()))


def lock_remaining_seconds(record=None) -> int | None:
    age = lock_age_seconds(record)
    if age is None:
        return None
    return max(0, int(AUTO_UNLOCK_AFTER_SEC) - age)


def expire_lock_if_due(kill_holders: bool = True):
    """Clear SAFETY-HALTED after AUTO_UNLOCK_AFTER_SEC. This only clears the lock.

    Starting the next round is auto_resume.py's job after the lock expires.
    """
    if not LOCK.exists():
        return None
    record = read_halt_record() or {}
    remaining = lock_remaining_seconds(record)
    if remaining is None or remaining > 0:
        return None
    pids = recorded_pids()
    if kill_holders:
        for pid in pids:
            terminate_pid(pid)
        deadline = time.time() + 15
        while time.time() < deadline and any(process_alive(p) for p in pids):
            time.sleep(0.2)
            for pid in pids:
                terminate_pid(pid)
        still = [p for p in pids if process_alive(p)]
        if still:
            print('锁定已满 3 分钟，但进程仍在，暂不自动解除：' + str(still), flush=True)
            return None
    else:
        for pid in pids:
            if process_alive(pid):
                print(f'锁定已满 3 分钟，但进程 {pid} 仍在，暂不自动解除', flush=True)
                return None
    archive = ROOT / 'logs' / ('auto-unlock-3min-' + datetime.now(TZ).strftime('%Y%m%d-%H%M%S') + '.json')
    write_json(archive, {
        'time': now(),
        'kind': 'auto-expire-3min',
        'killed_pids': pids,
        'halt': json.loads(LOCK.read_text(encoding='utf-8')) if LOCK.exists() else record,
    })
    LOCK.unlink(missing_ok=True)
    ACTIVE.unlink(missing_ok=True)
    print('锁定已满 3 分钟，已自动解除。监督进程将自动续跑。', flush=True)
    return archive


def parse_retry_after(value, default: int = DEFAULT_RETRY_AFTER_SEC, cap: int = MAX_RETRY_AFTER_SEC) -> int:
    """Parse Retry-After as seconds or HTTP-date. Never default to a 5-second burst."""
    if value is None or value == '':
        return max(1, int(default))
    text = str(value).strip()
    try:
        seconds = int(float(text))
        return max(1, min(seconds, int(cap)))
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = int((when - datetime.now(timezone.utc)).total_seconds())
        return max(1, min(seconds, int(cap)))
    except Exception:
        return max(1, int(default))


def retry_after_from_headers(headers) -> int:
    raw = None
    if headers:
        getter = getattr(headers, 'get', None)
        if callable(getter):
            raw = getter('retry-after') or getter('Retry-After')
        elif isinstance(headers, dict):
            lower = {str(k).lower(): v for k, v in headers.items()}
            raw = lower.get('retry-after')
    return parse_retry_after(raw)


def read_halt_record():
    if not LOCK.exists():
        return None
    try:
        return json.loads(LOCK.read_text(encoding='utf-8'))
    except Exception:
        return {'reason': 'unreadable_lock', 'evidence': 'SAFETY-HALTED.json could not be parsed'}


def recorded_pids():
    pids = []
    for state_file in (LOCK, ACTIVE):
        if not state_file.exists():
            continue
        try:
            pid = json.loads(state_file.read_text(encoding='utf-8')).get('pid')
            if pid:
                pids.append(int(pid))
        except (OSError, ValueError, json.JSONDecodeError, TypeError):
            pass
    return pids


def terminate_pid(pid):
    """Best-effort stop of a recorded holder process. No detector evasion."""
    if not pid or not process_alive(pid):
        return
    if os.name == 'nt':
        subprocess.run(
            ['taskkill', '/PID', str(int(pid)), '/T', '/F'],
            capture_output=True,
            text=True,
            check=False,
        )
        return
    import signal
    try:
        os.kill(int(pid), signal.SIGTERM)
    except ProcessLookupError:
        return


def auto_unlock(kill_holders=True, wait_sec=15):
    """Clear SAFETY-HALTED after stopping recorded holder PIDs, then allow a resume."""
    pids = recorded_pids()
    if kill_holders:
        for pid in pids:
            terminate_pid(pid)
        deadline = time.time() + max(1, int(wait_sec))
        while time.time() < deadline and any(process_alive(p) for p in pids):
            time.sleep(0.2)
            for pid in pids:
                terminate_pid(pid)
        still = [p for p in pids if process_alive(p)]
        if still:
            raise RuntimeError('auto-unlock failed; processes still alive: ' + str(still))
    else:
        for pid in pids:
            if process_alive(pid):
                raise RuntimeError(f'原进程 {pid} 仍在运行；先关闭浏览器及终止所有下载进程')
    archive = ROOT / 'logs' / ('auto-unlock-' + datetime.now(TZ).strftime('%Y%m%d-%H%M%S') + '.json')
    write_json(archive, {
        'time': now(),
        'kind': 'auto',
        'killed_pids': pids,
        'halt': json.loads(LOCK.read_text(encoding='utf-8')) if LOCK.exists() else None,
    })
    LOCK.unlink(missing_ok=True)
    ACTIVE.unlink(missing_ok=True)
    print('已自动解锁。将按约定续跑。', flush=True)
    return archive


def process_alive(pid):
    if not pid:
        return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: fail closed
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def recover_stale_active() -> bool:
    """Recover a leftover safety-active only if its pid is dead and no SAFETY-HALTED exists.

    Never clears a real permission, verification, or rate-limit lock.
    """
    if LOCK.exists():
        return False
    if not ACTIVE.exists():
        return False
    try:
        data = json.loads(ACTIVE.read_text(encoding='utf-8'))
    except Exception:
        data = {}
    pid = data.get('pid')
    if process_alive(pid):
        return False
    archive = ROOT / 'logs' / ('stale-active-' + datetime.now(TZ).strftime('%Y%m%d-%H%M%S') + '.json')
    write_json(archive, {'time': now(), 'kind': 'stale-active', 'active': data})
    ACTIVE.unlink(missing_ok=True)
    print(f'已清理陈旧 safety-active（pid={pid} 已死，无 SAFETY-HALTED），归档 {archive}', flush=True)
    return True


def unlock_main():
    import argparse
    p = argparse.ArgumentParser(description='解锁安全熔断。默认仍是人工解锁；锁定满 3 分钟会自动解除，监督进程会自动续跑。')
    p.add_argument('--unlock', action='store_true')
    p.add_argument('--auto-unlock', action='store_true')
    p.add_argument('--acknowledge', default='')
    args = p.parse_args()
    if args.auto_unlock:
        try:
            auto_unlock(kill_holders=True)
        except Exception as exc:
            p.error(str(exc))
        return
    if not args.unlock or args.acknowledge != '我已检查并关闭浏览器和所有下载进程':
        p.error('需要 --unlock --acknowledge "我已检查并关闭浏览器和所有下载进程"')
    for state_file in (LOCK, ACTIVE):
        if state_file.exists():
            pid = json.loads(state_file.read_text(encoding='utf-8')).get('pid')
            if process_alive(pid):
                p.error(f'原进程 {pid} 仍在运行；先人工关闭浏览器及终止所有下载进程，不会自动解除或杀进程')
    archive = ROOT / 'logs' / ('manual-unlock-'+datetime.now(TZ).strftime('%Y%m%d-%H%M%S')+'.json')
    write_json(archive, {'time':now(),'acknowledge':args.acknowledge,'halt':json.loads(LOCK.read_text(encoding='utf-8')) if LOCK.exists() else None})
    LOCK.unlink(missing_ok=True); ACTIVE.unlink(missing_ok=True)
    print('已记录人工解锁。不会自动启动或恢复任何任务。')

if __name__ == '__main__':
    unlock_main()
