"""gflow-mcp — 一个更规范、更好用的 Google Flow MCP 服务。

定位：ffroliva/gflow-cli 的薄封装。本服务直接调用本机 gflow CLI（browser 用户、
headed Chrome on Xvfb :99），不依赖 gflow serve，因此 9003 可以完全关掉。

- 统一的工具命名 / JSON Schema / 错误信封，不泄漏内部堆栈和 token
- 图片生成直接返回 MCP ImageContent（客户端可直接看图），而不是服务器路径
- 长任务（视频）本地任务表 + task_get 轮询，客户端不用同步死等
- 全局并发=1 队列：多个客户端同时调用会排队，而不是抢同一个 Chrome / profile 锁
- 只暴露当前账号真实可用的模型，提前挡掉必失败的调用

运行：streamable-http（无状态 + JSON 响应），Bearer token 鉴权；也支持 stdio。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import uvicorn
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ImageContent, TextContent
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse

# ---------------------------------------------------------------- 配置

GFLOW_BIN = os.environ.get("GFLOW_BIN", "gflow")
GFLOW_PROJECT = os.environ.get("GFLOW_PROJECT", "")  # 可选：固定 Flow 项目 id；留空则自动选取/创建并持久化复用
PROJECT_FILE = Path(os.environ.get("GFLOW_PROJECT_FILE", "/data/default.project"))
REST_QUEUE_WAIT = float(os.environ.get("GFLOW_REST_QUEUE_WAIT", "0"))
REST_IMAGE_TIMEOUT = int(os.environ.get("GFLOW_REST_IMAGE_TIMEOUT", "115"))
MAX_RESOLUTION = os.environ.get("GFLOW_MAX_RESOLUTION", "1K").strip().upper() or "1K"
TOKEN_FILE = os.environ.get("GFLOW_MCP_TOKEN_FILE", "/data/daemon.token")
OUTPUT_DIR = Path(os.environ.get("GFLOW_OUTPUT_DIR", "/data/output"))
TASKS_DIR = Path(os.environ.get("GFLOW_TASKS_DIR", "/data/tasks"))
HOST = os.environ.get("GFLOW_MCP_HOST", "0.0.0.0")
PORT = int(os.environ.get("GFLOW_MCP_PORT", "9008"))
DISPLAY = os.environ.get("DISPLAY", ":99")
HOME_DIR = os.environ.get("HOME", "/home/flow")
BROWSER_VISIBILITY = os.environ.get("GFLOW_CLI_BROWSER_VISIBILITY", "headed")


def _load_token() -> str:
    if os.environ.get("GFLOW_MCP_TOKEN"):
        return os.environ["GFLOW_MCP_TOKEN"].strip()
    p = Path(TOKEN_FILE)
    if p.exists() and p.read_text().strip():
        return p.read_text().strip()
    import secrets
    tok = secrets.token_hex(24)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(tok)
    print(f"[gflow-api] generated API token (also saved to {TOKEN_FILE}): {tok}", flush=True)
    return tok


API_TOKEN = _load_token()

CLI_ENV = {
    "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
    "HOME": HOME_DIR,
    "DISPLAY": DISPLAY,
    "GFLOW_CLI_BROWSER_VISIBILITY": BROWSER_VISIBILITY,
    "GFLOW_CLI_OUTPUT_DIR": str(OUTPUT_DIR),
    "GFLOW_CLI_UPDATE_CHECK": os.environ.get("GFLOW_CLI_UPDATE_CHECK", "0"),
}
if GFLOW_PROJECT:
    CLI_ENV["GFLOW_CLI_PROJECT"] = GFLOW_PROJECT
for _k, _v in os.environ.items():
    if (_k.startswith("GFLOW_CLI_") or _k == "PLAYWRIGHT_BROWSERS_PATH") and _k not in CLI_ENV:
        CLI_ENV[_k] = _v

# 全量模型目录（可用性由 UNAVAILABLE 决定，账号差异不写死）
IMAGE_MODELS = {
    "nano2": "Nano Banana 2.1",
    "nano3": "Nano Banana 3",
    "nano2-lite": "Nano Banana 2 Lite",
    "nano-pro": "Nano Banana Pro",
    "image4": "Imagen 4",
}
VIDEO_MODELS = {
    "veo-lite": "Veo 3.1 Lite",
    "veo-lite-lp": "Veo 3.1 Lite lower priority",
    "omni-1.2-flash": "Omni 1.2 Flash（3-15s）",
    "veo-fast": "Veo 3.1 Fast",
    "veo-quality": "Veo 3.1 Quality",
    "omni-flash": "Omni Flash",
}
#: 全局退役（Flow 官方日期）；账号级不可用用 GFLOW_MODELS_UNAVAILABLE 配置
UNAVAILABLE = {
    "veo-fast": "retired by Flow on 2026-12-07",
    "veo-quality": "retired by Flow on 2026-12-07",
    "omni-flash": "retired by Flow on 2026-12-07",
}
ASPECTS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "4:5", "5:4", "21:9", "4:1", "1:4", "8:1", "1:8"]
_ASPECT_RATIOS = [
    ("1:1", 1.0),
    ("16:9", 16 / 9),
    ("9:16", 9 / 16),
    ("4:3", 4 / 3),
    ("3:4", 3 / 4),
    ("3:2", 3 / 2),
    ("2:3", 2 / 3),
    ("4:5", 4 / 5),
    ("5:4", 5 / 4),
    ("21:9", 21 / 9),
    ("4:1", 4.0),
    ("1:4", 0.25),
    ("8:1", 8.0),
    ("1:8", 0.125),
]


def _parse_aspect(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ASPECTS:
        return s
    m = re.fullmatch(r"(\d+)\s*[xX×]\s*(\d+)", s)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if w > 0 and h > 0:
            target = w / h
            return min(_ASPECT_RATIOS, key=lambda kv: abs(kv[1] - target))[0]
    return "1:1"


def _parse_resolution(raw_res: Any, raw_size: Any = None) -> str:
    for val in (raw_res, raw_size):
        cleaned = str(val or "").strip()
        if not cleaned:
            continue
        upper = cleaned.upper()
        if upper in ("1K", "2K", "4K", "8K"):
            return upper
        m = re.fullmatch(r"(\d+)\s*[xX×]\s*(\d+)", cleaned)
        if m:
            longest = max(int(m.group(1)), int(m.group(2)))
            if longest >= 7000:
                return "8K"
            if longest >= 3500:
                return "4K"
            if longest >= 1800:
                return "2K"
            return "1K"
    return "1K"


def _unsupported_feature_response(message: str, code: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": "invalid_request_error", "code": code}},
        status_code=404,
    )

INSTRUCTIONS = """Google Flow image/video generation via gflow-cli. Rules:
1) Generation calls are serialized server-side (one browser, one profile). Clients need no rate limiting, but parallelism will not speed anything up.
2) Images take ~30s. Videos take minutes and spend real account credits. Videos are async: take task_id, poll task_get.
3) Call models_list for the live availability of this deployment. Do not call models listed in `unavailable`.
4) image_generate returns inline image content. image_layers splits an image into layers; svg_layers makes layered SVG (0 credit).
5) i2v uploads the initial frame to Flow and needs a one-time upload-terms confirmation by the account owner, otherwise UploadConsentRequiredError.
6) On error, read error.hint; retryable=false errors will fail again if retried.
"""

server = MCPServer(
    name="gflow-mcp",
    title="Google Flow (gflow-mcp)",
    version="1.1.0",
    instructions=INSTRUCTIONS,
    website_url="https://github.com/ffroliva/gflow-cli",
)

# ---------------------------------------------------------------- 工具函数


def ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"status": "ok", **data}


def err(message: str, *, hint: str = "", retryable: bool = False, code: str = "upstream_error") -> dict[str, Any]:
    return {"status": "error", "error": {"code": code, "message": message, "retryable": retryable, "hint": hint}}


def slug(text: str, n: int = 24) -> str:
    s = re.sub(r"[^a-z0-9一-鿿]+", "-", text.lower()).strip("-")
    return s[:n] or "image"


def new_dir(prefix: str) -> Path:
    d = OUTPUT_DIR / "api" / time.strftime("%Y%m%d") / f"{prefix}-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def check_model(model: str, kind: str) -> dict[str, Any] | None:
    if model in UNAVAILABLE:
        return err(f"模型 {model} 在当前账号不可用", hint=UNAVAILABLE[model], code="model_unavailable")
    table = IMAGE_MODELS if kind == "image" else VIDEO_MODELS
    if model not in table:
        return err(f"未知模型 {model}", hint=f"可用：{', '.join(table)}", code="unknown_model")
    return None


def parse_json_loose(text: str) -> Any:
    """gflow 的 stdout 里可能混有 structlog 行，取最后一个完整 JSON 文档。"""
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].lstrip().startswith("{"):
            try:
                return json.loads("\n".join(lines[i:]))
            except Exception:
                continue
    raise ValueError(f"无法解析 gflow 输出：{text[-400:]}")


async def gflow(args: list[str], *, timeout: int = 1800, extra_env: dict[str, str] | None = None) -> Any:
    """以 browser 用户直接跑 gflow CLI，返回解析后的 JSON（或原文）。"""
    proc = await asyncio.create_subprocess_exec(
        GFLOW_BIN, *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**CLI_ENV, **(extra_env or {})},
        cwd=os.environ.get("GFLOW_CWD") or str(Path(__file__).resolve().parent),
    )
    try:
        out, err_s = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise RuntimeError(f"gflow {' '.join(args[:2])} 超过 {timeout}s 未完成") from None
    text = out.decode(errors="replace")
    if proc.returncode != 0:
        detail = (err_s.decode(errors="replace") + "\n" + text).strip()
        raise RuntimeError(f"gflow 退出码 {proc.returncode}: {detail[-700:]}")
    try:
        return parse_json_loose(text)
    except ValueError:
        return {"text": text.strip()}


def files_in(d: Path, suffixes: tuple[str, ...]) -> list[str]:
    return sorted(str(p) for p in d.rglob("*") if p.is_file() and p.suffix.lower() in suffixes)


async def read_credits() -> int | None:
    """直读 Flow 余额，用于计算单次生成的真实消耗；失败返回 None。"""
    try:
        data = await gflow(["credits", "user", "-o", "json"], timeout=150)
        if isinstance(data, dict) and isinstance(data.get("credits"), int):
            return data["credits"]
        m = re.search(r'"credits"\s*:\s*(\d+)', json.dumps(data))
        return int(m.group(1)) if m else None
    except Exception:
        return None


#: 所有生成类调用的全局互斥锁：单 profile + 单 Chrome，必须串行。
GEN_LOCK = asyncio.Lock()


async def _ensure_default_project() -> None:
    """未显式指定 GFLOW_PROJECT 时，自动复用或创建一个 Flow 项目并持久化，避免每次新建浪费 ~20s。"""
    if GFLOW_PROJECT or CLI_ENV.get("GFLOW_CLI_PROJECT"):
        return
    if PROJECT_FILE.exists():
        saved = PROJECT_FILE.read_text().strip()
        if saved:
            CLI_ENV["GFLOW_CLI_PROJECT"] = saved
            return
    try:
        data = await gflow(["project", "list", "-o", "json"], timeout=30)
        projects = data.get("projects") if isinstance(data, dict) else []
        if isinstance(projects, list):
            for proj in projects:
                pid = (proj or {}).get("project_id") if isinstance(proj, dict) else None
                if isinstance(pid, str) and pid.strip():
                    pid = pid.strip()
                    PROJECT_FILE.parent.mkdir(parents=True, exist_ok=True)
                    PROJECT_FILE.write_text(pid)
                    CLI_ENV["GFLOW_CLI_PROJECT"] = pid
                    print(f"[gflow-api] auto-selected Flow project: {pid} (saved to {PROJECT_FILE})", flush=True)
                    return
    except Exception as exc:
        print(f"[gflow-api] warning: failed to list Flow projects: {exc}", flush=True)

    try:
        created = await gflow(["project", "create", "--name", "gflow-api", "-o", "json"], timeout=150)
        pid = None
        if isinstance(created, dict):
            pid = created.get("project_id") or created.get("id")
        if not pid:
            m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", json.dumps(created))
            pid = m.group(0) if m else None
        if isinstance(pid, str) and pid.strip():
            pid = pid.strip()
            PROJECT_FILE.parent.mkdir(parents=True, exist_ok=True)
            PROJECT_FILE.write_text(pid)
            CLI_ENV["GFLOW_CLI_PROJECT"] = pid
            print(f"[gflow-api] auto-created default Flow project: {pid} (saved to {PROJECT_FILE})", flush=True)
    except Exception as exc:
        print(f"[gflow-api] warning: failed to auto-create Flow project: {exc}", flush=True)


def _maybe_reset_default_project(err_msg: str) -> None:
    """若自动复用的项目已失效/被删除，清理缓存以便下次请求重新选择或创建。"""
    if GFLOW_PROJECT or not CLI_ENV.get("GFLOW_CLI_PROJECT"):
        return
    low = (err_msg or "").lower()
    if "project" in low and any(tok in low for tok in ("not found", "404", "deleted", "forbidden", "does not exist")):
        CLI_ENV.pop("GFLOW_CLI_PROJECT", None)
        try:
            PROJECT_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        print("[gflow-api] cleared stale default Flow project cache", flush=True)


async def _acquire_rest_slot() -> bool:
    if REST_QUEUE_WAIT <= 0:
        if GEN_LOCK.locked():
            return False
        await GEN_LOCK.acquire()
        return True
    try:
        await asyncio.wait_for(GEN_LOCK.acquire(), timeout=REST_QUEUE_WAIT)
        return True
    except TimeoutError:
        return False


def _busy_response() -> JSONResponse:
    return JSONResponse(
        {"error": {
            "message": "gflow-api is busy running another generation task; retry shortly or failover",
            "type": "rate_limit_error",
            "code": "server_busy",
        }},
        status_code=429,
        headers={"Retry-After": "15"},
    )

# ---------------------------------------------------------------- 任务表（视频等长任务）


def _task_path(task_id: str) -> Path:
    return TASKS_DIR / f"{task_id}.json"


def task_write(task_id: str, data: dict[str, Any]) -> None:
    TASKS_DIR.mkdir(parents=True, exist_ok=True)
    _task_path(task_id).write_text(json.dumps(data, ensure_ascii=False, indent=1))


def task_read(task_id: str) -> dict[str, Any] | None:
    p = _task_path(task_id)
    return json.loads(p.read_text()) if p.exists() else None


def spawn_task(kind: str, params: dict[str, Any], job) -> dict[str, Any]:
    task_id = uuid.uuid4().hex[:12]
    task_write(task_id, {"task_id": task_id, "kind": kind, "status": "queued",
                         "created_at": time.time(), "params": params})

    async def runner() -> None:
        task_write(task_id, {**task_read(task_id), "status": "running", "started_at": time.time()})
        try:
            result = await job()
            task_write(task_id, {**task_read(task_id), "status": "completed",
                                 "finished_at": time.time(), "result": result})
            await maybe_callback(task_id)
        except Exception as exc:  # 统一落盘，不让客户端看到裸堆栈
            msg = str(exc)
            hint = "看日志：journalctl -u gflow-mcp -n 50"
            if "submit reply body was lost" in msg:
                hint = ("gflow 丢了提交响应、认不出 clip，但 Flow 很可能已生成并扣费。"
                        "不要直接重试（会重复扣费）：先到 Flow 项目里确认（GFLOW_PROJECT 指定的项目），"
                        "拿到 media id 后用 gflow download <id> 取回。")
            elif "UploadConsentRequired" in msg:
                hint = ("i2v 需要先把首帧图上传到 Flow，而 Flow 会弹一次性上传条款确认框；"
                        "gflow 检测到弹窗就会中止（不扣费）。当前未完成该确认：改用 t2v（纯文字）不受影响，"
                        "或在 Flow 页面手动上传时点一次 Agree 后重试。")
            task_write(task_id, {**task_read(task_id), "status": "failed",
                                 "finished_at": time.time(),
                                 "error": {"message": msg[:800], "retryable": False, "hint": hint}})
            await maybe_callback(task_id)

    asyncio.create_task(runner())
    return ok({"task_id": task_id, "status": "queued",
               "poll": f"task_get(task_id=\"{task_id}\")", "kind": kind})


async def maybe_callback(task_id: str) -> None:
    """OpenRouter 风格的 callback_url webhook：终态时把 job view POST 过去。"""
    task = task_read(task_id) or {}
    url = (task.get("params") or {}).get("callback_url")
    if not url:
        return
    payload = job_view(task, os.environ.get("GFLOW_PUBLIC_BASE", f"http://{HOST}:{PORT}"))
    for _ in range(3):
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.post(url, json=payload)
            if r.status_code < 500:
                return
        except Exception:
            return


# ---------------------------------------------------------------- 工具：元信息


@server.tool(name="models_list", title="列出可用模型", description="列出当前 Google 账号真实可用的图片/视频模型，以及已知不可用的模型和原因。零成本。")
async def models_list() -> dict[str, Any]:
    return ok({
        "image_models": IMAGE_MODELS,
        "video_models": VIDEO_MODELS,
        "unavailable": UNAVAILABLE,
        "aspects": ASPECTS,
        "notes": "图片 9:16 的 nano2/nano3 走直连最快；视频仅 16:9 与 9:16；图层工具 0 credit。",
    })


@server.tool(name="credits_get", title="查询 Flow 余额", description="读取当前账号的 Google Flow credit 余额。不消耗额度。")
async def credits_get() -> dict[str, Any]:
    try:
        data = await gflow(["credits", "user", "-o", "json"], timeout=180)
        if isinstance(data, dict) and "credits" in data:
            return ok(data)
        m = re.search(r"Credits:\s*(\d+)", json.dumps(data, ensure_ascii=False))
        return ok({"credits": int(m.group(1)) if m else None, "raw": data})
    except Exception as exc:
        return err(str(exc)[:400], hint="检查登录态是否失效：gflow auth status")


# ---------------------------------------------------------------- 工具：图片


@server.tool(
    name="image_generate", title="生成图片",
    description="用 Nano Banana 生成图片，直接返回图片内容（客户端可看图）和保存路径。约 30s。model 默认 nano2，aspect 默认 1:1。",
)
async def image_generate(
    prompt: str,
    model: str = "nano2",
    aspect: Literal["1:1", "16:9", "9:16", "4:3", "3:4"] = "1:1",
    count: int = 1,
) -> list[Any]:
    model = IMAGE_SLUGS.get(model, model)
    if (bad := check_model(model, "image")):
        return [TextContent(type="text", text=json.dumps(bad, ensure_ascii=False))]
    count = max(1, min(4, count))
    target = new_dir("img")
    try:
        async with GEN_LOCK:
            await _ensure_default_project()
            await gflow(["image", "t2i", prompt, "--model", model, "--aspect", aspect,
                         "-n", str(count), "--out", str(target), "-o", "json"], timeout=600)
    except Exception as exc:
        _maybe_reset_default_project(str(exc))
        return [TextContent(type="text", text=json.dumps(err(str(exc)[:600]), ensure_ascii=False))]
    files = files_in(target, (".png", ".jpg", ".jpeg", ".webp"))
    if not files:
        return [TextContent(type="text", text=json.dumps(err("gflow 未产出图片文件", hint="看 gflow-mcp 日志"), ensure_ascii=False))]
    blocks: list[Any] = []
    for f in files[:4]:
        raw = Path(f).read_bytes()
        mime = "image/png" if f.lower().endswith(".png") else "image/jpeg"
        blocks.append(ImageContent(type="image", data=base64.b64encode(raw).decode(), mimeType=mime))
    blocks.append(TextContent(type="text", text=json.dumps(ok({
        "model": model, "aspect": aspect, "count": len(files), "files": files,
    }), ensure_ascii=False)))
    return blocks


@server.tool(
    name="image_layers", title="图片拆图层",
    description="把一张图片拆成背景 + 多个透明前景图层（Nano Banana 3 Image Extract，0 credit）。source 为服务器上的图片路径或 Flow media UUID。",
)
async def image_layers(source: str, prompt: str | None = None) -> dict[str, Any]:
    target = new_dir("layers")
    args = ["image", "layers", source, "--out-dir", str(target), "--json"]
    if prompt:
        args += ["--prompt", prompt]
    try:
        async with GEN_LOCK:
            await _ensure_default_project()
            data = await gflow(args, timeout=600)
        layers = files_in(target, (".png", ".jpg", ".jpeg"))
        return ok({"layers": layers, "count": len(layers), "out_dir": str(target), "raw": data})
    except Exception as exc:
        _maybe_reset_default_project(str(exc))
        return err(str(exc)[:500], hint="确认 source 路径存在且在服务端可读")


@server.tool(
    name="svg_layers", title="生成分层 SVG",
    description="从提示词生成分层 SVG（语义分组、可编辑文字、对齐的 RGBA 图层，0 credit）。",
)
async def svg_layers(prompt: str, aspect: str | None = None, image: str | None = None) -> dict[str, Any]:
    target = new_dir("svg")
    args = ["image", "svg", prompt, "--out-dir", str(target), "--json"]
    if aspect:
        args += ["--aspect", aspect]
    if image:
        args += ["--image", image]
    try:
        async with GEN_LOCK:
            await _ensure_default_project()
            data = await gflow(args, timeout=600)
        return ok({"files": files_in(target, (".svg", ".png", ".jpg", ".jpeg")),
                   "out_dir": str(target), "raw": data})
    except Exception as exc:
        _maybe_reset_default_project(str(exc))
        return err(str(exc)[:500])


# ---------------------------------------------------------------- 视频任务（MCP 与 REST 共用）

VIDEO_SLUGS = {
    # OpenRouter 风格 slug → 内部模型名
    "google/veo-3.1-lite": "veo-lite",
    "google/veo-3.1-lite-low-priority": "veo-lite-lp",
    "google/omni-1.2-flash": "omni-1.2-flash",
    "veo-lite": "veo-lite",
    "veo-lite-lp": "veo-lite-lp",
    "omni-1.2-flash": "omni-1.2-flash",
    "omni-1.2": "omni-1.2-flash",
}


def make_video_job(prompt: str, model: str, aspect: str, duration: int | None,
                   mode: str, initial_frame: str | None, max_credits: int):
    target = new_dir("video")
    out = target / "video.mp4"

    async def job() -> dict[str, Any]:
        before = await read_credits()
        sub = "t2v" if mode == "t2v" else "i2v"
        args = ["video", sub, prompt, "--model", model, "--aspect", aspect,
                "--out-file", str(out),
                "--max-credits", str(max_credits), "-o", "json"]
        if duration:  # 该账号的 Veo 没有时长控件，传了会被拒（exit 11），缺省用 Flow 默认
            args += ["--duration", str(duration)]
        if mode == "i2v":
            args += ["--initial-frame", initial_frame]
        async with GEN_LOCK:
            await _ensure_default_project()
            try:
                # 视频强制 UI 传输：直连时丢过提交响应、认不出 clip；UI 能拿到 media id，便于补下载
                data = await gflow(args, timeout=2400, extra_env={"GFLOW_CLI_TRANSPORT": "ui_automation"})
            except Exception as exc:
                _maybe_reset_default_project(str(exc))
                # 生成已扣费但下载失败（MediaDownloadError, exit 6）时，按 media id 补下载，
                # 不把一条已经生成的视频报错给用户
                ids = re.findall(r'"completed_media_ids":\s*\[\s*"([0-9a-f-]{36})"', str(exc))
                if not ids:
                    raise
                downloaded = []
                for mid in ids:
                    await gflow(["download", mid, "--out", str(target), "-o", "json"], timeout=900)
                    downloaded.append(mid)
                data = {"reconciled_media_ids": downloaded}
        files = files_in(target, (".mp4", ".mov", ".webm"))
        if not files:
            raise RuntimeError(f"视频未落盘，gflow 返回：{json.dumps(data, ensure_ascii=False)[-500:]}")
        after = await read_credits()
        usage = (before - after) if (before is not None and after is not None) else None
        return {"files": files, "file": files[0], "usage_credits": usage, "raw": data}

    return job


# ---------------------------------------------------------------- 工具：视频（异步）


@server.tool(
    name="video_generate", title="生成视频（异步）",
    description="提交一个 Veo 视频生成任务，立即返回 task_id，用 task_get 轮询结果。会真实消耗 credit（约 20/条），调用前请确认用户同意。duration 留空用 Flow 默认（本账号 Veo 必须留空）。",
)
async def video_generate(
    prompt: str,
    model: str = "veo-lite",
    aspect: Literal["16:9", "9:16"] = "16:9",
    duration: int | None = None,
    mode: Literal["t2v", "i2v"] = "t2v",
    initial_frame: str | None = None,
    max_credits: int = 40,
) -> dict[str, Any]:
    model = VIDEO_SLUGS.get(model, model)
    if (bad := check_model(model, "video")):
        return bad
    if mode == "i2v" and not initial_frame:
        return err("i2v 需要 initial_frame（服务端本地图片路径）", code="missing_parameter")
    job = make_video_job(prompt, model, aspect, duration, mode, initial_frame, max_credits)
    return spawn_task("video_generate", {"prompt": prompt, "model": model, "aspect": aspect,
                                         "duration": duration, "mode": mode}, job)


@server.tool(name="task_get", title="查询任务状态", description="查询 video_generate 等异步任务的状态与结果。")
async def task_get(task_id: str) -> dict[str, Any]:
    data = task_read(task_id)
    if not data:
        return err(f"任务不存在：{task_id}", code="task_not_found")
    data.pop("params", None)
    return ok(data)


# ---------------------------------------------------------------- 工具：读图


@server.tool(name="image_show", title="查看已生成的图片", description="按路径返回一张已生成的图片（限输出目录内），用于查看图层或历史产物。")
async def image_show(path: str) -> list[Any]:
    p = Path(path).resolve()
    if OUTPUT_DIR.resolve() not in p.parents or not p.is_file():
        return [TextContent(type="text", text=json.dumps(err("路径不在输出目录内或文件不存在", code="bad_path"), ensure_ascii=False))]
    raw = p.read_bytes()
    mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    return [
        ImageContent(type="image", data=base64.b64encode(raw).decode(), mimeType=mime),
        TextContent(type="text", text=json.dumps(ok({"path": str(p), "bytes": len(raw)}), ensure_ascii=False)),
    ]


# ---------------------------------------------------------------- OpenRouter 兼容 REST（视频）

STATUS_MAP = {"queued": "pending", "running": "in_progress", "completed": "completed", "failed": "failed"}


def job_view(task: dict[str, Any], base: str) -> dict[str, Any]:
    st = STATUS_MAP.get(task["status"], task["status"])
    view: dict[str, Any] = {
        "id": task["task_id"],
        "status": st,
        "polling_url": f"{base}/api/v1/videos/{task['task_id']}",
        "model": task.get("params", {}).get("model"),
    }
    if st == "pending":
        view["status_detail"] = "submitting"
    elif st == "in_progress":
        view["status_detail"] = "generating"
    elif st == "completed":
        files = task["result"].get("files", [])
        view["unsigned_urls"] = [f"{base}/api/v1/videos/{task['task_id']}/content?index={i}" for i in range(len(files))]
        view["files"] = files
        usage = task["result"].get("usage_credits")
        if usage is not None:
            view["usage"] = {"credits": usage, "note": "本次实测消耗的 Flow credit（非美元）"}
    elif st == "failed":
        e = task.get("error", {})
        view["error"] = e.get("message")
        view["error_hint"] = e.get("hint")
    return view


async def rest_video_models(request):
    data = []
    for slug, internal in (("google/veo-3.1-lite", "veo-lite"),
                           ("google/veo-3.1-lite-low-priority", "veo-lite-lp"),
                           ("google/omni-1.2-flash", "omni-1.2-flash"),
                           ("google/veo-3.1-fast", "veo-fast"),
                           ("google/veo-3.1-quality", "veo-quality"),
                           ("google/omni-flash", "omni-flash")):
        data.append({"id": slug, "object": "model", "owned_by": "google-flow",
                     "available": internal not in UNAVAILABLE,
                     "unavailable_reason": UNAVAILABLE.get(internal),
                     "supported_durations": [8] if internal.startswith("veo") else list(range(3, 16)),
                     "supported_resolutions": ["720p"],
                     "supported_aspect_ratios": ["16:9", "9:16"]})
    return JSONResponse({"data": data, "unavailable": UNAVAILABLE})


def _request_base(request) -> str:
    if os.environ.get("GFLOW_PUBLIC_BASE"):
        return os.environ["GFLOW_PUBLIC_BASE"].rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


async def rest_video_submit(request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"message": "request body must be JSON"}}, status_code=400)
    base = _request_base(request)

    def bad(msg: str, supported: Any = None) -> JSONResponse:
        payload = {"error": {"message": msg, "type": "invalid_request_error"}}
        if supported is not None:
            payload["error"]["supported"] = supported
        return JSONResponse(payload, status_code=400)

    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return bad("prompt is required")
    slug = body.get("model") or "google/veo-3.1-lite"
    if slug in UNAVAILABLE or (isinstance(slug, str) and slug.split("/")[-1] in UNAVAILABLE):
        return bad(f"model {slug} 在此账号不可用：{UNAVAILABLE.get(slug) or UNAVAILABLE[slug.split('/')[-1]]}",
                   sorted(VIDEO_SLUGS))
    model = VIDEO_SLUGS.get(slug)
    if not model:
        return bad(f"unknown model {slug}", sorted(VIDEO_SLUGS))
    if model in UNAVAILABLE:  # 映射后的内部名也要查，例如低优先级 Lite 在本账号未提供
        return bad(f"model {slug} 在此账号不可用：{UNAVAILABLE[model]}", sorted(VIDEO_SLUGS))
    aspect = body.get("aspect_ratio", "16:9")
    if aspect not in ("16:9", "9:16"):
        return bad("aspect_ratio must be 16:9 or 9:16", ["16:9", "9:16"])
    duration = body.get("duration")
    if duration is not None:
        if not isinstance(duration, int):
            return bad("duration must be an integer (seconds)")
        if model.startswith("veo") and duration != 8:
            return bad("本账号的 Veo 在 Flow 里没有时长控件，只能接受默认 8s；其它值无法兑现，故拒绝而不是静默忽略。",
                       [8])
        if model == "omni-1.2-flash" and not 3 <= duration <= 15:
            return bad("omni-1.2-flash duration must be 3-15", list(range(3, 16)))
        if model.startswith("veo"):
            duration = None  # 8s 就是 Flow 默认，传参反而被 exit 11 拒绝
    resolution = body.get("resolution", "720p")
    if resolution != "720p":
        return bad("本后端产出为 720p，其它分辨率不支持", ["720p"])

    mode = "i2v" if body.get("initial_frame") else "t2v"
    max_credits = int(body.get("max_credits", 40))
    job = make_video_job(prompt, model, aspect, duration, mode, body.get("initial_frame"), max_credits)
    created = spawn_task("video_generate", {
        "prompt": prompt, "model": slug, "aspect": aspect, "duration": duration,
        "mode": mode, "callback_url": body.get("callback_url"),
    }, job)
    task = task_read(created["task_id"])
    view = job_view(task, base)
    if body.get("generate_audio") is False:
        view["warnings"] = ["generate_audio 由 Flow 决定，本后端不支持关闭音轨"]
    return JSONResponse(view, status_code=202)


async def rest_video_status(request):
    task = task_read(request.path_params["job_id"])
    if not task:
        return JSONResponse({"error": {"message": "job not found"}}, status_code=404)
    base = _request_base(request)
    return JSONResponse(job_view(task, base))


async def rest_video_content(request):
    task = task_read(request.path_params["job_id"])
    if not task:
        return JSONResponse({"error": {"message": "job not found"}}, status_code=404)
    if task["status"] != "completed":
        st = STATUS_MAP.get(task["status"], task["status"])
        return JSONResponse({"error": {"message": f"Job {task['task_id']} is not completed (status: {st})"}},
                            status_code=404)
    files = task["result"].get("files", [])
    index = int(request.query_params.get("index", 0))
    if index >= len(files):
        return JSONResponse({"error": {"message": f"output index {index} out of range ({len(files)} outputs)"}},
                            status_code=404)
    path = files[index]
    return FileResponse(path, media_type="video/mp4", filename=Path(path).name)


# ---------------------------------------------------------------- OpenAI / OpenRouter 兼容 REST（通用）


#: OpenRouter slug → 内部模型名（官方 slug 带 gemini- 前缀，google/nano-banana-* 写法作为别名）
IMAGE_SLUGS = {
    # nano2 = Nano Banana 2.1
    "google/gemini-nano-banana-2.1": "nano2",
    "google/nano-banana-2.1": "nano2",
    "google/nano-banana-2": "nano2",
    "nano2": "nano2",
    # nano3 = Nano Banana 3
    "google/gemini-nano-banana-3": "nano3",
    "google/nano-banana-3": "nano3",
    "nano3": "nano3",
    # nano2-lite = Nano Banana 2 Lite
    "google/gemini-3.1-flash-lite-image": "nano2-lite",
    "google/nano-banana-2-lite": "nano2-lite",
    "nano2-lite": "nano2-lite",
    # 以下账号不可用，保留映射是为了报出准确原因而不是 unknown model
    "google/gemini-3-pro-image": "nano-pro",
    "google/nano-banana-pro": "nano-pro",
    "google/imagen-4": "image4",
}

#: 运营方可按账号裁剪可用模型：GFLOW_MODELS_UNAVAILABLE="nano-pro,image4,veo-lite-lp"
for _name in os.environ.get("GFLOW_MODELS_UNAVAILABLE", "").split(","):
    _name = _name.strip()
    if not _name:
        continue
    _internal = IMAGE_SLUGS.get(_name) or VIDEO_SLUGS.get(_name) or _name
    UNAVAILABLE[_internal] = os.environ.get(
        "GFLOW_MODELS_UNAVAILABLE_REASON",
        "marked unavailable by the operator / not offered on this account",
    )


#: 图层分解“虚拟模型”：不是文生图，而是需要输入图的 Nano Banana 3 Image Extract
LAYER_MODELS = {
    "google/nano-banana-3-layer-decomposition",
    "google/gemini-nano-banana-3-layer-decomposition",
    "nano-banana-3-layer-decomposition",
    "layer-decomposition",
}


async def resolve_input_image(body: dict[str, Any], target: Path) -> str | None:
    """从请求里取输入图：服务端路径 / Flow media UUID / base64 data URL / HTTP(S) URL。"""
    candidates: list[Any] = [body.get("source"), body.get("image")]
    refs = body.get("input_references")
    if isinstance(refs, list) and refs:
        first = refs[0]
        if isinstance(first, str):
            candidates.append(first)
        elif isinstance(first, dict):
            candidates.append((first.get("image_url") or {}).get("url") or first.get("url"))
    if isinstance(body.get("image_url"), dict):
        candidates.append(body["image_url"].get("url"))
    for cand in candidates:
        if not isinstance(cand, str) or not cand.strip():
            continue
        cand = cand.strip()
        if cand.startswith("data:"):
            try:
                raw = base64.b64decode(cand.split(",", 1)[1])
            except Exception:
                continue
            target.mkdir(parents=True, exist_ok=True)
            p = target / "_input" / "input.png"  # 独立子目录，避免被当成输出图层
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            return str(p)
        if re.fullmatch(r"[0-9a-f-]{36}", cand):  # Flow media UUID
            return cand
        if cand.startswith("http://") or cand.startswith("https://"):
            # OpenRouter 的 input_references 允许 HTTP(S) URL；下载到服务端（限 20MB）
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                    async with client.stream("GET", cand) as r:
                        if r.status_code != 200:
                            continue
                        chunks, total = [], 0
                        async for chunk in r.aiter_bytes():
                            total += len(chunk)
                            if total > 20 * 1024 * 1024:
                                break
                            chunks.append(chunk)
                        if total > 20 * 1024 * 1024:
                            continue
                        raw = b"".join(chunks)
            except Exception:
                continue
            if not raw:
                continue
            p = target / "_input" / "input.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            return str(p)
        if cand.startswith("/") and Path(cand).is_file():
            return cand
    return None


# ---------------------------------------------------------------- OpenAI / OpenRouter 兼容 REST（通用）


async def run_layers(source: str, prompt: str | None, target: Path, *, hold_lock: bool = True) -> list[str]:
    """图层分解，返回输出文件列表；抛异常由调用方转成 500。"""
    args = ["image", "layers", source, "--out-dir", str(target), "--json"]
    if prompt:
        args += ["--prompt", prompt]
    layer_timeout = max(REST_IMAGE_TIMEOUT, 180)
    if hold_lock:
        async with GEN_LOCK:
            await _ensure_default_project()
            await gflow(args, timeout=layer_timeout)
    else:
        await _ensure_default_project()
        await gflow(args, timeout=layer_timeout)
    files = [f for f in files_in(target, (".png", ".jpg", ".jpeg")) if "/_input/" not in f]
    if not files:
        raise RuntimeError("no layers produced")
    return files


def layers_response(model: str, files: list[str], target: Path) -> JSONResponse:
    data = []
    for f in files:
        name = Path(f).name
        data.append({
            "b64_json": base64.b64encode(Path(f).read_bytes()).decode(),
            "layer": name,
            "role": "background" if "background" in name else "foreground",
            "mime_type": "image/png" if f.endswith(".png") else "image/jpeg",
        })
    return JSONResponse({"created": int(time.time()), "model": model, "data": data,
                         "files": files, "out_dir": str(target), "layer_count": len(files)})


async def rest_models(request):
    data = []
    for slug, internal, name, aliases in (
        ("google/gemini-nano-banana-2.1", "nano2", "Nano Banana 2.1", ["nano2", "google/nano-banana-2.1"]),
        ("google/gemini-nano-banana-3", "nano3", "Nano Banana 3", ["nano3", "google/nano-banana-3"]),
        ("google/gemini-3.1-flash-lite-image", "nano2-lite", "Nano Banana 2 Lite", ["nano2-lite", "google/nano-banana-2-lite"]),
        ("google/gemini-3-pro-image", "nano-pro", "Nano Banana Pro", ["nano-pro"]),
        ("google/imagen-4", "image4", "Imagen 4", ["image4", "imagen4"]),
    ):
        data.append({"id": slug, "object": "model", "owned_by": "google-flow", "name": name,
                     "aliases": aliases, "available": internal not in UNAVAILABLE,
                     "unavailable_reason": UNAVAILABLE.get(internal),
                     "architecture": {"output_modalities": ["image"]}})
    data.append({"id": "google/nano-banana-3-layer-decomposition", "object": "model",
                 "owned_by": "google-flow", "name": "Nano Banana 3 Image Extract（图层分解，需输入图，0 credit）",
                 "aliases": ["google/gemini-nano-banana-3-layer-decomposition", "nano-banana-3-layer-decomposition"],
                 "available": True,
                 "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["image"]}})
    for slug, internal in (("google/veo-3.1-lite", "veo-lite"),
                           ("google/veo-3.1-lite-low-priority", "veo-lite-lp"),
                           ("google/omni-1.2-flash", "omni-1.2-flash"),
                           ("google/veo-3.1-fast", "veo-fast"),
                           ("google/veo-3.1-quality", "veo-quality"),
                           ("google/omni-flash", "omni-flash")):
        data.append({"id": slug, "object": "model", "owned_by": "google-flow",
                     "available": internal not in UNAVAILABLE,
                     "unavailable_reason": UNAVAILABLE.get(internal),
                     "architecture": {"output_modalities": ["video"]}})
    return JSONResponse({"object": "list", "data": data, "unavailable": UNAVAILABLE})


async def rest_image_generations(request):
    """OpenAI Images API 形状（OpenRouter 同路径）：同步返回 b64_json。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"message": "request body must be JSON"}}, status_code=400)
    prompt = (body.get("prompt") or "").strip()
    model = body.get("model", "nano2")
    if isinstance(model, str):
        model = IMAGE_SLUGS.get(model, model)  # OpenRouter slug → 内部名

    if model in LAYER_MODELS:  # 图层分解：走 image layers，不是 t2i
        target = new_dir("layers")
        source = await resolve_input_image(body, target)
        if not source:
            return JSONResponse({"error": {
                "message": f"{model} 是图层分解模型，需要输入图：source/image 给服务端路径或 Flow media UUID，"
                           "input_references/image_url 可给 base64 data URL 或 HTTP(S) URL",
                "type": "invalid_request_error", "param": "source"}}, status_code=400)
        if not await _acquire_rest_slot():
            return _busy_response()
        try:
            files = await run_layers(source, prompt or None, target, hold_lock=False)
        except Exception as exc:
            _maybe_reset_default_project(str(exc))
            return JSONResponse({"error": {"message": str(exc)[:600], "type": "server_error",
                                           "code": "layer_decomposition_failed"}}, status_code=500)
        finally:
            GEN_LOCK.release()
        return layers_response(model, files, target)

    if not prompt:
        return JSONResponse({"error": {"message": "prompt is required"}}, status_code=400)
    if (bad := check_model(model, "image")):
        return JSONResponse({"error": bad["error"]}, status_code=404)
    img_cfg = body.get("image_config") if isinstance(body.get("image_config"), dict) else {}
    resolution = _parse_resolution(
        body.get("resolution") or img_cfg.get("resolution") or body.get("image_size") or img_cfg.get("image_size"),
        body.get("size"),
    )
    if MAX_RESOLUTION == "1K" and resolution != "1K":
        return _unsupported_feature_response(
            f"gflow-api only supports 1K resolution (got {resolution}); failover for higher resolutions",
            "unsupported_resolution",
        )
    aspect = _parse_aspect(body.get("aspect_ratio") or body.get("size"))
    count = max(1, min(4, int(body.get("n", 1))))
    target = new_dir("img")
    if not await _acquire_rest_slot():
        return _busy_response()
    try:
        await _ensure_default_project()
        await gflow(["image", "t2i", prompt, "--model", model, "--aspect", aspect,
                     "-n", str(count), "--out", str(target), "-o", "json"], timeout=REST_IMAGE_TIMEOUT)
    except Exception as exc:
        msg = str(exc)
        _maybe_reset_default_project(msg)
        if "未完成" in msg and "超过" in msg:
            return JSONResponse({"error": {"message": msg[:600], "type": "server_error",
                                           "code": "generation_timeout"}}, status_code=504)
        return JSONResponse({"error": {"message": msg[:600], "type": "server_error",
                                       "code": "generation_failed"}}, status_code=500)
    finally:
        GEN_LOCK.release()
    files = files_in(target, (".png", ".jpg", ".jpeg", ".webp"))
    if not files:
        return JSONResponse({"error": {"message": "no image produced", "type": "server_error"}}, status_code=500)
    return JSONResponse({
        "created": int(time.time()),
        "data": [{"b64_json": base64.b64encode(Path(f).read_bytes()).decode()} for f in files[:4]],
        "files": files,
        "aspect": aspect,
        "resolution": "1K",
    })


async def _collect_json_edit_refs(body: dict[str, Any], target: Path, allow_uuid: bool = False) -> list[str]:
    """从 JSON 请求提取最多 4 张输入参考图（data URL / base64 / HTTP(S) URL / 服务端路径 / 可选 UUID）。"""
    raw_cands: list[Any] = []
    for key in ("source", "image", "images", "image_input", "input_references", "image_url"):
        val = body.get(key)
        if not val:
            continue
        raw_cands.extend(val if isinstance(val, list) else [val])

    urls: list[str] = []
    for item in raw_cands:
        if isinstance(item, str):
            s = item.strip()
        elif isinstance(item, dict):
            s = str((item.get("image_url") or {}).get("url") or item.get("url") or "").strip()
            if not s and item.get("b64_json"):
                s = f"data:image/png;base64,{str(item['b64_json']).strip()}"
        else:
            s = ""
        if s and s not in urls:
            urls.append(s)

    input_dir = target / "_input"
    input_dir.mkdir(parents=True, exist_ok=True)
    refs: list[str] = []
    for cand in urls:
        if len(refs) >= 4:
            break
        if cand.startswith("data:"):
            try:
                raw = base64.b64decode(cand.split(",", 1)[1])
            except Exception:
                continue
            if len(raw) > 20 * 1024 * 1024:
                continue
            p = input_dir / f"ref{len(refs)}.png"
            p.write_bytes(raw)
            refs.append(str(p))
        elif allow_uuid and re.fullmatch(r"[0-9a-f-]{36}", cand):
            refs.append(cand)
        elif cand.startswith("http://") or cand.startswith("https://"):
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                    async with client.stream("GET", cand) as r:
                        if r.status_code != 200:
                            continue
                        chunks, total = [], 0
                        async for chunk in r.aiter_bytes():
                            total += len(chunk)
                            if total > 20 * 1024 * 1024:
                                break
                            chunks.append(chunk)
                        if total > 20 * 1024 * 1024 or not chunks:
                            continue
                        raw = b"".join(chunks)
            except Exception:
                continue
            p = input_dir / f"ref{len(refs)}.png"
            p.write_bytes(raw)
            refs.append(str(p))
        elif cand.startswith("/") and Path(cand).is_file():
            refs.append(cand)
        elif not cand.startswith(("http://", "https://", "/")) and len(cand) > 64:
            try:
                raw = base64.b64decode(cand)
            except Exception:
                continue
            if 0 < len(raw) <= 20 * 1024 * 1024:
                p = input_dir / f"ref{len(refs)}.png"
                p.write_bytes(raw)
                refs.append(str(p))
    return refs


async def rest_image_edits(request):
    """OpenAI Images Edits：支持 multipart 上传与 JSON，普通模型走 i2i --ref，图层模型走 image layers。"""
    ctype = (request.headers.get("content-type") or "").lower()
    is_json = "application/json" in ctype

    if is_json:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"message": "request body must be JSON"}}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": {"message": "request body must be a JSON object"}}, status_code=400)
        prompt = (body.get("prompt") or "").strip()
        model = body.get("model", "nano2")
        if isinstance(model, str):
            model = IMAGE_SLUGS.get(model, model)
        target = new_dir("layers" if model in LAYER_MODELS else "edit")
        refs = await _collect_json_edit_refs(body, target, allow_uuid=(model in LAYER_MODELS))
        if not refs:
            return JSONResponse({"error": {"message": "at least one source image is required",
                                           "param": "image"}}, status_code=400)
        count = max(1, min(4, int(body.get("n", 1))))
        aspect = _parse_aspect(body.get("aspect_ratio") or body.get("size"))
        img_cfg = body.get("image_config") if isinstance(body.get("image_config"), dict) else {}
        resolution = _parse_resolution(
            body.get("resolution") or img_cfg.get("resolution") or body.get("image_size") or img_cfg.get("image_size"),
            body.get("size"),
        )
        has_mask = bool(body.get("mask") or body.get("markup"))
    else:
        form = await request.form()
        prompt = (form.get("prompt") or "").strip()
        model = form.get("model", "nano2")
        if isinstance(model, str):
            model = IMAGE_SLUGS.get(model, model)
        has_mask = bool(form.get("mask") or form.get("markup") or form.getlist("mask"))
        uploads = []
        for key in ("image", "image[]", "images"):
            for item in form.getlist(key):
                if hasattr(item, "read"):
                    uploads.append(item)
        if not uploads:
            return JSONResponse({"error": {"message": "multipart field `image` (one or more files) is required",
                                           "param": "image"}}, status_code=400)
        target = new_dir("layers" if model in LAYER_MODELS else "edit")
        input_dir = target / "_input"
        input_dir.mkdir(parents=True, exist_ok=True)
        refs = []
        for i, up in enumerate(uploads[:4]):
            raw = await up.read()
            if len(raw) > 20 * 1024 * 1024:
                return JSONResponse({"error": {"message": "each image must be <= 20MB"}}, status_code=400)
            p = input_dir / f"ref{i}.png"
            p.write_bytes(raw)
            refs.append(str(p))
        count = max(1, min(4, int(form.get("n", 1))))
        aspect = _parse_aspect(form.get("aspect_ratio") or form.get("size"))
        resolution = _parse_resolution(form.get("resolution") or form.get("image_size"), form.get("size"))

    if model in LAYER_MODELS:
        if not await _acquire_rest_slot():
            return _busy_response()
        try:
            files = await run_layers(refs[0], prompt or None, target, hold_lock=False)
        except Exception as exc:
            msg = str(exc)
            _maybe_reset_default_project(msg)
            if "未完成" in msg and "超过" in msg:
                return JSONResponse({"error": {"message": msg[:600], "type": "server_error",
                                               "code": "generation_timeout"}}, status_code=504)
            return JSONResponse({"error": {"message": msg[:600], "type": "server_error",
                                           "code": "layer_decomposition_failed"}}, status_code=500)
        finally:
            GEN_LOCK.release()
        return layers_response(model, files, target)

    if not prompt:
        return JSONResponse({"error": {"message": "prompt is required", "param": "prompt"}}, status_code=400)
    if (bad := check_model(model, "image")):
        return JSONResponse({"error": bad["error"]}, status_code=404)
    if has_mask:
        return _unsupported_feature_response(
            "gflow-api does not support mask/inpainting edits; failover to a mask-capable provider",
            "unsupported_mask",
        )
    if MAX_RESOLUTION == "1K" and resolution != "1K":
        return _unsupported_feature_response(
            f"gflow-api only supports 1K resolution (got {resolution}); failover for higher resolutions",
            "unsupported_resolution",
        )
    args = ["image", "i2i", prompt, "--model", model, "--aspect", aspect,
            "-n", str(count), "--out", str(target), "-o", "json"]
    for r in refs:
        args += ["--ref", r]
    if not await _acquire_rest_slot():
        return _busy_response()
    try:
        await _ensure_default_project()
        await gflow(args, timeout=REST_IMAGE_TIMEOUT)
    except Exception as exc:
        msg = str(exc)
        _maybe_reset_default_project(msg)
        if "未完成" in msg and "超过" in msg:
            return JSONResponse({"error": {"message": msg[:600], "type": "server_error",
                                           "code": "generation_timeout"}}, status_code=504)
        return JSONResponse({"error": {"message": msg[:600], "type": "server_error",
                                       "code": "generation_failed"}}, status_code=500)
    finally:
        GEN_LOCK.release()
    files = [f for f in files_in(target, (".png", ".jpg", ".jpeg", ".webp")) if "/_input/" not in f]
    if not files:
        return JSONResponse({"error": {"message": "no image produced", "type": "server_error"}}, status_code=500)
    return JSONResponse({
        "created": int(time.time()),
        "data": [{"b64_json": base64.b64encode(Path(f).read_bytes()).decode()} for f in files[:4]],
        "files": files, "model": model, "aspect": aspect, "resolution": "1K",
    })


# ---------------------------------------------------------------- 启动


class BearerMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.headers.get("authorization") != f"Bearer {API_TOKEN}":
            return JSONResponse({"error": {"message": "missing or invalid bearer token"}}, status_code=401)
        return await call_next(request)


def main() -> None:
    import sys
    if "--stdio" in sys.argv:
        server.run("stdio")
        return
    app = server.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True, host=HOST,
    )
    app.add_middleware(BearerMiddleware)
    # OpenRouter 兼容的视频 REST（与 MCP 共用同一任务表和串行队列）
    app.add_route("/api/v1/videos", rest_video_submit, methods=["POST"])
    app.add_route("/api/v1/videos/models", rest_video_models, methods=["GET"])
    app.add_route("/api/v1/videos/{job_id}", rest_video_status, methods=["GET"])
    app.add_route("/api/v1/videos/{job_id}/content", rest_video_content, methods=["GET"])
    app.add_route("/api/v1/models", rest_models, methods=["GET"])
    app.add_route("/api/v1/images/generations", rest_image_generations, methods=["POST"])
    app.add_route("/api/v1/images", rest_image_generations, methods=["POST"])
    app.add_route("/api/v1/images/edits", rest_image_edits, methods=["POST"])
    # OpenAI SDK convention: base_url = http://host:9008/v1
    app.add_route("/v1/models", rest_models, methods=["GET"])
    app.add_route("/v1/images/generations", rest_image_generations, methods=["POST"])
    app.add_route("/v1/images", rest_image_generations, methods=["POST"])
    app.add_route("/v1/images/edits", rest_image_edits, methods=["POST"])
    app.add_route("/v1/videos", rest_video_submit, methods=["POST"])
    app.add_route("/v1/videos/models", rest_video_models, methods=["GET"])
    app.add_route("/v1/videos/{job_id}", rest_video_status, methods=["GET"])
    app.add_route("/v1/videos/{job_id}/content", rest_video_content, methods=["GET"])
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")


if __name__ == "__main__":
    main()
