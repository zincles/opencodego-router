"""全局配置。单一真相源：config/config.json。

启动时从 json 加载；前端 /admin/config 编辑 = 直接改 json。
环境变量保留作为可选的一次性 override（容器部署用），不回写 json。
DATA_DIR / SUBSCRIPTIONS_FILE 等程序路径由本模块计算，不入 json。
"""
from __future__ import annotations

import json
import os
from typing import Any

# ── 可编辑字段及其默认值/类型 ──
# 顺序即前端展示顺序
_FIELDS: dict[str, dict[str, Any]] = {
    "UPSTREAM":                  {"default": "https://opencode.ai/zen/go/v1", "type": "str",   "desc": "上游 OpenAI 兼容端点"},
    "DEFAULT_STRATEGY":          {"default": "sticky",                       "type": "str",   "desc": "调度策略: sticky|round|random|freshest", "options": ["sticky", "round", "random", "freshest"]},
    "MAX_RETRY":                 {"default": 2,                              "type": "int",   "desc": "单请求失败回退次数"},
    "SUB_COOLDOWN_SEC":          {"default": 300,                            "type": "int",   "desc": "key 触发 CreditsError 后冷却秒数"},
    "SESSION_IDLE_TTL":          {"default": 1800,                            "type": "int",   "desc": "会话空闲多久后清出粘性表（秒）"},
    "SHRINK_THRESHOLD":          {"default": 0.6,                             "type": "float", "desc": "上下文缩到上次的多少视作 compact（0-1）"},
    "USAGE_CACHE_TTL":           {"default": 600,                             "type": "int",   "desc": "用量缓存 TTL（秒）"},
    "BACKGROUND_REFRESH_INTERVAL":{"default": 300,                            "type": "int",   "desc": "后台用量刷新间隔（秒，预留）"},
    "LISTEN_HOST":               {"default": "127.0.0.1",                     "type": "str",   "desc": "监听地址"},
    "LISTEN_PORT":               {"default": 8787,                            "type": "int",   "desc": "监听端口"},
    "ROUTER_TOKEN":              {"default": "",                              "type": "str",   "desc": "转发鉴权 token，客户端用 Authorization: Bearer <ROUTER_TOKEN>；留空仅允许本机访问", "secret": True},
    "ADMIN_TOKEN":               {"default": "",                              "type": "str",   "desc": "管理面板鉴权 token（header/cookie），留空仅允许本机访问", "secret": True},
    "ADMIN_USER":                {"default": "",                              "type": "str",   "desc": "管理员用户名，与 ADMIN_PASSWORD 同时设置时启用登录面板"},
    "ADMIN_PASSWORD":            {"default": "",                              "type": "str",   "desc": "管理员密码，与 ADMIN_USER 同时设置时启用登录面板", "secret": True},
}

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONFIG_DIR = os.path.join(_ROOT, "config")
_CONFIG_FILE = os.path.join(_CONFIG_DIR, "config.json")
SUBSCRIPTIONS_FILE = os.path.join(_CONFIG_DIR, "subscriptions.json")
CACHE_DIR = os.path.join(_ROOT, "cache")


def _coerce(name: str, value: Any) -> Any:
    spec = _FIELDS[name]
    t = spec["type"]
    try:
        if t == "int":
            return int(value)
        if t == "float":
            return float(value)
        if t == "str":
            return str(value)
    except (TypeError, ValueError):
        return spec["default"]
    return value


def _load_from_file() -> dict[str, Any]:
    try:
        with open(_CONFIG_FILE, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, OSError):
        pass
    return {}


def _apply() -> None:
    """根据 _FIELDS + json + 环境变量 给模块级变量赋值。优先级：env > json > default。"""
    file_vals = _load_from_file()
    for name, spec in _FIELDS.items():
        env_key = "OCGR_" + name
        if env_key in os.environ:
            val = _coerce(name, os.environ[env_key])
        elif name in file_vals:
            val = _coerce(name, file_vals[name])
        else:
            val = spec["default"]
        globals()[name] = val


def reload() -> None:
    """重新读 json 并刷新模块级变量。admin 改完配置后调用。"""
    _apply()


def save(values: dict[str, Any]) -> dict[str, Any]:
    """用 values 覆盖并落盘 json，再 reload。返回保存后的全量配置。"""
    os.makedirs(_CONFIG_DIR, exist_ok=True)
    merged = _load_from_file()
    for name in _FIELDS:
        if name in values:
            merged[name] = _coerce(name, values[name])
    tmp = _CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _CONFIG_FILE)
    reload()
    return get_all()


def get_all() -> dict[str, Any]:
    """当前生效值（含类型/描述/secret 标记），供前端渲染。"""
    out = {}
    for name, spec in _FIELDS.items():
        out[name] = {
            "value": globals().get(name, spec["default"]),
            "type": spec["type"],
            "desc": spec["desc"],
            "secret": spec.get("secret", False),
            "options": spec.get("options"),
        }
    return out


def fields() -> dict[str, dict[str, Any]]:
    return _FIELDS


# 启动时加载
_apply()