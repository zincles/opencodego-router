# OpenCode GO Router

有多个 OpenCode GO 订阅？苦于无法管理？本项目整理你的多个 GO 订阅：
**负载均衡**地把请求转发到上游，并用网页 Cookie 查询余量。

## 快速开始

```bash
pip install flask requests
python main.py
# → http://127.0.0.1:8787/admin
```

首次访问 `/admin` 会进入**注册界面**，创建管理员账户后即可管理订阅。
之后客户端把 base_url 指向 `http://<host>:<port>/v1`，
Authorization 填 `Bearer <ROUTER_TOKEN>`（本机用且 ROUTER_TOKEN 留空时可省略）——
router 校验后注入被选中订阅的真实 Bearer key 转发到上游。

## 功能

- **反向代理** `/v1/*` → `https://opencode.ai/zen/go/v1/*`，流式透传
- **负载均衡**：sticky（会话粘性 + compact 重分配）/ round / random / freshest
- **自动容错**：上游返回 `401 CreditsError` → 标记该 key 耗尽并切换下一把
- **余量查询**：用网页 Cookie 走 opencode.ai 站内 `lite.subscription.get` 查 rolling/weekly/monthly
- **WebUI**：`/admin` 增删订阅、编辑 key/cookie、测试连通性、查用量、调配置、生成转发密钥
- **登录面板**：首次访问注册管理员账户，之后凭账户/密码登录 session

## 目录结构

```
opencodego-router/
  main.py            启动入口
  lib/
    __init__.py
    config.py        配置：默认值 + config/config.json 持久化
    web.py           /v1 反向代理 + /admin 管理面板（两个蓝图）
    lb.py            负载均衡：会话指纹 + 可插拔策略 + 调度器
    proxy.py         转发核心：注入 Bearer、流式透传、CreditsError 重试
    subscriptions.py 订阅池：增删改查 + 持久化
    usage_query.py   用量查询：抓站内 server function，含 hash 缓存
  templates/
    admin.html       管理面板
    login.html       登录/注册面板
  config/            (gitignore)
    config.json          通用配置（含管理员账户、转发密钥）
    subscriptions.json   订阅池（key + 对应 cookie）
  cache/             (gitignore)
    usage_hash.json      server function hash 缓存
```

## 核心机制

### 订阅

```python
Subscription = {
    "id": "sub_<uuid8>",
    "name": "工作号-1",
    "api_key": "sk-...",         # 转发用 Bearer key（必需）
    "cookie": "Fe26.2**...",     # opencode.ai 网页 auth cookie（可选，仅用于查余量）
    "enabled": True,
}
```

转发走 `Authorization: Bearer sk-...`；用量查询另走网页 cookie（opencode 不对外提供用量 API）。
一个 key 对应一个 cookie。

### 调度

OpenAI 兼容端点无 session id，每个请求带完整 `messages`。用 messages 首条非 system 消息的
`role+content` 做 sha1 指纹作为 `session_id`。

**sticky 策略**（默认）：
- 同会话粘性沿用同一 key，上下文正常增长/持平时不切换
- 上下文显著缩小（`ctx_size < 上次 × 0.6`，疑似 compact）→ 按余量最多重分配到另一把
- 原 key 401/冷却 → 切到 freshest

其余策略：`round`（轮询）、`random`（随机）、`freshest`（余量最多优先）。
策略可在 `/admin` 实时切换或改 `config/config.json`。

### 用量查询优化

`usage_query.py` 查一次余量要：抓工作区页面 → 抓 ~24 个 JS 找 `lite.subscription.get` 的
server function hash → 调 `/_server`。

三步优化：
1. `requests.Session` 复用 TLS 连接（26 次握手 → 1 次）
2. 缓存 server function hash 到 `cache/usage_hash.json`（24h TTL），命中后跳过全部 JS 抓取
3. 失败自动回退全量抓取并刷新缓存

实测：冷启动 ~8s，缓存命中 <1s。

### 转发容错

- 上游 401/`CreditsError` → 标记该 key 耗尽（冷却 `SUB_COOLDOWN_SEC`），自动重试下一把
- 传输异常 → 短冷却 30s 后重试
- 同一请求最多 `MAX_RETRY` 次重试
- 响应头 `X-Router-Info` 带 `chosen/tried/strategy` 调试信息

## 配置

`/admin` 的「配置」区直接编辑并写盘 `config/config.json`；列表项说明：

| 参数 | 默认 | 说明 |
|---|---|---|
| `UPSTREAM` | `https://opencode.ai/zen/go/v1` | 上游 |
| `DEFAULT_STRATEGY` | `sticky` | sticky\|round\|random\|freshest |
| `MAX_RETRY` | `2` | 单请求重试次数 |
| `SUB_COOLDOWN_SEC` | `300` | key 耗尽后冷却秒数 |
| `SESSION_IDLE_TTL` | `1800` | 会话粘性表空闲过期 |
| `SHRINK_THRESHOLD` | `0.6` | compact 检测阈值 |
| `USAGE_CACHE_TTL` | `600` | 用量缓存 TTL（秒，预留） |
| `LISTEN_HOST/PORT` | `127.0.0.1:8787` | 监听 |
| `ROUTER_TOKEN` | 空 | 转发鉴权，客户端用 `Bearer <ROUTER_TOKEN>`；留空仅本机 |
| `ADMIN_TOKEN` | 空 | 老式管理面板 token（header/cookie），留空仅本机 |
| `ADMIN_USER` | 空 | 管理员用户名，与 `ADMIN_PASSWORD` 同时设置启用登录面板 |
| `ADMIN_PASSWORD` | 空 | 管理员密码，与 `ADMIN_USER` 同时设置启用登录面板 |

> 鉴权优先级：`ADMIN_USER`+`ADMIN_PASSWORD` 设置 → 登录面板；否则 → `ADMIN_TOKEN`（本机或 token）。
> 转发鉴权独立于管理面板鉴权，互不影响。

## 技术栈

Flask + requests，单进程 `threaded=True`。