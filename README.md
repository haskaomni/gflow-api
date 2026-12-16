# gflow-api

One Docker container that turns [gflow-cli](https://github.com/ffroliva/gflow-cli) into a
usable, well-shaped API for **Google Flow** (Nano Banana images, Veo / Omni videos,
layer decomposition), with a browser and a noVNC desktop included.

- **MCP** (streamable HTTP, stateless JSON) for agents
- **OpenRouter-style REST** for anything else: `POST /api/v1/images/generations`,
  `POST /api/v1/videos`, `GET /api/v1/videos/{id}`, `GET /api/v1/videos/{id}/content`
- **noVNC desktop** on port 6080 for the one-time Google sign-in and for debugging
- Serial generation queue (one browser, one profile), async video jobs, unified error
  envelopes, model availability list

> Unofficial. Not affiliated with Google or with gflow-cli's author. See `NOTICE`.

## Quickstart (amd64)

### Option 1: One-liner (`docker run`)

```bash
docker run -d --name gflow-api --restart unless-stopped \
  -p 9008:9008 -p 127.0.0.1:6080:6080 \
  --security-opt seccomp=unconfined \
  -v gflow-data:/data \
  -v gflow-auth:/home/flow/.local/share/gflow-cli \
  ghcr.io/haskaomni/gflow-api:latest
```

`--security-opt seccomp=unconfined` is required for Chrome's sandbox inside Docker, and the two `-v` volumes persist the API token/outputs and Google login across restarts.

### Option 2: Docker Compose

```bash
docker compose up -d
```

`docker-compose.yml` pulls `ghcr.io/haskaomni/gflow-api:latest` directly (`docker compose pull && docker compose up -d` to upgrade, or uncomment `build: .` to build from source).

### First login & smoke test

```bash
# 1) On first start with no saved session, Chrome opens automatically inside noVNC.
#    Open http://127.0.0.1:6080 in your browser (or via SSH tunnel), sign in to Google,
#    and keep going until the Flow editor itself loads.
#    (To re-login or switch accounts later: ./scripts/login.sh)

# 2) Smoke test (no credits spent)
./scripts/smoke.sh
```

If you don't set `GFLOW_MCP_TOKEN`, a token is generated on first start, printed to the
container log, and stored in `/data/daemon.token`.

## API

All endpoints require `Authorization: Bearer <token>`. Routes exist under both `/api/v1/...`
(OpenRouter style) and `/v1/...` (OpenAI SDK `base_url = http://host:9008/v1`).

### REST

| Endpoint | Description |
|---|---|
| `GET /api/v1/models` | Models with `available` / `unavailable_reason` and aliases |
| `POST /api/v1/images/generations` (alias `POST /api/v1/images`) | OpenAI Images shape, sync `b64_json` |
| `POST /api/v1/images/edits` | multipart edits：普通模型走 i2i `--ref`，图层模型走 `image layers` |
| `GET /api/v1/videos/models` | Video models and supported parameters |
| `POST /api/v1/videos` | Submit video job → `202 {id,status:"pending",polling_url}` |
| `GET /api/v1/videos/{id}` | Poll: `pending / in_progress / completed / failed` |
| `GET /api/v1/videos/{id}/content?index=0` | Download the mp4 (404 until completed) |

`callback_url` is supported for a terminal-state webhook.

```bash
curl -X POST http://<host>:9008/api/v1/videos \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/veo-3.1-lite","prompt":"A teapot, steam rising","aspect_ratio":"16:9"}'
# poll polling_url until completed, then download unsigned_urls[0]
```

### MCP tools

`models_list`, `credits_get`, `image_generate`, `image_layers`, `svg_layers`,
`video_generate`, `task_get`, `image_show`.

```json
{"mcpServers": {"gflow": {
  "type": "http", "url": "http://<host>:9008/mcp",
  "headers": {"Authorization": "Bearer <token>"}
}}}
```

## Usage

### Images

OpenAI SDK works as-is (`base_url` + bearer token):

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:9008/v1", api_key=TOKEN)
r = client.images.generate(model="google/gemini-nano-banana-2.1",
                           prompt="a red origami crane, studio light",
                           size="1:1", response_format="b64_json")
open("crane.png", "wb").write(__import__("base64").b64decode(r.data[0].b64_json))
```

```bash
curl -X POST http://localhost:9008/api/v1/images/generations \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/gemini-nano-banana-3","prompt":"a teapot on a wooden table","size":"16:9"}'
# → {"created":..., "data":[{"b64_json":"..."}], "files":["/data/output/..."], "aspect":"16:9"}
```

`size` accepts `"WxH"` (mapped to the nearest Flow aspect) or a Flow aspect directly
(`1:1`, `16:9`, `9:16`, `4:3`, `3:4`). `quality` / `style` / `user` are ignored;
`response_format` only supports `b64_json`.

### Layer decomposition

```bash
# input from a server-side path (or a Flow media UUID)
curl -X POST http://localhost:9008/api/v1/images/generations \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/nano-banana-3-layer-decomposition","source":"/data/output/api/.../image.png"}'

# input as base64 data URL or HTTP(S) URL (remote clients)
curl -X POST http://localhost:9008/api/v1/images/generations \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/nano-banana-3-layer-decomposition",
       "input_references":[{"type":"image_url","image_url":{"url":"data:image/png;base64,...."}}]}'
# → data[] with {b64_json, layer, role: background|foreground}, plus files / layer_count
```

### Video (async)

```bash
# 1) submit
JOB=$(curl -sS -X POST http://localhost:9008/api/v1/videos \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"model":"google/veo-3.1-lite","prompt":"a teapot, steam rising","aspect_ratio":"16:9"}')
ID=$(echo "$JOB" | jq -r .id)

# 2) poll until status is completed
curl -sS -H "Authorization: Bearer $TOKEN" http://localhost:9008/api/v1/videos/$ID
# → {"id":"...","status":"completed","unsigned_urls":[".../content?index=0"],
#    "files":["/data/output/...mp4"],"usage":{"credits":10}}

# 3) download
curl -sS -H "Authorization: Bearer $TOKEN" \
  "http://localhost:9008/api/v1/videos/$ID/content?index=0" -o video.mp4
```

`duration` is only honoured on `google/omni-1.2-flash` (3–15s); Veo models use Flow's default
(8s) and reject other values with 400. `resolution` must be `720p`. `generate_audio:false`
returns a warning (audio is controlled by Flow). `usage.credits` is measured from the account
balance before/after the job.

### MCP

```bash
curl -sS -X POST http://localhost:9008/mcp \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"credits_get","arguments":{}}}'
```

Tools: `models_list`, `credits_get`, `image_generate` (returns inline image content),
`image_layers`, `svg_layers`, `video_generate` (returns `task_id`), `task_get`, `image_show`.
The endpoint is stateless (`json_response`), so no `initialize` handshake / session id is needed.

### Image edits (multipart)

`POST /api/v1/images/edits`（`/v1/images/edits` 同）：

- 普通模型：`gflow image i2i <prompt> --ref <上传图>`，多文件按顺序作为多个 `--ref`；
- `google/nano-banana-3-layer-decomposition`：转发到 `gflow image layers`（只用第一张图）。

```bash
curl -X POST http://localhost:9008/api/v1/images/edits \
  -H "Authorization: Bearer $TOKEN" \
  -F model=google/gemini-nano-banana-2.1 \
  -F 'prompt=make the teapot bright red' \
  -F image=@/path/to/teapot.png
# → {"created":...,"data":[{"b64_json":"..."}],"files":[...]}

# 图层分解
curl -X POST http://localhost:9008/api/v1/images/edits \
  -H "Authorization: Bearer $TOKEN" \
  -F model=google/nano-banana-3-layer-decomposition \
  -F 'prompt=split background and crane' \
  -F image=@/path/to/crane.png
# → data[] 每项 {b64_json, layer, role: background|foreground}
```

字段：`prompt`（必填）、`model`、`n`（1-4）、`size`（同 generations）；`image` 可重复，单张 ≤20MB。

## Model names

OpenRouter-style slugs are accepted everywhere in the REST layer; internal aliases work too.

| Slug | Internal | Notes |
|---|---|---|
| `google/gemini-nano-banana-2.1` | `nano2` | image |
| `google/gemini-nano-banana-3` | `nano3` | image |
| `google/gemini-3.1-flash-lite-image` | `nano2-lite` | image |
| `google/gemini-3-pro-image` | `nano-pro` | availability depends on the account |
| `google/imagen-4` | `image4` | not ported on flow.google.com (upstream #639) |
| `google/nano-banana-3-layer-decomposition` | layer split | needs an input image, 0 credits |
| `google/veo-3.1-lite` | `veo-lite` | video, ~8s |
| `google/omni-1.2-flash` | `omni-1.2-flash` | video, 3–15s |

## Configuration

| Env | Default | Meaning |
|---|---|---|
| `GFLOW_MCP_TOKEN` | generated | API bearer token |
| `GFLOW_MCP_PORT` / `GFLOW_MCP_HOST` | `9008` / `0.0.0.0` | API bind |
| `GFLOW_API_BIND` / `GFLOW_NOVNC_BIND` | `9008` / `127.0.0.1:6080` | Compose host port bindings |
| `GFLOW_AUTO_LOGIN` | `1` | Auto-open login browser on first start when signed out (`0` to disable) |
| `GFLOW_PROJECT` | empty | Optional; leave empty to auto-create and reuse a Flow project |
| `GFLOW_REST_QUEUE_WAIT` | `0` | Seconds to wait when busy on REST image endpoints before returning `429` |
| `VNC_PASSWORD` | empty | noVNC password; **set it if exposing 6080 beyond localhost** |
| `GFLOW_MODELS_UNAVAILABLE` | empty | e.g. `nano-pro,image4,veo-lite-lp` |
| `GFLOW_CLI_BROWSER_VISIBILITY` | `headed` | Some accounts are rejected when headless |
| `GFLOW_VERSION` (build ARG) | `0.119.0` | gflow-cli version |

Volumes: `/data` (outputs, tasks, token) and `/home/flow/.local/share/gflow-cli` (Google session).

## Costs and limitations

- Images are treated as free by upstream; layer decomposition and layered SVG are 0 credits.
- **Videos spend real credits** on your Google account. `usage.credits` in the job response is
  measured from the balance before/after, not an estimate.
- Video jobs occasionally finish on Flow but fail to download; the wrapper auto-fetches by media
  id when it has one. If the submit reply was lost, the job fails with a hint: **check the Flow
  project before retrying, a retry bills again.**
- i2v uploads the initial frame and needs a one-time upload-terms confirmation by the account
  owner: `./scripts/accept-upload-terms.sh`. Without it you get `UploadConsentRequiredError`.
- One generation at a time per container. For parallelism, run more containers with different
  Google accounts/profiles.

## Development / CI

`.github/workflows/docker.yml` builds `linux/amd64`, pushes to GHCR on `main` and on `v*` tags,
and runs a smoke test that needs no Google account.

## License

MIT (see `LICENSE`). Upstream and bundled-component notices in `NOTICE`.
