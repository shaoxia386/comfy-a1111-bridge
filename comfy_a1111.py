#!/usr/bin/env python3
"""ComfyUI -> A1111 (/sdapi/v1) 兼容桥。

Automatic1111 的 /sdapi/v1 是很多 AI 视觉小说 / 聊天前端事实上的「本地出图标准」，
ComfyUI 却不是那个形状。这个桥把两边接起来：收 A1111 的 txt2img，翻成 ComfyUI
workflow，等它画完，再按 A1111 的格式把 base64 图回过去。

只依赖标准库 + ComfyUI 自己的 HTTP API，不需要 pip 装任何东西。

    python comfy_a1111.py                      # 自动找 ComfyUI，找不到就自己拉起
    python comfy_a1111.py --comfy-root <秋叶包根目录>
    python comfy_a1111.py --comfy http://192.168.1.10:8188 --no-spawn

接口：
    POST /sdapi/v1/txt2img                 必须
    GET  /sdapi/v1/sd-models               模型下拉
    GET  /sdapi/v1/samplers               采样器下拉
    GET  /sdapi/v1/schedulers             调度器下拉
    GET  /sdapi/v1/loras                  LoRA 列表
    POST /sdapi/v1/refresh-loras          刷新 LoRA
    GET  /sdapi/v1/progress               进度（固定 0，实时进度要 websocket）
    GET  /sdapi/v1/options                A1111 自检用
    GET  /health                          排障：桥 + ComfyUI + GPU + checkpoint

采样器名两边的写法都认：A1111 的 `DPM++ 2M Karras`、NovelAI 的 `k_dpmpp_2m`，
都会翻译成 ComfyUI 的 `dpmpp_2m` + `karras`；认不出来退回 `euler` 并在 info 里说明。

已知不支持：img2img（A1111 的 /sdapi/v1/img2img）。本桥只服务「按提示词出图」。
"""

from __future__ import annotations

import argparse
import atexit
import base64
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "0.1.0"

COMFY = "http://127.0.0.1:8188"
PORT = 7860
TIMEOUT_DRAW = 600.0
CACHE_TTL = 60.0

_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()


# ---------------------------------------------------------------- 错误与日志


class ComfyDown(RuntimeError):
    """ComfyUI 连不上。文案是给人看的，不是给 Python 看的。"""


class ComfyError(RuntimeError):
    """ComfyUI 回了非 2xx，带原文。"""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"ComfyUI 回了 HTTP {status}：{body[:400]}")
        self.status = status
        self.body = body


def log(*args) -> None:
    print(time.strftime("[%H:%M:%S]"), *args, flush=True)


# ---------------------------------------------------------------- ComfyUI 客户端


def _request(method: str, path: str, body: object | None = None,
             timeout: float = 30.0, raw: bool = False):
    url = COMFY.rstrip("/") + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:600].decode("utf-8", "replace")
        raise ComfyError(e.code, detail) from e
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        raise ComfyDown(
            f"连不上 ComfyUI（{COMFY}）：{reason}\n"
            "  先启动 ComfyUI（绘世启动器/ComfyUI.bat），"
            "或者给桥加 --comfy-root <秋叶包根目录> 让它自己拉起来。"
        ) from e
    except (ConnectionError, TimeoutError) as e:
        raise ComfyDown(
            f"和 ComfyUI（{COMFY}）的连接断了：{e}\n"
            "  ComfyUI 是不是刚崩了？去看它的窗口。"
        ) from e
    if raw:
        return payload
    if not payload:
        return None
    return json.loads(payload.decode("utf-8"))


def _cached(key: str, build):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
    value = build()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def _object_info(node: str) -> dict:
    return _request("GET", f"/object_info/{urllib.parse.quote(node)}") or {}


def _input_choices(node: str, field: str) -> list[str]:
    info = _object_info(node)
    spec = (((info.get(node) or {}).get("input") or {}).get("required") or {}).get(field)
    if not spec or not isinstance(spec, list):
        return []
    first = spec[0]
    return list(first) if isinstance(first, list) else []


def checkpoints() -> list[str]:
    return _cached("ckpt", lambda: _input_choices("CheckpointLoaderSimple", "ckpt_name"))


def loras() -> list[str]:
    return _cached("lora", lambda: _input_choices("LoraLoader", "lora_name"))


def comfy_alive() -> tuple[bool, str]:
    try:
        info = _request("GET", "/system_stats", timeout=8)
        devices = (info or {}).get("devices") or []
        name = devices[0].get("name") if devices else "?"
        vram = devices[0].get("vram_total") if devices else 0
        return True, f"{name} / {round((vram or 0) / 1024**3, 1)} GB"
    except (ComfyDown, ComfyError) as e:
        return False, str(e).splitlines()[0]
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


# ------------------------------------------------------- 自动找 / 自动拉起 ComfyUI


def _looks_like_root(path: str) -> bool:
    """秋叶整合包根目录：同时有 python\\python.exe 和 ComfyUI\\main.py。"""
    if not path:
        return False
    return (
        os.path.isfile(os.path.join(path, "python", "python.exe"))
        and os.path.isfile(os.path.join(path, "ComfyUI", "main.py"))
    )


def guess_comfy_root() -> str:
    """按常见摆放位置找秋叶包，找不到返回空串。"""
    env = (os.environ.get("COMFYUI_ROOT") or "").strip()
    if _looks_like_root(env):
        return env

    drives = [f"{d}:\\" for d in "CDEFGH" if os.path.exists(f"{d}:\\")]
    for drive in drives:
        for guess in ("ComfyUI", os.path.join(drive, "ai", "ComfyUI"),
                      os.path.join(drive, "AI", "ComfyUI")):
            if _looks_like_root(guess):
                return guess
    # 再浅扫两层：D:\ai生图\ComfyUI-aki-v3.2 这种
    for drive in drives:
        try:
            with os.scandir(drive) as tops:
                for top in tops:
                    if not top.is_dir():
                        continue
                    try:
                        with os.scandir(top.path) as subs:
                            for sub in subs:
                                if not sub.is_dir() or "comfy" not in sub.name.lower():
                                    continue
                                if _looks_like_root(sub.path):
                                    return sub.path
                                parent = os.path.dirname(sub.path)
                                if _looks_like_root(parent):
                                    return parent
                    except OSError:
                        continue
        except OSError:
            continue
    return ""


_comfy_proc: subprocess.Popen | None = None


def spawn_comfy(root: str, wait: float = 180.0) -> bool:
    """ComfyUI 没开着就替用户拉一个（无窗口）。"""
    global _comfy_proc
    python = os.path.join(root, "python", "python.exe")
    entry = os.path.join(root, "ComfyUI", "main.py")
    if not (os.path.isfile(python) and os.path.isfile(entry)):
        log(f"--comfy-root 里找不到 python\\python.exe 或 ComfyUI\\main.py：{root}")
        return False
    host = re.sub(r"^https?://", "", COMFY).split(":")[0] or "127.0.0.1"
    port = COMFY.rstrip("/").split(":")[-1] or "8188"
    cmd = [python, entry, "--listen", host, "--port", port, "--disable-all-custom-nodes"]
    log(f"拉起 ComfyUI（--port {port}）……")
    _comfy_proc = subprocess.Popen(
        cmd, cwd=os.path.join(root, "ComfyUI"),
        creationflags=0x08000000 if os.name == "nt" else 0,   # 别弹黑框
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    atexit.register(kill_comfy)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(1.0)
        ok, detail = comfy_alive()
        if ok:
            log(f"ComfyUI 就绪：{detail}")
            return True
        if _comfy_proc.poll() is not None:
            log("ComfyUI 自己退出了——多半是路径不对或缺少依赖，单独开它看报错")
            return False
    log(f"等了 {wait:.0f} 秒 ComfyUI 还没起来")
    return False


def kill_comfy() -> None:
    if _comfy_proc is not None and _comfy_proc.poll() is None:
        log("关掉随桥启动的 ComfyUI")
        try:
            _comfy_proc.terminate()
            _comfy_proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------ 采样器/参数翻译

_SAMPLERS = {
    "euler": ("euler", "normal"),
    "eulera": ("euler_ancestral", "normal"),
    "eulerancestral": ("euler_ancestral", "normal"),
    "heun": ("heun", "normal"),
    "heunpp2": ("heunpp2", "normal"),
    "lms": ("lms", "normal"),
    "dpm2": ("dpm_2", "normal"),
    "dpm2a": ("dpm_2_ancestral", "normal"),
    "dpm2ancestral": ("dpm_2_ancestral", "normal"),
    "dpmfast": ("dpm_fast", "normal"),
    "dpmadaptive": ("dpm_adaptive", "normal"),
    "dpmpp2sancestral": ("dpmpp_2s_ancestral", "normal"),
    "dpmpp2s": ("dpmpp_2s_ancestral", "normal"),
    "dpmppsde": ("dpmpp_sde", "normal"),
    "dpmppsdegpu": ("dpmpp_sde_gpu", "normal"),
    "dpmpp2m": ("dpmpp_2m", "normal"),
    "dpmpp2msde": ("dpmpp_2m_sde", "normal"),
    "dpmpp2msdegpu": ("dpmpp_2m_sde_gpu", "normal"),
    "dpmpp3msde": ("dpmpp_3m_sde", "normal"),
    "dpmpp3msdegpu": ("dpmpp_3m_sde_gpu", "normal"),
    "ddpm": ("ddpm", "normal"),
    "ddim": ("ddim", "normal"),
    "lcm": ("lcm", "normal"),
    "unipc": ("uni_pc", "normal"),
    "unipcbh2": ("uni_pc_bh2", "normal"),
    "pndm": ("euler", "normal"),
    "plms": ("euler", "normal"),
}

_SCHEDULERS = ("normal", "karras", "exponential", "sgm_uniform", "simple",
               "ddim_uniform", "beta", "linear_quadratic", "kl_optimal")

_SCHED_SUFFIXES = ("karras", "exponential", "sgmuniform", "simple", "ddimuniform",
                   "beta", "linearquadratic", "kloptimal")


def _norm(text: str) -> str:
    """归一化采样器名。

    A1111 的 `DPM++` 意思是 `dpmpp`，所以 `++` 必须先换成 `pp` 再滤掉符号——
    直接把 `+` 当符号删掉会得到 `dpm2m`，跟真正的 `dpmpp_2m` 差一个 `pp`。
    """
    text = (text or "").lower().replace("++", "pp").replace("+", "p")
    return re.sub(r"[^a-z0-9]", "", text)


def resolve_sampler(name: str, scheduler: str = "") -> tuple[str, str, str | None]:
    """A1111 / NovelAI 的采样器名 -> (comfy sampler_name, scheduler, note)。"""
    raw = (name or "").strip()
    n = _norm(raw)
    sched = _norm(scheduler)
    for suffix in _SCHED_SUFFIXES:
        if n.endswith(suffix) and n != suffix:
            n = n[: -len(suffix)]
            sched = sched or suffix
            break
    if n.startswith("k") and n[1:] in _SAMPLERS:      # NovelAI 的 k_euler / k_dpmpp_2m
        n = n[1:]
    pair = _SAMPLERS.get(n)
    note = None
    if pair is None:
        pair = ("euler", "normal")
        note = f"没认出来的采样器「{raw}」，退回 euler"
    sampler_name, default_sched = pair
    scheduler = sched if sched in _SCHEDULERS else default_sched
    return sampler_name, scheduler, note


_LORA_RE = re.compile(r"<lora:([^:>]+):([0-9.]+)>", re.IGNORECASE)


def split_loras(prompt: str) -> tuple[str, list[tuple[str, float]]]:
    """把 <lora:name:0.8> 从提示词里摘出来（ComfyUI 用节点加载）。"""
    found: list[tuple[str, float]] = []

    def take(m: re.Match) -> str:
        found.append((m.group(1).strip(), float(m.group(2))))
        return ""

    cleaned = _LORA_RE.sub(take, prompt or "")
    return re.sub(r"\s{2,}", " ", cleaned).strip(" ,"), found


def _pick_checkpoint(wanted: str) -> tuple[str, str | None]:
    names = checkpoints()
    if not names:
        raise ComfyDown("ComfyUI 一个 checkpoint 都没有：先把模型放进 models\\checkpoints")
    if not wanted:
        return names[0], None
    if wanted in names:
        return wanted, None
    stem = wanted.lower().removesuffix(".safetensors").removesuffix(".ckpt")
    for n in names:
        if n.lower().removesuffix(".safetensors").removesuffix(".ckpt") == stem:
            return n, None
        if stem in n.lower():
            return n, f"模型名「{wanted}」按包含匹配到 {n}"
    return names[0], f"没有模型「{wanted}」，用了 {names[0]}"


def build_workflow(req: dict) -> tuple[dict, dict]:
    prompt, lora_marks = split_loras(str(req.get("prompt") or ""))
    negative = str(req.get("negative_prompt") or "")

    width = max(64, int(req.get("width") or 1024) // 8 * 8)
    height = max(64, int(req.get("height") or 1024) // 8 * 8)
    steps = min(100, max(1, int(req.get("steps") or 24)))
    cfg = min(30.0, max(0.0, float(req.get("cfg_scale") or 7.0)))
    seed = req.get("seed")
    seed = random.randint(0, 2**31 - 1) if seed in (None, "", -1) else int(seed) % (2**32)

    override = (req.get("override_settings") or {})
    wanted_ckpt = str(override.get("sd_model_checkpoint") or "")
    ckpt, ckpt_note = _pick_checkpoint(wanted_ckpt)

    sampler_name, scheduler, sampler_note = resolve_sampler(
        str(req.get("sampler_name") or ""), str(req.get("scheduler") or "")
    )

    nodes: dict[str, dict] = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["1", 1]}},
        "4": {"class_type": "EmptyLatentImage",
              "inputs": {"width": width, "height": height, "batch_size": 1}},
        "5": {"class_type": "KSampler",
              "inputs": {"model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0],
                         "latent_image": ["4", 0], "seed": seed, "steps": steps,
                         "cfg": cfg, "sampler_name": sampler_name,
                         "scheduler": scheduler, "denoise": 1.0}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage",
              "inputs": {"images": ["6", 0], "filename_prefix": "a1111-bridge"}},
    }

    # LoRA：插在 checkpoint 和文本编码之间，多个就串起来
    model_ref, clip_ref = ["1", 0], ["1", 1]
    available = {n.lower() for n in loras()}
    unused: list[str] = []
    for index, (name, weight) in enumerate(lora_marks):
        hit = name if name in available else next(
            (n for n in loras() if n.lower() == name.lower()), None
        )
        if hit is None:
            unused.append(name)
            continue
        node_id = str(10 + index)
        nodes[node_id] = {
            "class_type": "LoraLoader",
            "inputs": {"model": model_ref, "clip": clip_ref, "lora_name": hit,
                       "strength_model": weight, "strength_clip": weight},
        }
        model_ref, clip_ref = [node_id, 0], [node_id, 1]
    if lora_marks:
        nodes["5"]["inputs"]["model"] = model_ref
        nodes["2"]["inputs"]["clip"] = clip_ref
        nodes["3"]["inputs"]["clip"] = clip_ref

    notes = [n for n in (ckpt_note, sampler_note) if n]
    if unused:
        notes.append("没找到 LoRA：" + ", ".join(unused))
    meta = {"seed": seed, "steps": steps, "cfg": cfg, "width": width, "height": height,
            "checkpoint": ckpt, "sampler": f"{sampler_name}/{scheduler}",
            "notes": notes, "loras": [m[0] for m in lora_marks if m[0] not in unused]}
    return nodes, meta


def run_workflow(nodes: dict) -> tuple[bytes, dict]:
    client_id = str(uuid.uuid4())
    queued = _request("POST", "/prompt", {"prompt": nodes, "client_id": client_id}) or {}
    prompt_id = queued.get("prompt_id")
    if not prompt_id:
        raise ComfyError(500, f"ComfyUI 没接这单：{json.dumps(queued, ensure_ascii=False)[:400]}")
    if queued.get("node_errors"):
        raise ComfyError(
            502, "workflow 有问题：" + json.dumps(queued["node_errors"], ensure_ascii=False)[:400]
        )

    started = time.time()
    while time.time() - started < TIMEOUT_DRAW:
        time.sleep(0.5)
        history = _request("GET", f"/history/{prompt_id}", timeout=20) or {}
        entry = history.get(prompt_id)
        if not entry:
            continue
        status = (entry.get("status") or {})
        if status.get("status_str") == "error":
            messages = status.get("messages") or []
            raise ComfyError(
                502, "ComfyUI 报错：" + json.dumps(messages[-2:], ensure_ascii=False)[:500]
            )
        images = []
        for out in (entry.get("outputs") or {}).values():
            images.extend(out.get("images") or [])
        if not images:
            continue
        first = images[0]
        query = urllib.parse.urlencode({
            "filename": first.get("filename", ""),
            "subfolder": first.get("subfolder", ""),
            "type": first.get("type", "output"),
        })
        blob = _request("GET", f"/view?{query}", timeout=60, raw=True)
        return blob, {"prompt_id": prompt_id, "queue_ms": round((time.time() - started) * 1000)}
    raise ComfyError(504, f"等了 {TIMEOUT_DRAW:.0f} 秒还没画完（prompt_id={prompt_id}）")


# --------------------------------------------------------------------- HTTP 层


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, code: int, message: str) -> None:
        log("  !!", code, message.replace("\n", " ")[:300])
        self._send(code, {"detail": message})

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as e:
            raise ValueError(f"请求体不是 JSON：{e}") from e

    def log_message(self, fmt, *args):  # 安静点，只留我们自己的日志
        return

    # ---- GET
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/health", "/"):
                ok, detail = comfy_alive()
                self._send(200, {"bridge": "ok", "version": __version__, "comfy": ok,
                                 "gpu": detail, "comfy_url": COMFY,
                                 "checkpoints": checkpoints() if ok else []})
            elif path == "/sdapi/v1/sd-models":
                self._send(200, [{"title": n, "model_name": n, "hash": "", "sha256": "",
                                  "filename": n, "config": None} for n in checkpoints()])
            elif path == "/sdapi/v1/samplers":
                self._send(200, [{"name": n} for n in (
                    "Euler a", "Euler", "DPM++ 2M", "DPM++ 2M Karras", "DPM++ SDE",
                    "DPM++ 2M SDE", "DDIM", "LCM", "UniPC")])
            elif path == "/sdapi/v1/schedulers":
                self._send(200, [{"name": n, "label": n} for n in _SCHEDULERS])
            elif path == "/sdapi/v1/loras":
                self._send(200, [{"name": n, "alias": n, "path": n} for n in loras()])
            elif path == "/sdapi/v1/progress":
                self._send(200, {"progress": 0.0, "eta_relative": 0.0,
                                 "state": {}, "current_image": None})
            elif path == "/sdapi/v1/options":
                names = checkpoints()
                self._send(200, {"sd_model_checkpoint": names[0] if names else ""})
            else:
                self._fail(404, f"没有这个接口：{path}（这台桥只做 txt2img）")
        except ComfyDown as e:
            self._fail(503, str(e))
        except ComfyError as e:
            self._fail(502, str(e))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._fail(500, f"{type(e).__name__}: {e}")

    # ---- POST
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/sdapi/v1/refresh-loras":
                with _cache_lock:
                    _cache.pop("lora", None)
                self._send(200, {"detail": "ok"})
                return
            if path != "/sdapi/v1/txt2img":
                self._fail(404, f"没有这个接口：{path}（这台桥只做 txt2img）")
                return

            req = self._body()
            nodes, meta = build_workflow(req)
            log(f"txt2img {meta['width']}x{meta['height']} {meta['steps']}步 "
                f"{meta['checkpoint']} {meta['sampler']} seed={meta['seed']}")
            for note in meta["notes"]:
                log("  ~", note)
            blob, run = run_workflow(nodes)
            log(f"  ok {len(blob)//1024} KB，{run['queue_ms']} ms")
            self._send(200, {
                "images": [base64.b64encode(blob).decode("ascii")],
                "parameters": {**req, **meta},
                "info": json.dumps({"bridge": "comfyui", **meta, **run}, ensure_ascii=False),
            })
        except ComfyDown as e:
            self._fail(503, str(e))
        except ComfyError as e:
            self._fail(502, str(e))
        except ValueError as e:
            self._fail(400, str(e))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._fail(500, f"{type(e).__name__}: {e}")


def main() -> int:
    global COMFY, PORT
    parser = argparse.ArgumentParser(
        description=f"ComfyUI -> A1111 /sdapi/v1 兼容桥 v{__version__}"
    )
    parser.add_argument("--comfy", default=COMFY, help="ComfyUI 地址（默认 http://127.0.0.1:8188）")
    parser.add_argument("--port", type=int, default=PORT, help="本桥监听端口（默认 7860）")
    parser.add_argument("--host", default="127.0.0.1", help="本桥监听地址（默认 127.0.0.1）")
    parser.add_argument("--comfy-root", default="",
                        help="秋叶整合包根目录（含 python\\ 和 ComfyUI\\）；给了就会自动拉起 ComfyUI")
    parser.add_argument("--no-spawn", action="store_true", help="只转发，不自己拉起 ComfyUI")
    args = parser.parse_args()

    COMFY, PORT = args.comfy.rstrip("/"), args.port

    ok, detail = comfy_alive()
    if not ok and not args.no_spawn:
        root = args.comfy_root or guess_comfy_root()
        if root:
            log(f"没连上 ComfyUI，用它：{root}")
            ok = spawn_comfy(root)
        elif sys.stdin is not None and sys.stdin.isatty():
            print(f"\n没找到 ComfyUI（{COMFY}）。")
            print("把秋叶整合包的根目录拖进来（回车跳过）：", end=" ", flush=True)
            typed = sys.stdin.readline().strip().strip('"')
            if typed:
                ok = spawn_comfy(typed)
    if ok:
        log(f"ComfyUI 在：{COMFY}（{detail}）")
        try:
            log("checkpoint：", ", ".join(checkpoints()) or "（空）")
        except (ComfyDown, ComfyError) as e:
            log("读 checkpoint 失败：", str(e).splitlines()[0])
    else:
        log(f"ComfyUI 暂时连不上：{detail}")
        log("桥照样会开，只是画不了图；起来了再画就行。")

    server = ThreadingHTTPServer((args.host, PORT), Handler)
    log(f"A1111 兼容桥 v{__version__} 已开：http://{args.host}:{PORT}  ->  {COMFY}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("bye")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
