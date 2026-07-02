"""反向代理转发核心：注入 Bearer key、流式透传、按 CreditsError/401 切换 key 重试。"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs

import requests

from . import config
from lib import subscriptions
from lib.lb import scheduler

_HOP_HEADERS = {"host", "content-length", "transfer-encoding", "connection",
                "keep-alive", "proxy-authenticate", "proxy-authorization",
                "te", "trailers", "upgrade", "authorization"}


def _is_credits_error(status: int, body_bytes: bytes) -> bool:
    if status == 401:
        return True
    if status in (402, 429):
        try:
            return json.loads(body_bytes.decode("utf-8", "replace")).get("error", {}).get("type") == "CreditsError"
        except Exception:
            return False
    return False


def _forward_once(api_key: str, method: str, path: str, qs: bytes, headers: dict[str, str], body: bytes, stream=True):
    url = f"{config.UPSTREAM.rstrip('/')}/{path.lstrip('/')}"
    fwd = {k: v for k, v in headers.items() if k.lower() not in _HOP_HEADERS}
    fwd["Authorization"] = f"Bearer {api_key}"
    if not any(k.lower() == "accept" for k in fwd):
        fwd["Accept"] = "text/event-stream, application/json"
    params = {k: v for k, v in parse_qs(qs.decode("latin-1")).items()} if qs else None
    return requests.request(method=method, url=url, params=params, headers=fwd,
                            data=body or None, stream=stream, timeout=None if stream else 120,
                            allow_redirects=False)


def _next_after(tried: set[str]) -> str | None:
    pool = [s for s in subscriptions.enabled_subs() if s["id"] not in tried]
    if not pool:
        return None
    snap = scheduler.snapshot()["runtime"]

    def score(s):
        u = snap.get(s["id"], {}).get("usage")
        return -float((u.get("monthly") or {}).get("used_percent") or 0) if u and not u.get("error") else 0.0

    return max(pool, key=score)["id"]


def forward(method: str, path: str, qs: bytes, headers: dict[str, str], body: bytes) -> tuple[Any, dict[str, Any]]:
    parsed = json.loads(body) if body else None
    sub_id, sinfo = scheduler.pick(parsed or {})
    meta: dict[str, Any] = {"tried": [], "strategy": scheduler.strategy_name,
                            "session_id": sinfo.get("session_id")}
    if not sub_id:
        meta["error"] = "no enabled subscription available"
        return None, meta

    tried: set[str] = set()
    current = sub_id
    while len(tried) <= config.MAX_RETRY:
        sub = subscriptions.get(current)
        if not sub or not sub.get("api_key"):
            scheduler.mark_fail(current, 60)
            current = _next_after(tried)
            if not current:
                break
            continue
        tried.add(current)
        meta["tried"].append({"sub_id": current, "name": sub.get("name")})
        try:
            resp = _forward_once(sub["api_key"], method, path, qs, headers, body, stream=True)
        except requests.RequestException as e:
            scheduler.mark_fail(current, 30)
            meta["tried"][-1]["error"] = f"transport: {e}"
            current = _next_after(tried)
            if not current:
                meta["error"] = "all transports failed"
                return None, meta
            continue

        if resp.status_code in (401, 402, 403, 429):
            peek = next(resp.iter_content(2048), b"")
            if _is_credits_error(resp.status_code, peek):
                scheduler.mark_fail(current, config.SUB_COOLDOWN_SEC)
                meta["tried"][-1]["error"] = f"credits/401 (status={resp.status_code})"
                current = _next_after(tried)
                if not current:
                    meta["error"] = "all subscriptions exhausted (CreditsError)"
                    return resp, meta
                continue

        scheduler.mark_healthy(current)
        meta["chosen"] = current
        scheduler.rebind(sinfo["session_id"], current)
        return resp, meta

    meta["error"] = meta.get("error") or "max retries exceeded"
    return None, meta