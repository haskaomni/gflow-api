# gflow-api（中文说明）

把 [gflow-cli](https://github.com/ffroliva/gflow-cli) 打包成**一个 Docker 容器**，
对外提供 Google Flow 的 API（Nano Banana 图片、Veo/Omni 视频、图层分解），
内置浏览器和 noVNC 远程桌面。

- **MCP**：`http://<主机>:9008/mcp`（streamable-http，无状态 JSON）
- **REST（OpenRouter 风格）**：`/api/v1/images/generations`、`/api/v1/videos`
- **noVNC**：`http://<主机>:6080`，用于登录 Google、处理上传条款、排障

## 快速开始（amd64）

### 方式一：一行 `docker run`（直接拉取 GHCR 预构建镜像）

```bash
docker run -d --name gflow-api --restart unless-stopped \
  -p 9008:9008 -p 127.0.0.1:6080:6080 \
  --security-opt seccomp=unconfined \
  -v gflow-data:/data \
  -v gflow-auth:/home/flow/.local/share/gflow-cli \
  ghcr.io/haskaomni/gflow-api:latest
```

> `--security-opt seccomp=unconfined` 用于在 Docker 内启用 Chrome 沙箱；两个 `-v` 卷用于持久化 API token/输出文件与 Google 登录态。

### 方式二：Docker Compose

```bash
docker compose up -d
# 更新镜像：docker compose pull && docker compose up -d
```

### 首次登录与自检

```bash
# 1) 首次启动且未登录时，容器会自动在桌面拉起 Chrome 登录页；
#    直接打开 http://127.0.0.1:6080 （noVNC）登录 Google 直到 Flow 编辑器出现即可
#    （如窗口已超时或需换号，可手动执行 ./scripts/login.sh）
# 2) 自检（模型列表 + 余额，不扣费）
./scripts/smoke.sh
```

- API 一律 `Authorization: Bearer <token>`；不设 `GFLOW_MCP_TOKEN` 时首启自动生成，
  打印在容器日志并写入 `/data/daemon.token`。
- 两个卷：`/data`（产物/任务/token）、`/home/flow/.local/share/gflow-cli`（Google 登录态）。
- `GFLOW_PROJECT` 默认留空由 `gflow` 自动建项目并复用；noVNC 默认仅绑定 `127.0.0.1:6080`，公网可通过 SSH 转发或设 `VNC_PASSWORD` + `GFLOW_NOVNC_BIND` 访问。

## 用法

所有请求带 `Authorization: Bearer <token>`，base 为 `http://<主机>:9008`；路径同时支持 `/api/v1/...`（OpenRouter 风格）和 `/v1/...`（OpenAI SDK `base_url = http://<主机>:9008/v1`）。

### 图片

```bash
curl -X POST http://<主机>:9008/api/v1/images/generations \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/gemini-nano-banana-3","prompt":"a teapot on a wooden table","size":"16:9"}'
# → {"created":...,"data":[{"b64_json":"..."}],"files":["/data/output/..."],"aspect":"16:9"}
```

OpenAI SDK 直接可用：`base_url="http://<主机>:9008/v1"`、`api_key=TOKEN`。
`size` 可传 `"WxH"`（自动取最近画幅）或直接传 `1:1 / 16:9 / 9:16 / 4:3 / 3:4`；
`quality/style/user` 忽略；`response_format` 只支持 `b64_json`。

### 图层分解

```bash
# 服务端路径或 Flow media UUID
curl -X POST http://<主机>:9008/api/v1/images/generations \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/nano-banana-3-layer-decomposition","source":"/data/output/api/.../image.png"}'

# base64 data URL 或 HTTP(S) URL（远程客户端）
curl -X POST http://<主机>:9008/api/v1/images/generations \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/nano-banana-3-layer-decomposition",
       "input_references":[{"type":"image_url","image_url":{"url":"data:image/png;base64,...."}}]}'
# → data[] 每项 {b64_json, layer, role: background|foreground}，另有 files / layer_count
```

### 视频（异步）

```bash
# 1) 提交
JOB=$(curl -sS -X POST http://<主机>:9008/api/v1/videos \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/veo-3.1-lite","prompt":"a teapot, steam rising","aspect_ratio":"16:9"}')
ID=$(echo "$JOB" | jq -r .id)

# 2) 轮询，直到 status=completed
curl -sS -H "Authorization: Bearer $TOKEN" http://<主机>:9008/api/v1/videos/$ID
# → {"status":"completed","unsigned_urls":[".../content?index=0"],"usage":{"credits":10}}

# 3) 下载
curl -sS -H "Authorization: Bearer $TOKEN" \
  "http://<主机>:9008/api/v1/videos/$ID/content?index=0" -o video.mp4
```

`duration` 仅 `google/omni-1.2-flash` 支持 3–15s；Veo 用 Flow 默认 8s，其它值 400。
`resolution` 只能 `720p`。`generate_audio:false` 会返回 warning。`usage.credits` 是生成前后余额差。

### MCP

```bash
curl -sS -X POST http://<主机>:9008/mcp \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"credits_get","arguments":{}}}'
```

工具：`models_list`、`credits_get`、`image_generate`（直接返回图像内容）、`image_layers`、
`svg_layers`、`video_generate`（返回 task_id）、`task_get`、`image_show`。
MCP 端无状态（json_response），不需要 initialize / session id。

### 图片编辑（multipart）

`POST /api/v1/images/edits`（`/v1/images/edits` 同）：

- 普通模型：转发到 `gflow image i2i --ref <上传图>`，多文件按顺序作为多个 `--ref`；
- 图层分解模型：转发到 `gflow image layers`（只用第一张图）。

```bash
# 普通 i2i
curl -X POST http://<主机>:9008/api/v1/images/edits \
  -H "Authorization: Bearer $TOKEN" \
  -F model=google/gemini-nano-banana-2.1 \
  -F 'prompt=make the teapot bright red' \
  -F image=@/path/to/teapot.png

# 图层分解
curl -X POST http://<主机>:9008/api/v1/images/edits \
  -H "Authorization: Bearer $TOKEN" \
  -F model=google/nano-banana-3-layer-decomposition \
  -F 'prompt=split background and crane' \
  -F image=@/path/to/crane.png
```

字段：`prompt`（必填）、`model`、`n`（1-4）、`size`；`image` 可重复，单张 ≤20MB。
返回与 generations 一致（图层模型额外带 `layer` / `role` / `layer_count`）。

## 模型命名

REST 接受 OpenRouter 风格 slug 和内部别名：

| slug | 内部名 | 说明 |
|---|---|---|
| `google/gemini-nano-banana-2.1` | `nano2` | 图片 |
| `google/gemini-nano-banana-3` | `nano3` | 图片 |
| `google/gemini-3.1-flash-lite-image` | `nano2-lite` | 图片 |
| `google/nano-banana-3-layer-decomposition` | 图层分解 | **需输入图**，0 credit |
| `google/veo-3.1-lite` | `veo-lite` | 视频，约 8s |
| `google/omni-1.2-flash` | `omni-1.2-flash` | 视频，3–15s |

账号级不可用的模型用 `GFLOW_MODELS_UNAVAILABLE` 配置（例如 `nano-pro,image4,veo-lite-lp`），
`/api/v1/models` 会给出 `available:false` 和原因。

## 注意

- **视频真实扣费**，按生成前后余额差回报 `usage.credits`。
- 视频偶发"已生成但下载失败"，封装会自动按 media id 补下载；若提交响应丢失会报 failed，
  **请先到 Flow 项目确认再重试，重试会重复扣费**。
- i2v 需要账号持有者先确认一次上传条款：`./scripts/accept-upload-terms.sh`。
- 单容器同时只跑一个生成任务；要并行请用不同 Google 账号跑多个容器。
- 不要把 6080 暴露到公网；token、登录态、产物都不要提交进 git。

详细英文文档见 `README.md`；许可证 MIT，上游与免责声明见 `NOTICE`。
