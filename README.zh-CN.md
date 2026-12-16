# gflow-api（中文说明）

把 [gflow-cli](https://github.com/ffroliva/gflow-cli) 打包成**一个 Docker 容器**，
对外提供 Google Flow 的 API（Nano Banana 图片、Veo/Omni 视频、图层分解），
内置浏览器和 noVNC 远程桌面。

- **MCP**：`http://<主机>:9008/mcp`（streamable-http，无状态 JSON）
- **REST（OpenRouter 风格）**：`/api/v1/images/generations`、`/api/v1/videos`
- **noVNC**：`http://<主机>:6080`，用于登录 Google、处理上传条款、排障

## 快速开始（amd64）

```bash
docker compose up -d --build
./scripts/login.sh      # 然后打开 http://<主机>:6080，登录 Google 直到 Flow 编辑器出现
./scripts/smoke.sh      # 自检：模型列表 + 余额，不扣费
```

- API 一律 `Authorization: Bearer <token>`；不设 `GFLOW_MCP_TOKEN` 时首启自动生成，
  打印在容器日志并写入 `/data/daemon.token`。
- 两个卷：`/data`（产物/任务/token）、`/home/flow/.local/share/gflow-cli`（Google 登录态）。
- 建议设置 `GFLOW_PROJECT=<已存在的 Flow 项目 id>` 和 `VNC_PASSWORD`。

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
