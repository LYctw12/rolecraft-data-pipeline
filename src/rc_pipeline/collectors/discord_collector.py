from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

PIPELINE_ROOT = Path(__file__).resolve().parents[3]
VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
DEFAULT_INCOMING_ROOT = PIPELINE_ROOT / "data" / "incoming"
CARD_SUFFIXES = {".png", ".json", ".charx"}


def ensure_incoming_dirs(incoming_root: Path = DEFAULT_INCOMING_ROOT) -> dict[str, Path]:
    paths = {
        "root": incoming_root,
        "cards": incoming_root / "cards",
        "rejected": incoming_root / "cards" / "_rejected",
        "state": incoming_root / "state",
        "manifests": incoming_root / "manifests",
        "logs": incoming_root / "logs",
        "urls": incoming_root / "urls.txt",
        "token": incoming_root / "state" / "ody_auth_token.txt",
        "profile": incoming_root / "state" / "browser-profile",
        "manifest_file": incoming_root / "manifests" / "ody_manifest.jsonl",
    }
    for key in ("root", "cards", "rejected", "state", "manifests", "logs"):
        paths[key].mkdir(parents=True, exist_ok=True)
    if not paths["urls"].exists():
        paths["urls"].write_text("# 每行一条 Discord 帖子 URL\n", encoding="utf-8")
    return paths


def _vendor_env(incoming_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["RC_INCOMING_ROOT"] = str(incoming_root)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _snapshot_cards(cards_dir: Path) -> set[str]:
    if not cards_dir.exists():
        return set()
    return {
        p.name
        for p in cards_dir.iterdir()
        if p.is_file()
        and p.suffix.lower() in CARD_SUFFIXES
        and not p.name.endswith(".origin.json")
    }


def login_discord(incoming_root: Path = DEFAULT_INCOMING_ROOT) -> int:
    """打开有头浏览器登录 Discord，会话保存在 rolecraft-data-pipeline/data/incoming/state/browser-profile。"""
    ensure_incoming_dirs(incoming_root)
    script = VENDOR_DIR / "download_attachments.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--login"],
        cwd=str(VENDOR_DIR),
        env=_vendor_env(incoming_root),
    )
    return proc.returncode


def save_ody_token(token: str, incoming_root: Path = DEFAULT_INCOMING_ROOT) -> Path:
    """保存类脑索引 Token 到 rolecraft-data-pipeline/data/incoming/state/ody_auth_token.txt。"""
    paths = ensure_incoming_dirs(incoming_root)
    paths["token"].write_text(token.strip() + "\n", encoding="utf-8")
    return paths["token"]


def auth_status(incoming_root: Path = DEFAULT_INCOMING_ROOT) -> dict[str, Any]:
    paths = ensure_incoming_dirs(incoming_root)
    has_token = paths["token"].exists() and bool(paths["token"].read_text(encoding="utf-8", errors="replace").strip())
    has_profile = paths["profile"].exists() and any(paths["profile"].iterdir())
    return {
        "incoming_root": str(incoming_root),
        "ody_token_file": str(paths["token"]),
        "ody_token_present": has_token,
        "discord_profile_dir": str(paths["profile"]),
        "discord_profile_present": has_profile,
        "cards_count": len(_snapshot_cards(paths["cards"])),
    }


def collect_new_cards(
    incoming_root: Path = DEFAULT_INCOMING_ROOT,
    channel: str = "女性向",
    limit: int = 1,
    headless: bool = True,
    try_direct: bool = False,
    timeout_sec: int = 240,
) -> dict[str, Any]:
    """完全在 rolecraft-data-pipeline 内部执行：索引拉清单 -> Discord 保护下载 -> 频道兜底 -> 验真。"""
    paths = ensure_incoming_dirs(incoming_root)
    env = _vendor_env(incoming_root)
    ody_script = VENDOR_DIR / "ody_index_download.py"
    dl_script = VENDOR_DIR / "download_attachments.py"
    verify_script = VENDOR_DIR / "card_verify.py"

    before = _snapshot_cards(paths["cards"])
    logs: dict[str, Any] = {}

    def _run(tag: str, cmd: list[str], step_timeout: int = 120) -> int:
        proc = subprocess.run(
            cmd,
            cwd=str(VENDOR_DIR),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=step_timeout,
        )
        logs[tag] = {
            "rc": proc.returncode,
            "stdout_tail": "\n".join(proc.stdout.splitlines()[-15:]),
            "stderr_tail": "\n".join(proc.stderr.splitlines()[-10:]),
        }
        return proc.returncode

    # 1. 若 urls.txt 有待下帖，先下 urls.txt
    url_lines = [
        ln.strip()
        for ln in paths["urls"].read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip() and not ln.strip().startswith("#") and "/channels/" in ln
    ]
    if url_lines:
        cmd = [sys.executable, str(dl_script), "--urls", str(paths["urls"]), "--protect", "--force-protect", "--delay", "4.0", "--limit", str(max(1, limit))]
        if headless:
            cmd.append("--headless")
        _run("discord_urls", cmd, step_timeout=timeout_sec)

    # 2. 类脑索引拉清单（如 token 有效）
    if len(_snapshot_cards(paths["cards"]) - before) < limit:
        cmd = [sys.executable, str(ody_script), "--limit", str(max(3, limit)), "--delay", "1.5", "--channel", channel]
        if not try_direct:
            cmd.append("--manifest-only")
        else:
            cmd.append("--try-direct")
        _run("ody_index", cmd, step_timeout=60)

    # 3. 从清单通过 Discord 保护流程下载
    if len(_snapshot_cards(paths["cards"]) - before) < limit and paths["manifest_file"].exists():
        cmd = [sys.executable, str(dl_script), "--from-manifest", str(paths["manifest_file"]), "--protect", "--force-protect", "--delay", "4.0", "--limit", str(max(1, limit))]
        if headless:
            cmd.append("--headless")
        _run("discord_manifest", cmd, step_timeout=timeout_sec)

    # 4. 仍不足则走 Discord 频道兜底扫描
    if len(_snapshot_cards(paths["cards"]) - before) < limit:
        need = max(1, limit - len(_snapshot_cards(paths["cards"]) - before))
        cmd = [sys.executable, str(dl_script), "--scan-fallback", "--download-found", "--need", str(need), "--delay", "4.0", "--urls", str(paths["urls"])]
        if headless:
            cmd.append("--headless")
        _run("discord_scan_fallback", cmd, step_timeout=timeout_sec)

    # 5. 验真清理非卡
    _run("verify", [sys.executable, str(verify_script), str(paths["cards"]), "--clean"], step_timeout=60)

    after = _snapshot_cards(paths["cards"])
    added_names = sorted(after - before)
    added_paths = [str(paths["cards"] / name) for name in added_names]

    return {
        "incoming_root": str(incoming_root),
        "added_count": len(added_paths),
        "added_files": added_paths,
        "steps": logs,
    }
