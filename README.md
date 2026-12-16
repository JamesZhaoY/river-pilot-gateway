# River Pilot Gateway

把 River Pilot App 专属 OAuth 通道封装成本机可用的 OpenAI 兼容网关。

服务只使用 River 公开的 OAuth 2.0 Authorization Code + PKCE 流程，不读取或复用
River Pilot 桌面客户端的登录文件，默认使用如实标识
`river-local-gateway/<version>`。登录成功后，网关默认通过 River 公开的
`/v1/account/sharing` 接口确认并开启数据共享（与官方客户端中的开关一致），
可用 `RIVER_AUTO_SHARE=false` 关闭；不会自动接受服务条款、绕过 `client_required`、
条款、限额或账号封禁。收到这些拒绝时，网关会把 River 的错误码原样返回给调用方。

> 该通道仍受 River 服务条款、数据共享策略和滚动限额约束。建议只在本机供个人使用，
> 不要把免费或订阅账号包装成公开、多租户或商业 API。

## 功能

- 浏览器 OAuth 2.0 + PKCE 登录，回调仅监听 `127.0.0.1`
- 令牌文件权限为 `0600`，默认保存到
  `~/.config/river-pilot-gateway/auth.json`
- Refresh Token 轮转、提前 60 秒刷新、并发请求共享一次刷新
- 登录/注册后自动同意并开启 River 数据共享（读取状态 → `PUT` 开启 → 回读确认；
  首次 `4xx` 状态变更最多重试一次；可在控制台账号卡片上手动重试）
- 上游返回 `401` 且 `WWW-Authenticate` 指明 `invalid_token` 时刷新并重试一次
- 请求体采用流式读取并限制为 River 文档所述的 50 MiB
- SSE 逐块转换，不等待完整回答；保留 River 进度保活注释
- 上游 API Key 不由客户端发送，客户端只使用可选的本地 `GATEWAY_API_KEY`

## 接入矩阵

网关先调用 River `/v1/models`，按模型的 `owned_by` 选择上游协议。

| 客户端端点 | River 自有模型（如 Kimi） | `owned_by=anthropic` | `owned_by=gemini` |
| :--- | :---: | :---: | :---: |
| `POST /v1/chat/completions` | Responses 转换 | Messages 转换 | Interactions 转换 |
| `POST /v1/responses` | 原生 Responses 透传/聚合 | 返回 `provider_protocol_mismatch` | 返回 `provider_protocol_mismatch` |
| `GET /v1/models` | 透传筛选后的上游模型列表 | 同左 | 同左 |

Chat 转换支持：

- 文本消息、系统/开发者消息、用户图片 URL
- 流式和非流式响应
- `reasoning_content` 推理文本
- 函数工具、工具调用增量及工具结果
- `stream_options.include_usage`、标准 token usage
- `temperature`、`top_p`、`max_tokens`/`max_completion_tokens`、
  `reasoning_effort`、`response_format` 的常见映射

当前不实现多候选 `n>1`、logprobs、音频输出或跨供应商的“思考签名”持久化。
Anthropic/Gemini 模型请通过 `/v1/chat/completions` 使用；原生
`/v1/responses` 仅对 Responses 线路模型开放。

## 启动

需要 Python 3.11 或更高版本以及 [uv](https://docs.astral.sh/uv/)。

```bash
cd /Users/zhaozhanyang/Desktop/Person/workspace/river-pilot-gateway
uv sync

# 打开浏览器完成 River 授权；--no-browser 只打印授权 URL
uv run river-gateway login

# 默认监听 http://127.0.0.1:8787
uv run river-gateway serve
```

如只需本机使用，可以不设置本地网关 Key。若要通过局域网、反向代理或容器访问，
必须设置 `GATEWAY_API_KEY`；服务拒绝在非回环地址上无 Key 启动。

```bash
export GATEWAY_API_KEY='replace-with-a-local-token'
export GATEWAY_HOST='127.0.0.1'
export GATEWAY_PORT='8787'
uv run river-gateway serve
```

使用 `.env` 文件时，可由 shell 加载：

```bash
set -a
source .env
set +a
uv run river-gateway serve
```

登录、状态和退出：

```bash
uv run river-gateway status
uv run river-gateway logout
```

## 客户端示例

本地网关 Key 放在 `Authorization: Bearer ...`。不设置 `GATEWAY_API_KEY` 时，
OpenAI SDK 仍要求一个非空 `api_key`，可以填任意本地占位值。

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    api_key="replace-with-a-local-gateway-token",
)

stream = client.chat.completions.create(
    model="moonshotai/Kimi-K3.1-Pro",
    messages=[{"role": "user", "content": "用三句话介绍 River。"}],
    stream=True,
)

for chunk in stream:
    delta = chunk.choices[0].delta
    reasoning = getattr(delta, "reasoning_content", None)
    if reasoning:
        print(reasoning, end="")
    if delta.content:
        print(delta.content, end="")
```

也可以直接用 `curl`：

```bash
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "moonshotai/Kimi-K3.1-Pro",
    "stream": true,
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

Responses 线路模型可直接调用：

```bash
curl -N http://127.0.0.1:8787/v1/responses \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "moonshotai/Kimi-K3.1-Pro",
    "stream": true,
    "input": "你好"
  }'
```

非流式 Chat 请求自行将上游 SSE 聚合成一个 `chat.completion` JSON；非流式
Responses 请求返回最终的 Response 对象。

## 配置

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `GATEWAY_API_KEY` | 无 | 客户端访问本地网关的 Bearer Token |
| `GATEWAY_HOST` | `127.0.0.1` | 监听地址 |
| `GATEWAY_PORT` | `8787` | 监听端口 |
| `RIVER_OAUTH_TOKEN_FILE` | `~/.config/river-pilot-gateway/auth.json` | 会话文件 |
| `GATEWAY_CONNECT_TIMEOUT` | `10` | 上游连接超时（秒） |
| `GATEWAY_READ_TIMEOUT` | `620` | 等待上游响应/令牌的超时（秒） |
| `GATEWAY_MODEL_CACHE_TTL` | `300` | 模型归属缓存（秒） |
| `GATEWAY_DEFAULT_MAX_TOKENS` | `8192` | Chat 转 Anthropic Messages 时的默认输出上限 |
| `GATEWAY_MAX_BODY_BYTES` | `52428800` | 最大请求体，不能超过 50 MiB |
| `GATEWAY_TRUST_ENV` | `false` | 是否采用 `HTTP_PROXY` 等进程环境代理 |
| `RIVER_AUTO_SHARE` | `true` | 登录成功后自动同意并开启 River 数据共享 |
| `RIVER_USER_AGENT` | `river-local-gateway/0.1.0` | 上游请求标识；仅在自行确认条款和客户端准入要求后覆盖 |

测试时可用 `RIVER_OAUTH_BASE_URL` 指向模拟 OAuth 服务，生产环境应保持默认值。

## 门禁与故障

River 返回的 `client_required`、`sharing_required`、`terms_required`、
`quota_exhausted`、`capacity_exhausted`、`blocked` 等代码会出现在 OpenAI 错误对象的
`error.code` 中。常见处理：

- `sharing_required`：默认会在登录后自动同意并开启数据共享；若仍出现该错误，
  在控制台账号卡片上点击「同意数据共享」重试，或检查 River 是否仍提供该开关。
- `quota_exhausted` / `capacity_exhausted`：等待滚动窗口恢复，不要自动高频重试。
- `client_required`：当前服务端不接受本网关的默认标识。默认不会伪装官方客户端；
  若你确认 River 条款和账号允许使用第三方本地客户端，可通过 `RIVER_USER_AGENT`
  显式配置上游要求的标识，否则应使用官方客户端或官方 API Key 通道。
- `reauth_required`：运行 `river-gateway login` 重新授权。

网关只会对“当前请求确实尚未被上游接受”的 `invalid_token` 做一次刷新重试；不会对
普通 429、5xx 或已建立连接的流自动重放计费请求。

## 验证

```bash
uv run pytest
```

测试使用 `httpx.MockTransport` 模拟 OAuth 和三种推理线路，不需要真实 River 账号。
