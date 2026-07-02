"""负载均衡：会话识别 + 可插拔策略 + 调度器。"""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from typing import Any, Callable

from . import config
from lib import subscriptions


# ── 会话识别 ──

def _content_to_str(c: Any) -> str:
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(str(p.get("text", p.get("content", ""))) if isinstance(p, dict) else str(p) for p in c)
    if isinstance(c, dict):
        return str(c.get("text", c.get("content", "")))
    return str(c)


def _ctx_size(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        total += len(_content_to_str(m.get("content", "")))
        if isinstance(m.get("tool_calls"), list):
            for tc in m["tool_calls"]:
                try:
                    total += len(json.dumps(tc, ensure_ascii=False))
                except Exception:
                    total += 32
    return total


def identify(body: dict[str, Any]) -> dict[str, Any]:
    msgs = [m for m in (body.get("messages") or []) if isinstance(m, dict)]
    pick = next((m for m in msgs if m.get("role") != "system"), None) or (msgs[0] if msgs else None)
    if pick is None:
        sid = "empty"
    else:
        sid = hashlib.sha1(f"{pick.get('role','')}|{_content_to_str(pick.get('content',''))[:512]}".encode("utf-8", "replace")).hexdigest()
    return {"session_id": sid, "msg_count": len(msgs), "ctx_size": _ctx_size(msgs)}


# ── 策略 ──

def _healthy_only(runtime_subs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    now = time.time()
    return [rs for rs in runtime_subs
            if rs["sub"].get("enabled", True) and rs["sub"].get("api_key")
            and not (rs.get("cooldown_until") and rs["cooldown_until"] > now)]


def _freshest_score(rs: dict[str, Any]) -> float:
    snap = rs.get("usage")
    if not snap or (isinstance(snap, dict) and snap.get("error")):
        return 0.0
    used = (snap.get("monthly") or {}).get("used_percent")
    return -float(used) if used is not None else 0.0


def _round_idx() -> int:
    _round_idx.i = getattr(_round_idx, "i", -1) + 1
    return _round_idx.i


def strategy_round(ctx, runtime_subs):
    pool = sorted(_healthy_only(runtime_subs), key=lambda r: r["sub"]["id"])
    return pool[_round_idx() % len(pool)]["sub"]["id"] if pool else None


def strategy_random(ctx, runtime_subs):
    pool = _healthy_only(runtime_subs)
    return random.choice(pool)["sub"]["id"] if pool else None


def strategy_freshest(ctx, runtime_subs):
    pool = _healthy_only(runtime_subs)
    return max(pool, key=_freshest_score)["sub"]["id"] if pool else None


def strategy_sticky(ctx, runtime_subs):
    prev = ctx.get("prev")
    pool = _healthy_only(runtime_subs)
    if not pool:
        return None
    if prev and prev.get("sub_id") in {r["sub"]["id"] for r in pool}:
        chosen_id = prev["sub_id"]
        prev_ctx, cur_ctx = prev.get("ctx_size") or 0, ctx.get("ctx_size") or 0
        if prev_ctx > 0 and cur_ctx < prev_ctx * config.SHRINK_THRESHOLD:
            rest = [r for r in pool if r["sub"]["id"] != chosen_id]
            if rest:
                return max(rest, key=_freshest_score)["sub"]["id"]
        return chosen_id
    return max(pool, key=_freshest_score)["sub"]["id"]


STRATEGIES: dict[str, Callable] = {
    "round": strategy_round, "random": strategy_random,
    "freshest": strategy_freshest, "sticky": strategy_sticky,
}


# ── 调度器 ──

class Scheduler:
    def __init__(self, strategy_name: str = "sticky"):
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._strategy_name = strategy_name
        self._strategy = STRATEGIES.get(strategy_name, strategy_sticky)
        self._runtime: dict[str, dict[str, Any]] = {}

    def _runtime_subs(self) -> list[dict[str, Any]]:
        now = time.time()
        for r in self._runtime.values():
            if r.get("cooldown_until") and r["cooldown_until"] <= now:
                r["cooldown_until"] = None
        out = []
        for sub in subscriptions.enabled_subs():
            r = self._runtime.setdefault(sub["id"], {"cooldown_until": None, "usage": None, "fails": 0})
            out.append({"sub": sub, "healthy": r["cooldown_until"] is None,
                        "cooldown_until": r["cooldown_until"], "usage": r.get("usage")})
        return out

    def set_usage(self, sub_id: str, usage: dict[str, Any] | None) -> None:
        with self._lock:
            self._runtime.setdefault(sub_id, {})["usage"] = usage

    def mark_fail(self, sub_id: str, cooldown_sec: int | None = None) -> None:
        with self._lock:
            r = self._runtime.setdefault(sub_id, {"cooldown_until": None, "usage": None, "fails": 0})
            r["fails"] = r.get("fails", 0) + 1
            r["cooldown_until"] = time.time() + (cooldown_sec if cooldown_sec is not None else config.SUB_COOLDOWN_SEC)

    def mark_healthy(self, sub_id: str) -> None:
        with self._lock:
            r = self._runtime.setdefault(sub_id, {"cooldown_until": None, "usage": None, "fails": 0})
            r["cooldown_until"] = None
            r["fails"] = 0

    def pick(self, body: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
        info = identify(body)
        with self._lock:
            deadline = time.time() - config.SESSION_IDLE_TTL
            for sid in [s for s, v in self._sessions.items() if v.get("last_seen", 0) < deadline]:
                del self._sessions[sid]
            sid = info["session_id"]
            prev = self._sessions.get(sid)
            chosen = self._strategy({"session_id": sid, "msg_count": info["msg_count"],
                                     "ctx_size": info["ctx_size"], "prev": prev}, self._runtime_subs())
            if chosen and prev:
                prev.update(msg_count=info["msg_count"], ctx_size=info["ctx_size"], last_seen=time.time())
            elif chosen:
                self._sessions[sid] = {"sub_id": chosen, "msg_count": info["msg_count"],
                                       "ctx_size": info["ctx_size"], "last_seen": time.time()}
            return chosen, info

    def rebind(self, session_id: str, sub_id: str) -> None:
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id]["sub_id"] = sub_id
                self._sessions[session_id]["last_seen"] = time.time()

    def set_strategy(self, name: str) -> bool:
        if name not in STRATEGIES:
            return False
        with self._lock:
            self._strategy_name = name
            self._strategy = STRATEGIES[name]
        return True

    @property
    def strategy_name(self) -> str:
        return self._strategy_name

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"strategy": self._strategy_name,
                    "sessions": {k: dict(v) for k, v in self._sessions.items()},
                    "runtime": {k: dict(v) for k, v in self._runtime.items()}}


scheduler = Scheduler(config.DEFAULT_STRATEGY)
