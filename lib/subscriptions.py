"""订阅池：转发用 api_key，查余量用 cookie（可选）。持久化到 data/subscriptions.json。

临时运行状态（cooldown 截止时间、连续失败计数等）放 lib/lb/runtime.py 的内存里，
这里只管静态持久化字段。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from . import config

_lock = threading.RLock()
_subs: list[dict[str, Any]] = []


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _gen_id() -> str:
    return "sub_" + uuid.uuid4().hex[:8]


def load() -> None:
    global _subs
    with _lock:
        _subs = []
        path = config.SUBSCRIPTIONS_FILE
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            data = []
        if isinstance(data, list):
            _subs = [s for s in data if isinstance(s, dict)]


def _persist_locked() -> None:
    os.makedirs(os.path.dirname(config.SUBSCRIPTIONS_FILE), exist_ok=True)
    tmp = config.SUBSCRIPTIONS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_subs, f, ensure_ascii=False, indent=2)
    os.replace(tmp, config.SUBSCRIPTIONS_FILE)


def list_all() -> list[dict[str, Any]]:
    """返回所有订阅（含 disabled），副本。"""
    with _lock:
        return [dict(s) for s in _subs]


def get(sub_id: str) -> dict[str, Any] | None:
    with _lock:
        for s in _subs:
            if s.get("id") == sub_id:
                return dict(s)
    return None


def add(name: str, api_key: str, cookie: str = "", enabled: bool = True) -> dict[str, Any]:
    api_key = (api_key or "").strip()
    if not api_key:
        raise ValueError("api_key is required")
    sub = {
        "id": _gen_id(),
        "name": (name or "untitled").strip() or "untitled",
        "api_key": api_key,
        "cookie": (cookie or "").strip(),
        "enabled": bool(enabled),
        "added_at": _now_iso(),
    }
    with _lock:
        _subs.append(sub)
        _persist_locked()
    return sub


def remove(sub_id: str) -> bool:
    with _lock:
        n = len(_subs)
        _subs[:] = [s for s in _subs if s.get("id") != sub_id]
        changed = len(_subs) != n
        if changed:
            _persist_locked()
    return changed


def set_field(sub_id: str, **fields) -> dict[str, Any] | None:
    with _lock:
        for s in _subs:
            if s.get("id") == sub_id:
                for k, v in fields.items():
                    if k in ("name", "api_key", "cookie"):
                        s[k] = (v or "").strip() if k != "name" else (v or "").strip()
                    elif k == "enabled":
                        s[k] = bool(v)
                _persist_locked()
                return dict(s)
    return None


def enabled_subs() -> list[dict[str, Any]]:
    """启用的、有 api_key 的订阅，副本。"""
    with _lock:
        return [dict(s) for s in _subs if s.get("enabled", True) and s.get("api_key")]


def get_key(sub_id: str) -> str | None:
    with _lock:
        for s in _subs:
            if s.get("id") == sub_id:
                return s.get("api_key") or None
    return None