from __future__ import annotations

import http.cookiejar
import json
import urllib.error
import urllib.request
from typing import Any

from rolecraft_knowledge.policy import digest


class RoleCraftClient:
    """幂等推送清洗后的结构化角色档案与 11 维切片至 RoleCraft-AI 知识库。"""

    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.csrf: str = ""

    def login(self) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base_url}/api/v1/auth/login",
            data=json.dumps(
                {"username": self.username, "password": self.password}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.opener.open(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.csrf = str(data.get("csrf") or "")
        return data

    def push_release(self, payload):
        # Include the entire safe release; the caller persists the batch id for retries.
        req = urllib.request.Request(
            f"{self.base_url}/api/v1/sources/structured-ingest",
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": self.csrf,
                "Idempotency-Key": "rcpipe-" + digest(payload),
            },
            method="POST",
        )
        with self.opener.open(req, timeout=60) as response:
            return json.load(response)


def prepare(normalized_files, chunks_file, folder, enrich=False, model=""):
    from collections import defaultdict

    from .release import build_release

    folder.mkdir(exist_ok=True, parents=True)
    groups = defaultdict(list)
    for line in chunks_file.read_text("utf8").splitlines():
        if line.strip():
            c = json.loads(line)
            groups[c["doc_uid"]].append(c)
    safe = []
    rejected = []
    seen = set()
    for file in normalized_files:
        if not file.is_file():
            continue
        for line in file.read_text("utf8").splitlines():
            if not line.strip():
                continue
            d = json.loads(line)
            try:
                payload = build_release(d, groups[d["doc_uid"]], enrich, model)
                if payload["source_uid"] in seen:
                    raise ValueError("来源标识冲突")
                seen.add(payload["source_uid"])
                safe.append(payload)
            except ValueError as error:
                rejected.append({"id": digest(d["doc_uid"]), "reason": str(error)[:80]})
    if not safe and not rejected:
        raise ValueError("找不到标准档案，请先执行 run-all")
    for name, items in [("releases", safe), ("quarantine", rejected)]:
        tmp = folder / (name + ".tmp")
        tmp.write_text(
            "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items),
            encoding="utf8",
        )
        tmp.replace(folder / (name + ".jsonl"))
    return safe, rejected


def push_jsonl_to_rolecraft(
    normalized_files,
    chunks_file,
    base_url,
    username,
    password,
    state_file,
    limit=0,
    dry_run=False,
    enrich=False,
    model="",
):
    import uuid

    folder = state_file.parents[1] / "release"
    safe, rejected = prepare(normalized_files, chunks_file, folder, enrich, model)
    stats = dict(
        releases=len(safe),
        quarantine=len(rejected),
        pending=sum(bool(d["meta"]["triage"]["needs_llm_review"]) for d in safe),
        chunks=sum(len(d["chunks"]) for d in safe),
    )
    if dry_run:
        return stats
    if not username or not password:
        raise ValueError("请配置目标账号与密码")
    client = RoleCraftClient(base_url, username, password)
    client.login()
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state = json.loads(state_file.read_text("utf8")) if state_file.exists() else {}
    scope = digest([client.base_url, "platform-v1"])
    scoped = state.setdefault("destinations", {}).setdefault(scope, {})
    batch = str(uuid.uuid4())
    stats.update(batch_id=batch, submitted=0, skipped=0, failed=0, pending_review=0)

    def checkpoint():
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf8")
        tmp.replace(state_file)

    for payload in safe:
        uid = payload["source_uid"]
        signature = digest(payload)
        last = scoped.get(uid, {})
        if last.get("fingerprint") == signature and last.get("accepted"):
            stats["skipped"] += 1
            continue
        if last.get("fingerprint") != signature:
            last = scoped[uid] = {
                "fingerprint": signature,
                "batch_id": batch,
                "expected_revision": last.get(
                    "revision", last.get("expected_revision")
                ),
            }
            checkpoint()
        try:
            request = payload | {"batch_id": last["batch_id"]}
            if last.get("expected_revision") is not None:
                request["expected_revision"] = last["expected_revision"]
            answer = client.push_release(request)
            last.update(
                accepted=True,
                run_id=answer.get("run_id"),
                revision=answer["revision"],
                source_id=answer["id"],
            )
            stats["submitted"] += 1
            stats["pending_review"] += int(answer["status"] == "pending")
        except (urllib.error.URLError, TimeoutError) as e:
            stats["failed"] += 1
            last["error"] = getattr(e, "code", "connection")
        checkpoint()
        if limit and stats["submitted"] + stats["failed"] >= limit:
            break
    return stats
