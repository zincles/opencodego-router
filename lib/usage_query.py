"""
获取 OpenCode Go 套餐用量余量（5小时 / 每周 / 每月）
依赖：pip install requests
用法：
    python opencode_go_query.py "Fe26.2**..."
    from opencode_go_query import get_opencode_go_usage
"""

import re
import os
import json
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin

import requests

_SITE_URL = "https://opencode.ai"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)

# 进程级 Session：复用 TLS 连接，避免每个请求重新握手（实测能把 26 次握手的
# 12s+ 压到 1 次握手 + keep-alive）。所有 HTTP 都走它。
_session = requests.Session()
_session.headers.update({"User-Agent": _USER_AGENT, "Accept": "*/*"})

# server function hash 缓存：lite.subscription.get 的 hash 是 RSC 构建产物，
# 一次部署内稳定。缓存命中时跳过抓取 ~24 个 JS 文件，单次查询 <1s。
# TTL 24h；命中但调用失败则清缓存回退全量抓取。
_HASH_CACHE_TTL = 86400
try:
    from . import config as _cfg
    _HASH_CACHE_FILE = os.path.join(_cfg.CACHE_DIR, "usage_hash.json")
except Exception:
    _HASH_CACHE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache", "usage_hash.json")


def _load_cached_hash() -> str | None:
    try:
        with open(_HASH_CACHE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("hash") and time.time() - d.get("fetched_at", 0) < _HASH_CACHE_TTL:
            return d["hash"]
    except Exception:
        pass
    return None


def _save_cached_hash(hash_val: str) -> None:
    try:
        os.makedirs(os.path.dirname(_HASH_CACHE_FILE), exist_ok=True)
        with open(_HASH_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"hash": hash_val, "fetched_at": time.time()}, f)
    except Exception:
        pass


def _invalidate_cached_hash() -> None:
    try:
        if os.path.exists(_HASH_CACHE_FILE):
            os.remove(_HASH_CACHE_FILE)
    except Exception:
        pass


def get_opencode_go_usage(auth: str) -> dict:
    """
    输入 OpenCode Go 的 auth cookie 值（浏览器中 Fe26.2**... 格式的 token），
    返回用量字典。

    成功返回:
        {
            "rolling":  {"used_percent": 42.5, "limit_percent": 100.0, "reset_at_date": "2026-07-05T23:59:59Z"},
            "weekly":   {"used_percent": 18.3, "limit_percent": 100.0, "reset_at_date": "2026-07-05T23:59:59Z"},
            "monthly":  {"used_percent": 72.1, "limit_percent": 100.0, "reset_at_date": "2026-07-31T23:59:59Z"},
        }

    失败返回:
        {"error": "错误信息"}

    used_percent:   已用百分比 (0-100), 浮点数
    limit_percent:  上限百分比, 恒为 100
    reset_at_date:  重置时间, ISO 8601 UTC 格式, 可用 datetime.fromisoformat() 解析; 无法获取时为 None
    """

    auth = auth.strip()
    if not auth:
        return {"error": "auth token is empty"}
    cookie = f"auth={auth}"

    # ── 内部 HTTP ──

    def _request(url: str, referer: str = "", extra_headers: dict = None) -> requests.Response:
        headers = {"Cookie": cookie}
        if referer:
            headers["Referer"] = referer
        if extra_headers:
            headers.update(extra_headers)
        try:
            resp = _session.get(url, headers=headers, allow_redirects=True, timeout=30)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            raise RuntimeError(f"HTTP request to {url} failed: {e}")

    # ── Step 1: 发现 workspace ID ──

    def _discover_workspace_id() -> str:
        headers = {"Cookie": cookie}
        try:
            resp = _session.get(f"{_SITE_URL}/auth", headers=headers,
                                allow_redirects=False, timeout=30)
            location = resp.headers.get("Location", "")
            if not location and resp.history:
                location = resp.history[-1].headers.get("Location", resp.url)

            match = re.search(r"/workspace/(wrk_[A-Za-z0-9]+)", location)
            if match:
                return match.group(1)

            resp2 = _session.get(f"{_SITE_URL}/auth", headers=headers,
                                 allow_redirects=True, timeout=30)
            match = re.search(r"/workspace/(wrk_[A-Za-z0-9]+)", resp2.url)
            if match:
                return match.group(1)
        except requests.RequestException as e:
            raise RuntimeError(f"failed to discover workspace ID: {e}")
        raise RuntimeError("could not discover workspace ID from auth redirect")

    # ── Step 2: 提取页面脚本 URL ──

    def _extract_script_urls(page_html: str, page_url: str) -> list[str]:
        matches = re.findall(r"""(?i)(?:src|href)=["']([^"']+\.js[^"']*)["']""", page_html)
        seen = set()
        result = []
        for raw in matches:
            resolved = urljoin(page_url, raw.strip())
            if resolved not in seen:
                seen.add(resolved)
                result.append(resolved)
        return result

    # ── Step 3: 搜索 lite.subscription.get 的 server hash ──

    def _find_subscription_hash(script_urls: list[str], referer: str) -> str:
        queue = list(script_urls)
        seen = set()
        max_scripts = 128

        while queue and len(seen) < max_scripts:
            url = queue.pop(0).strip()
            if not url or url in seen:
                continue
            seen.add(url)

            try:
                body = _request(url, referer).text
            except Exception:
                continue

            ref_matches = re.findall(
                r"""(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*createServerReference\("([0-9a-f]{64})"\)""",
                body
            )
            for var_name, hash_val in ref_matches:
                if re.search(rf"""query\(\s*{re.escape(var_name)}\s*,\s*"lite\.subscription\.get"\s*\)""", body):
                    return hash_val

            dep_matches = re.findall(
                r"""["']((?:\.{1,2}/|/_build/assets/|/)[^"']+\.js[^"']*)["']""",
                body
            )
            for raw in dep_matches:
                resolved = urljoin(url, raw.strip())
                if resolved not in seen:
                    queue.append(resolved)

        raise RuntimeError("lite.subscription.get server function hash not found")

    # ── Step 4: 调用 /_server ──

    def _fetch_usage_server(hash_val: str, workspace_id: str, referer: str) -> str:
        args = json.dumps([workspace_id])
        url = (f"{_SITE_URL}/_server"
               f"?id={urllib.parse.quote(hash_val)}"
               f"&args={urllib.parse.quote(args)}")
        resp = _request(url, referer, extra_headers={
            "X-Server-Id": hash_val,
            "X-Server-Instance": "server-fn:0",
        })
        return resp.text

    # ── Step 5: 解析用量 ──

    def _parse_usage_window(body: str, name: str, now: datetime) -> dict | None:
        pattern = rf"""{re.escape(name)}\s*:\s*(?:\$R\[(\d+)\]\s*=\s*)?(\{{[^}}]*\}}|\$R\[(\d+)\])"""
        match = re.search(pattern, body)
        if not match:
            return None

        obj_str = match.group(2)
        if not obj_str.startswith("{"):
            ref = match.group(1) or match.group(3)
            ref_match = re.search(rf"""\$R\[{re.escape(ref)}\]\s*=\s*(\{{[^}}]*\}})""", body)
            if ref_match:
                obj_str = ref_match.group(1)
            else:
                return None

        if not obj_str:
            return None

        pct_match = re.search(r"usagePercent\s*:\s*([0-9]+(?:\.[0-9]+)?)", obj_str)
        if not pct_match:
            return None

        window = {
            "used_percent": float(pct_match.group(1)),
            "limit_percent": 100.0,
            "reset_at_date": None,
        }
        reset_match = re.search(r"resetInSec\s*:\s*([0-9]+(?:\.[0-9]+)?)", obj_str)
        if reset_match:
            reset_sec = float(reset_match.group(1))
            if reset_sec >= 0:
                window["reset_at_date"] = (now + timedelta(seconds=reset_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return window

    def _empty_window() -> dict:
        return {"used_percent": 0.0, "limit_percent": 100.0, "reset_at_date": None}

    # ── 主流程 ──

    try:
        workspace_id = _discover_workspace_id()
        referer = f"{_SITE_URL}/workspace/{workspace_id}/go"
        now = datetime.now(timezone.utc)

        def _parse_all(body: str):
            rolling = _parse_usage_window(body, "rollingUsage", now)
            weekly = _parse_usage_window(body, "weeklyUsage", now)
            monthly = _parse_usage_window(body, "monthlyUsage", now)
            if not rolling and not weekly and not monthly:
                return None
            return {
                "rolling": rolling or _empty_window(),
                "weekly": weekly or _empty_window(),
                "monthly": monthly or _empty_window(),
            }

        # ① 缓存命中：直接调 /_server，跳过 JS 抓取
        cached_hash = _load_cached_hash()
        if cached_hash:
            try:
                body = _fetch_usage_server(cached_hash, workspace_id, referer)
                parsed = _parse_all(body)
                if parsed:
                    return parsed
            except Exception:
                pass  # hash 过期/失效 → 回退全量
            _invalidate_cached_hash()

        # ② 全量：抓页面 → 找 hash → 调用
        page_urls = [
            f"{_SITE_URL}/workspace/{workspace_id}",
            f"{_SITE_URL}/workspace/{workspace_id}/go",
        ]
        all_script_urls = []
        for page_url in page_urls:
            html = _request(page_url, referer).text
            all_script_urls.extend(_extract_script_urls(html, page_url))

        hash_val = _find_subscription_hash(all_script_urls, referer)
        body = _fetch_usage_server(hash_val, workspace_id, referer)
        parsed = _parse_all(body)
        if not parsed:
            return {"error": "usage data not found in server response"}
        _save_cached_hash(hash_val)
        return parsed
    except Exception as e:
        return {"error": str(e)}


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python opencode_go_query.py <auth_token>")
        sys.exit(1)

    result = get_opencode_go_usage(sys.argv[1])
    if "error" in result:
        print(f"Error: {result['error']}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(result, indent=2, ensure_ascii=False))
