"""Flask 应用：/v1 反向代理 + /admin 管理面板，单文件两蓝图。"""
from __future__ import annotations

import json
import os
import time
from typing import Any

import requests as http_requests
from flask import Blueprint, Flask, Response, jsonify, redirect, render_template, request, session, stream_with_context, url_for

from . import config
from . import subscriptions
from .lb import scheduler
from .proxy import forward
from .usage_query import get_opencode_go_usage

_TPL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")


def create_app() -> Flask:
    subscriptions.load()
    app = Flask(__name__, template_folder=_TPL)
    # session 签名密钥：优先用 ADMIN_TOKEN，否则用 ADMIN_PASSWORD，再不济随机生成（每次重启失效）
    app.secret_key = (config.ADMIN_TOKEN or config.ADMIN_PASSWORD
                      or os.urandom(32).hex())
    app.register_blueprint(proxy_bp)
    app.register_blueprint(admin_bp)
    return app


# ═══════════════════════════════════════════════════
#  /v1 反向代理
# ═══════════════════════════════════════════════════
proxy_bp = Blueprint("proxy", __name__)


def _proxy_authorized() -> bool:
    """转发鉴权：ROUTER_TOKEN 留空时仅本机；设了则校验 Bearer/X-Router-Token。"""
    if not config.ROUTER_TOKEN:
        return request.remote_addr in ("127.0.0.1", "::1", "localhost")
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:] == config.ROUTER_TOKEN
    return request.headers.get("X-Router-Token") == config.ROUTER_TOKEN


@proxy_bp.before_request
def _proxy_guard():
    if not _proxy_authorized():
        return Response(json.dumps({"error": {"type": "Unauthorized",
                                             "message": "invalid or missing router token"}},
                                   ensure_ascii=False),
                        status=401, mimetype="application/json")


def _info_header(meta: dict[str, Any]) -> str:
    chosen = meta.get("chosen") or "-"
    tried = ",".join(t.get("sub_id", "?") for t in meta.get("tried", []))
    return f"chosen={chosen}; tried={tried}; strategy={meta.get('strategy','-')}"


@proxy_bp.route("/v1/<path:path>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def proxy_v1(path: str):
    resp, meta = forward(request.method, path, request.query_string,
                         {k: v for k, v in request.headers.items()},
                         request.get_data() or b"")
    if resp is None:
        return Response(json.dumps({"error": {"type": "RouterError", "message": meta.get("error", "unknown")}},
                                   ensure_ascii=False),
                        status=503, mimetype="application/json",
                        headers={"X-Router-Info": _info_header(meta)})
    if request.method == "POST" and "chat/completions" in path:
        def generate():
            try:
                for chunk in resp.iter_content(8096):
                    if chunk:
                        yield chunk
            finally:
                resp.close()
        return Response(stream_with_context(generate()), status=resp.status_code,
                        headers={"Content-Type": resp.headers.get("Content-Type", "text/event-stream"),
                                 "Cache-Control": "no-cache", "X-Accel--Buffering": "no",
                                 "X-Router-Info": _info_header(meta)})
    out_headers = {k: resp.headers[k] for k in ("Content-Type", "Content-Length", "Cache-Control") if k in resp.headers}
    out_headers["X-Router-Info"] = _info_header(meta)
    return Response(resp.content, status=resp.status_code, headers=out_headers)


# ═══════════════════════════════════════════════════
#  /admin 管理面板
# ═══════════════════════════════════════════════════
admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

_TEST_MODEL = "deepseek-v4-flash"


def _authorized() -> bool:
    # ① 启用登录面板：检查 session
    if config.ADMIN_USER and config.ADMIN_PASSWORD:
        return session.get("admin") is True
    # ② 未注册（ADMIN_USER/PASSWORD 任一为空）→ 强制走注册流程，拒绝一切访问
    if not config.ADMIN_USER or not config.ADMIN_PASSWORD:
        return False
    # ③ 老式 token：本机或 header/cookie token
    if not config.ADMIN_TOKEN:
        return request.remote_addr in ("127.0.0.1", "::1", "localhost")
    return (request.headers.get("X-Admin-Token") or request.args.get("token")
            or request.cookies.get("admin_token")) == config.ADMIN_TOKEN


@admin_bp.before_request
def _guard():
    # login/logout/register 页面本身放行
    if request.endpoint in ("admin.login", "admin.logout"):
        return None
    if _authorized():
        return None
    # 未登录 → 跳登录页（首次未注册时 login 自己显示注册表单）
    if not config.ADMIN_USER or not config.ADMIN_PASSWORD:
        if request.path.startswith("/admin/subs") or request.path.startswith("/admin/config") \
                or request.path.startswith("/admin/strategy"):
            return Response('{"error":"unauthorized"}', status=401, mimetype="application/json")
        return redirect(url_for("admin.login"))
    # 已注册但未登录
    if config.ADMIN_USER and config.ADMIN_PASSWORD:
        if request.path.startswith("/admin/subs") or request.path.startswith("/admin/config") \
                or request.path.startswith("/admin/strategy"):
            return Response('{"error":"unauthorized"}', status=401, mimetype="application/json")
        return redirect(url_for("admin.login"))
    return Response("forbidden", status=403)


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    has_account = bool(config.ADMIN_USER and config.ADMIN_PASSWORD)
    if request.method == "POST":
        u, p = request.form.get("user", ""), request.form.get("password", "")
        if not has_account:
            # 首次注册：写入 config 并登录
            if not u or not p:
                return render_template("login.html", mode="register", error="用户名和密码不能为空"), 400
            if p != request.form.get("password2", ""):
                return render_template("login.html", mode="register", error="两次输入的密码不一致"), 400
            config.save({"ADMIN_USER": u, "ADMIN_PASSWORD": p})
            session["admin"] = True
            return redirect(url_for("admin.index"))
        # 已有账户 → 登录
        if u == config.ADMIN_USER and p == config.ADMIN_PASSWORD:
            session["admin"] = True
            return redirect(url_for("admin.index"))
        return render_template("login.html", mode="login", error="用户名或密码错误"), 401
    return render_template("login.html", mode="register" if not has_account else "login", error=None)


@admin_bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("admin.login"))


def _sub_view(sub: dict[str, Any]) -> dict[str, Any]:
    snap = scheduler.snapshot()["runtime"].get(sub["id"], {})
    return {"id": sub["id"], "name": sub.get("name", ""), "enabled": sub.get("enabled", True),
            "has_key": bool(sub.get("api_key")), "has_cookie": bool(sub.get("cookie")),
            "api_key": sub.get("api_key", ""), "cookie": sub.get("cookie", ""),
            "added_at": sub.get("added_at"),
            "cooldown_until": snap.get("cooldown_until"), "fails": snap.get("fails", 0),
            "usage": snap.get("usage")}


@admin_bp.route("/")
def index():
    return render_template("admin.html",
                           subs=[_sub_view(s) for s in subscriptions.list_all()],
                           snap=scheduler.snapshot(), strategy=scheduler.strategy_name,
                           now=time.time(), config=config,
                           has_login=bool(config.ADMIN_USER and config.ADMIN_PASSWORD))


@admin_bp.route("/subs", methods=["GET"])
def list_subs():
    return jsonify([_sub_view(s) for s in subscriptions.list_all()])


@admin_bp.route("/subs", methods=["POST"])
def add_sub():
    data = request.get_json(silent=True) or request.form.to_dict()
    try:
        sub = subscriptions.add(name=data.get("name", ""), api_key=data.get("api_key", ""),
                                cookie=data.get("cookie", ""),
                                enabled=str(data.get("enabled", "true")).lower() not in ("false", "0", "off"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if request.form.get("_redirect"):
        return redirect(url_for("admin.index"))
    return jsonify(_sub_view(sub)), 201


@admin_bp.route("/subs/<sub_id>/edit", methods=["POST"])
def edit_sub(sub_id: str):
    fields: dict[str, Any] = {}
    for k in ("name", "api_key", "cookie"):
        v = request.form.get(k)
        if v is not None:
            fields[k] = v
    if "enabled" in request.form:
        fields["enabled"] = request.form.get("enabled") == "on"
    subscriptions.set_field(sub_id, **fields)
    return redirect(url_for("admin.index"))


@admin_bp.route("/subs/<sub_id>", methods=["DELETE"])
def del_sub(sub_id: str):
    ok = subscriptions.remove(sub_id)
    return jsonify({"ok": ok}), 200 if ok else 404


@admin_bp.route("/subs/<sub_id>", methods=["PATCH"])
def patch_sub(sub_id: str):
    data = request.get_json(silent=True) or request.form.to_dict()
    fields = {k: data[k] for k in ("name", "api_key", "cookie", "enabled") if k in data}
    sub = subscriptions.set_field(sub_id, **fields)
    return jsonify(_sub_view(sub)) if sub else (jsonify({"error": "not found"}), 404)


@admin_bp.route("/strategy", methods=["POST"])
def set_strategy():
    name = (request.get_json(silent=True) or {}).get("name") or request.args.get("name")
    if not scheduler.set_strategy(name):
        return jsonify({"error": "unknown strategy"}), 400
    return jsonify({"strategy": scheduler.strategy_name})


@admin_bp.route("/config", methods=["GET"])
def get_config():
    return jsonify(config.get_all())


@admin_bp.route("/config", methods=["PUT"])
def set_config():
    data = request.get_json(silent=True) or {}
    data = {k: v for k, v in data.items() if k in config.fields()}
    saved = config.save(data)
    if "DEFAULT_STRATEGY" in data:
        scheduler.set_strategy(saved["DEFAULT_STRATEGY"]["value"])
    return jsonify(saved)


@admin_bp.route("/subs/<sub_id>/test", methods=["POST"])
def test_sub(sub_id: str):
    sub = subscriptions.get(sub_id)
    if not sub:
        return jsonify({"error": "not found"}), 404
    api_key = sub.get("api_key") or ""
    if not api_key:
        return jsonify({"ok": False, "error": "no api_key configured"}), 400
    url = f"{config.UPSTREAM.rstrip('/')}/chat/completions"
    body = json.dumps({"model": _TEST_MODEL, "messages": [{"role": "user", "content": "返回OK即可"}],
                       "max_tokens": 1024, "stream": False}).encode("utf-8")
    t0 = time.time()
    try:
        r = http_requests.post(url, headers={"Authorization": f"Bearer {api_key}",
                                             "Content-Type": "application/json"},
                               data=body, timeout=60, allow_redirects=False)
        latency = int((time.time() - t0) * 1000)
        text = r.text or ""
        try:
            j = json.loads(text)
            err = (j.get("error") or {}) if isinstance(j, dict) else {}
        except Exception:
            j, err = None, {}
        ok = r.status_code == 200
        sample = ""
        if ok and isinstance(j, dict) and j.get("choices"):
            m = j["choices"][0].get("message", {})
            sample = (m.get("content") or m.get("reasoning_content") or "").strip()
        return jsonify({"ok": ok, "status": r.status_code, "latency_ms": latency,
                        "error_type": err.get("type"), "message": err.get("message", ""),
                        "sample": sample[:120] if ok else text[:160]})
    except http_requests.RequestException as e:
        return jsonify({"ok": False, "error": f"transport: {e}",
                        "latency_ms": int((time.time() - t0) * 1000)}), 502


@admin_bp.route("/subs/<sub_id>/usage", methods=["POST"])
def query_usage(sub_id: str):
    sub = subscriptions.get(sub_id)
    if not sub:
        return jsonify({"error": "not found"}), 404
    cookie = (sub.get("cookie") or "").strip()
    if not cookie:
        return jsonify({"ok": False, "error": "未配置 cookie，无法查询用量"}), 400
    t0 = time.time()
    result = get_opencode_go_usage(cookie)
    latency = int((time.time() - t0) * 1000)
    if "error" in result:
        return jsonify({"ok": False, "error": result["error"], "latency_ms": latency}), 502
    scheduler.set_usage(sub_id, result)
    return jsonify({"ok": True, "usage": result, "latency_ms": latency})