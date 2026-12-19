# -*- coding: utf-8 -*-
"""
ComfyUI 生图网关：把外部 App 的业务参数翻译成 ComfyUI /prompt 工作流并提交。
零第三方依赖，直接用秋叶整合包自带的 Python 运行。

启动：
  python gateway.py
可选环境变量：
  COMFY_BASE=http://127.0.0.1:8188   ComfyUI 地址
  GATEWAY_PORT=8189                  本网关端口
  COMFY_GATEWAY_KEY=your-token       设置后所有请求需带 X-API-Key 头
"""
import base64
import collections
import copy
import json
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import archs

COMFY_BASE = os.environ.get("COMFY_BASE", "http://127.0.0.1:8188").rstrip("/")
PORT = int(os.environ.get("GATEWAY_PORT", "8189"))
API_KEY = os.environ.get("COMFY_GATEWAY_KEY", "")
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(HERE, "workflow_api.json")
STATIC_DIR = os.path.join(HERE, "web")
CACHE_DIR = os.path.join(HERE, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)
CACHE_LIMIT = 500

# ---------------- 日志 ----------------
LOG_DIR = os.path.join(HERE, "logs")
LOG_FILE = os.path.join(LOG_DIR, "gateway.log")
LOG_MAX_BYTES = 2 * 1024 * 1024      # 单文件 2MB
LOG_BACKUPS = 3                      # 保留 3 份历史
LOG_RECENT_MAX = 500                 # 内存里保留最近 500 条，供诊断直接读

os.makedirs(LOG_DIR, exist_ok=True)

_LOG_LOCK = threading.Lock()
_RECENT = collections.deque(maxlen=LOG_RECENT_MAX)


def _rotate_log():
    """超过上限就滚一份，最多留 LOG_BACKUPS 份。"""
    try:
        if not os.path.exists(LOG_FILE) or os.path.getsize(LOG_FILE) < LOG_MAX_BYTES:
            return
        for i in range(LOG_BACKUPS - 1, 0, -1):
            src = "%s.%d" % (LOG_FILE, i)
            dst = "%s.%d" % (LOG_FILE, i + 1)
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(LOG_FILE, LOG_FILE + ".1")
    except OSError:
        pass


def log(level, tag, msg):
    """写一条日志：标准错误 + 内存环形缓冲 + 磁盘文件。"""
    now = time.time()
    line = "%s [%s] %-9s %s" % (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        level.upper(), tag, msg)
    entry = {"ts": now, "level": level.lower(), "tag": tag, "msg": str(msg)}
    with _LOG_LOCK:
        _RECENT.append(entry)
        try:
            _rotate_log()
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
    try:
        sys.stderr.write("[gateway] %s\n" % line)
        sys.stderr.flush()
    except Exception:
        pass


def recent_logs(limit=200, level=None):
    items = list(_RECENT)
    if level:
        items = [e for e in items if e["level"] == level]
    return items[-limit:]


def log_file_tail(lines=120):
    """磁盘日志尾部（含上一份），网关重启后仍能看到上次运行的记录。"""
    out = []
    for path in (LOG_FILE + ".1", LOG_FILE):
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                out.extend(f.read().splitlines())
        except OSError:
            continue
    return out[-lines:]


_LOG_LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[(\w+)\] (\S+)\s+(.*)$")


def log_entries_from_disk(limit=200):
    """把磁盘日志解析成与 _RECENT 同结构，用于重启后回看上一轮。"""
    entries = []
    for line in log_file_tail(limit):
        m = _LOG_LINE_RE.match(line)
        if not m:
            if line.strip():
                entries.append({"ts": 0, "level": "info", "tag": "raw", "msg": line})
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            ts = 0
        entries.append({"ts": ts, "level": m.group(2).lower(),
                        "tag": m.group(3), "msg": m.group(4)})
    return entries


def merged_logs(limit=200):
    """内存日志优先；不够长就补上磁盘里上一轮的尾部。"""
    mem = list(_RECENT)
    if len(mem) >= limit:
        return mem[-limit:]
    disk = log_entries_from_disk(limit)
    # 用消息内容做简单去重（同一条既在内存又在磁盘）
    seen = {(e["tag"], e["msg"]) for e in mem}
    extra = [e for e in disk if (e["tag"], e["msg"]) not in seen]
    merged = extra + mem
    # 按时间排一遍，避免"上一轮"和"这一轮"交错
    merged.sort(key=lambda e: e["ts"] or 0)
    return merged[-limit:]


# 业务参数 -> (工作流节点 ID, 字段名)
NODE_MAP = {
    "prompt":          ("1", "text"),
    "negative_prompt": ("2", "text"),
    "seed":            ("3", "seed"),
    "steps":           ("3", "steps"),
    "cfg":             ("3", "cfg"),
    "sampler":         ("3", "sampler_name"),
    "scheduler":       ("3", "scheduler"),
    "width":           ("5", "width"),
    "height":          ("5", "height"),
    "batch_size":      ("5", "batch_size"),
    "ckpt":            ("4", "ckpt_name"),
    "filename_prefix": ("7", "filename_prefix"),
}


def _request(path, method="GET", payload=None, timeout=20, raw=False):
    url = COMFY_BASE + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if raw:
                return body, r.headers.get("Content-Type", "application/octet-stream")
            return json.loads(body.decode("utf-8")) if body else {}
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            detail = json.loads(body.decode("utf-8"))
        except Exception:
            detail = {"error": body.decode("utf-8", "replace")[:500]}
        raise RuntimeError("ComfyUI HTTP %s: %s" % (e.code, json.dumps(detail, ensure_ascii=False)))


def interrupt():
    """中断 ComfyUI 当前正在执行的任务。

    ComfyDream 取消链路（App 取消 / SSE 断开 / /stop / sdapi interrupt）统一
    走这里。历史上 ld_bridge 多处调用 GW.interrupt() 但本模块从未定义它，
    导致 AttributeError 被 except 吞掉、ComfyUI 实际从未中断，表现为
    「手机取消后生图仍继续跑完/卡住，最后因检测不到输出端而失败」。
    """
    try:
        _request("/interrupt", "POST", {}, timeout=10)
        return True
    except Exception as e:
        log("warn", "cancel", "interrupt ComfyUI 失败: %s" % e)
        return False


def upload_image(name, data, timeout=60):
    """把图片塞进 ComfyUI 的 input 目录，返回可给 LoadImage 用的名字。"""
    boundary = "----comfygw" + uuid.uuid4().hex
    parts = []
    parts.append(("--%s\r\n" % boundary).encode())
    parts.append(('Content-Disposition: form-data; name="image"; filename="%s"\r\n' % name).encode("utf-8"))
    parts.append(b"Content-Type: application/octet-stream\r\n\r\n")
    parts.append(data)
    parts.append(b"\r\n")
    parts.append(("--%s\r\n" % boundary).encode())
    parts.append(b'Content-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n')
    parts.append(("--%s--\r\n" % boundary).encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        COMFY_BASE + "/upload/image", data=body, method="POST",
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        info = json.loads(r.read().decode("utf-8") or "{}")
    saved = info.get("name") or name
    sub = info.get("subfolder") or ""
    return (sub + "/" + saved) if sub else saved


def fetch_output_image(name):
    """从 ComfyUI 的 output 目录取一张成品图的原始字节。"""
    query = urllib.parse.urlencode({"filename": os.path.basename(name), "subfolder": "", "type": "output"})
    return _request("/view?" + query, timeout=60, raw=True)[0]


def load_template():
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------ 模型清单
# 缓存有效期：平稳时 30 秒刷新一次；ComfyUI 暂时拉不到时回退到旧缓存
# （stale-while-error），避免 App 因目录构建失败而判定"无法连接"。
_REGISTRY = {"ts": 0.0, "data": None}
_REGISTRY_LOCK = threading.Lock()
_REGISTRY_TTL = 30.0


def _node_options(node, field):
    info = _request("/object_info/" + node, timeout=8)
    spec = ((info.get(node) or {}).get("input") or {}).get("required", {}).get(field)
    if not isinstance(spec, list) or not spec:
        return []
    head = spec[0]
    if isinstance(head, list):
        return list(head)
    if head == "COMBO":
        return list((spec[1] or {}).get("options") or [])
    return []


def get_registry(force=False, cache_only=False):
    """读取 ComfyUI 的模型清单，附上每个架构的默认组件与可用性。

    ComfyUI 冷启动/忙碌导致 object_info 拉取失败时，回退到上一次成功的
    缓存（哪怕已过期），保证 /models 仍能返回 200 而不是 500。

    cache_only=True 时只返回已有缓存（无缓存返回 None），绝不发起
    object_info 刷新 —— 供 /info 探活、/generate 提交流等延迟敏感路径
    使用，避免 ComfyUI 忙时串行 object_info 请求把接口卡住几十秒。
    """
    now = time.time()
    with _REGISTRY_LOCK:
        cached = _REGISTRY["data"]
        if cache_only:
            return cached
        if not force and cached and now - _REGISTRY["ts"] < _REGISTRY_TTL:
            return cached

    try:
        data = _build_registry()
    except Exception as e:
        if cached:
            log("warn", "ld", "模型清单刷新失败，使用缓存: %s" % e)
            return cached
        log("error", "ld", "模型清单首次构建失败: %s" % e)
        raise

    with _REGISTRY_LOCK:
        _REGISTRY["data"] = data
        _REGISTRY["ts"] = now
    return data


def _build_registry():
    """实际向 ComfyUI 拉取并组装模型清单（失败时由 get_registry 兜底）。"""
    checkpoints = _node_options("CheckpointLoaderSimple", "ckpt_name")
    dit_models = _node_options("UNETLoader", "unet_name")
    vaes = _node_options("VAELoader", "vae_name")
    text_encoders = _node_options("CLIPLoader", "clip_name")
    loras = _node_options("LoraLoader", "lora_name")
    upscalers = _node_options("UpscaleModelLoader", "model_name")
    samplers = _node_options("KSampler", "sampler_name")
    schedulers = _node_options("KSampler", "scheduler")

    models = []
    for name in checkpoints:
        models.append({"name": name, "kind": "checkpoint", "arch": archs.guess_arch(name, "checkpoint")})
    for name in dit_models:
        models.append({"name": name, "kind": "dit", "arch": archs.guess_arch(name, "dit")})

    arch_info = {}
    for key, spec in archs.ARCHS.items():
        item = {
            "label": spec["label"],
            "kind": spec["kind"],
            "steps": spec["steps"],
            "cfg": spec["cfg"],
            "cfg_max": spec["cfg_max"],
            "sampler": spec["sampler"],
            "scheduler": spec["scheduler"],
            "size_step": spec["size_step"],
            "size_max": int(spec.get("size_max") or 16384),
            "sizes": spec["sizes"],
            "default_size": spec.get("default_size") or list(spec["sizes"][0])[:2],
            "negative": spec.get("negative", ""),
            "lora_model_only": bool(spec.get("lora_model_only", True)),
        }
        if spec["kind"] == "checkpoint":
            item["available"] = bool(checkpoints)
            item["needs"] = {"model": bool(checkpoints)}
        else:
            vae = archs.pick_file(spec.get("vae_candidates"), vaes)
            te = archs.pick_file(spec.get("clip_candidates"), text_encoders)
            item["vae"] = vae
            item["text_encoder"] = te
            item["needs"] = {"model": bool(dit_models), "vae": bool(vae), "text_encoder": bool(te)}
            item["available"] = bool(vae and te and dit_models)
            item["shift"] = ((spec.get("sampling") or {}).get("inputs") or {}).get("shift")
            auto = archs.pick_auto_lora(spec, loras)
            if auto:
                item["auto_lora"] = auto
        arch_info[key] = item

    data = {
        "ok": True,
        "models": models,
        "checkpoints": checkpoints,
        "diffusion_models": dit_models,
        "vae": vaes,
        "text_encoders": text_encoders,
        "loras": loras,
        "upscalers": upscalers,
        "upscale_methods": ["lanczos", "bicubic", "bilinear", "area", "nearest-exact"],
        "samplers": samplers,
        "schedulers": schedulers,
        "archs": arch_info,
    }
    return data


def build_from_arch(body, registry):
    """按架构拼工作流，返回 (workflow, meta, 关键参数)。"""
    model = body.get("model") or body.get("ckpt") or body.get("dit") or body.get("diffusion_model") or ""
    if not isinstance(model, str) or not model.strip():
        raise ValueError("缺少模型名：请传 model（checkpoint 或 diffusion_models 里的文件名）")
    model = model.strip()

    if model in registry["diffusion_models"]:
        kind = "dit"
    elif model in registry["checkpoints"]:
        kind = "checkpoint"
    else:
        raise ValueError("ComfyUI 里找不到模型 %s，可用: %s" % (
            model, ", ".join((registry["checkpoints"] + registry["diffusion_models"])[:12])))

    arch_key = body.get("arch") or archs.guess_arch(model, kind)
    if arch_key not in archs.ARCHS:
        raise ValueError("未知架构 %s，可选: %s" % (arch_key, ", ".join(archs.ARCHS)))
    spec = archs.ARCHS[arch_key]
    info = registry["archs"][arch_key]
    if spec["kind"] != kind:
        raise ValueError("模型 %s 是 %s，但架构 %s 需要 %s" % (
            model, "checkpoint" if kind == "checkpoint" else "扩散模型",
            arch_key, "checkpoint" if spec["kind"] == "checkpoint" else "扩散模型"))

    size_max = int(spec.get("size_max") or 16384)
    def_dw, def_dh = spec.get("default_size") or (spec["sizes"][0][0], spec["sizes"][0][1])
    want_w = clamp_int(body.get("width"), 64, 16384, def_dw)
    want_h = clamp_int(body.get("height"), 64, 16384, def_dh)
    # 不再按架构压上限，只做 8/16 对齐；16K 是防止离谱输入的兜底
    width = archs.snap_size(min(want_w, size_max), spec["size_step"])
    height = archs.snap_size(min(want_h, size_max), spec["size_step"])
    size_note = None
    if want_w > size_max or want_h > size_max:
        size_note = "超出 %dpx，已按 %d×%d 生成" % (size_max, width, height)

    seed = body.get("seed")
    try:
        seed = int(seed) if seed is not None else 0
    except (TypeError, ValueError):
        seed = 0
    if seed <= 0:
        seed = random.randint(1, 2 ** 31 - 1)

    steps = clamp_int(body.get("steps"), 1, 150, spec["steps"])
    cfg = clamp_float(body.get("cfg"), 0.0, 30.0, spec["cfg"])
    sampler = body.get("sampler") or spec["sampler"]
    scheduler = body.get("scheduler") or spec["scheduler"]

    vae = body.get("vae") or None
    text_encoder = body.get("text_encoder") or body.get("clip") or None
    if spec["kind"] == "checkpoint":
        # Checkpoint (SD1.5 / SDXL) embeds its own VAE. A global VAE picked for
        # a DiT model (e.g. qwen_image_vae) has a different latent channel count
        # and makes VAEDecode crash with "tuple index out of range". Ignore any
        # externally supplied VAE for checkpoints unless it is explicitly a
        # known SD-family VAE.
        if vae:
            vae_l = vae.lower()
            sd_family = ("vae" in vae_l and not any(
                tag in vae_l for tag in ("qwen", "flux", "anima", "moss", "pixel_space")
            ))
            if not sd_family:
                vae = None
        text_encoder = None  # checkpoint carries its own CLIP
    if spec["kind"] == "dit":
        vae = vae or info.get("vae")
        text_encoder = text_encoder or info.get("text_encoder")
        if not vae:
            raise ValueError("架构 %s 找不到可用的 VAE，请显式传 vae（可用: %s）" % (
                arch_key, ", ".join(registry["vae"])))
        if not text_encoder:
            raise ValueError("架构 %s 找不到可用的文本编码器，请显式传 text_encoder（可用: %s）" % (
                arch_key, ", ".join(registry["text_encoders"])))

    if "negative_prompt" in body:
        negative = body.get("negative_prompt") or ""
    else:
        negative = spec.get("negative", "")

    init_image = None
    raw_b64 = body.get("init_image") or body.get("image_base64")
    if raw_b64:
        try:
            if isinstance(raw_b64, str) and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            data = base64.b64decode(raw_b64)
            init_image = upload_image("_init_%s.png" % uuid.uuid4().hex[:8], data)
        except Exception as e:
            raise ValueError("参考图解码/上传失败: %s" % e)

    wf, meta = archs.build_graph(
        arch_key, model,
        body.get("prompt") or body.get("positive") or "",
        negative, seed, steps, cfg, sampler, scheduler,
        width, height,
        batch_size=clamp_int(body.get("batch_size"), 1, 4, 1),
        filename_prefix=body.get("filename_prefix", "api_generate"),
        vae=vae, text_encoder=text_encoder,
        clip_type=body.get("clip_type"), shift=body.get("shift"),
        loras=body.get("loras"),
        lora_model_only=body.get("lora_model_only"),
        available_loras=registry["loras"],
        use_auto_lora=body.get("use_default_lora", True) is not False,
        init_image=init_image, denoise=body.get("denoise"),
    )
    params = {
        "width": width, "height": height, "steps": steps, "cfg": cfg, "seed": seed,
        "sampler": sampler, "scheduler": scheduler,
    }
    if init_image:
        # Qwen-Image 等走 edit 工作流时 build_graph 已把 meta["mode"] 置为
        # "edit"，这里不要覆盖；其余架构仍是普通 img2img。
        if meta.get("mode") != "edit":
            meta["mode"] = "img2img"
        meta["denoise"] = float(body.get("denoise") if body.get("denoise") is not None else 0.6)
    else:
        meta["mode"] = "txt2img"
    if size_note:
        params["note"] = size_note
    return wf, meta, params


def build_workflow(params):
    wf = copy.deepcopy(params.get("workflow") or load_template())
    mapping = params.get("node_map") or NODE_MAP
    for key, (node_id, field) in mapping.items():
        if key in params and params[key] is not None:
            node = wf.get(node_id)
            if node and field in node.get("inputs", {}):
                node["inputs"][field] = params[key]
            elif params.get("strict_map", False):
                raise ValueError("工作流中找不到节点 %s 的字段 %s" % (node_id, field))
    return wf


def inject_loras(wf, loras, mapping, model_only=False):
    """把 LoRA 节点串进 Checkpoint -> KSampler 的 MODEL/CLIP 链路。"""
    if not loras:
        return wf
    if isinstance(loras, (str, dict)):
        loras = [loras]
    sampler_id = mapping.get("seed", mapping.get("steps", ("3", "seed")))[0]
    pos_id = mapping.get("prompt", ("1", "text"))[0]
    neg_id = mapping.get("negative_prompt", ("2", "text"))[0]
    sampler = wf.get(sampler_id)
    positive = wf.get(pos_id)
    if not sampler or "model" not in sampler.get("inputs", {}):
        raise ValueError("工作流中找不到采样器的 model 输入，无法注入 LoRA")
    if not positive or "clip" not in positive.get("inputs", {}):
        raise ValueError("工作流中找不到提示词节点的 clip 输入，无法注入 LoRA")

    model_ref = sampler["inputs"]["model"]
    clip_ref = positive["inputs"]["clip"]
    next_id = 1
    for key in wf:
        if str(key).isdigit():
            next_id = max(next_id, int(key) + 1)

    for item in loras:
        if isinstance(item, str):
            item = {"name": item}
        name = item.get("name") or item.get("lora_name")
        if not name:
            continue
        node_id = str(next_id)
        next_id += 1
        inputs = {
            "model": model_ref,
            "lora_name": name,
            "strength_model": clamp_float(item.get("strength_model", 1.0), -100.0, 100.0, 1.0),
        }
        if not model_only:
            inputs["clip"] = clip_ref
            inputs["strength_clip"] = clamp_float(item.get("strength_clip", 1.0), -100.0, 100.0, 1.0)
        wf[node_id] = {
            "inputs": inputs,
            "class_type": "LoraLoaderModelOnly" if model_only else "LoraLoader",
            "_meta": {"title": "LoRA"},
        }
        model_ref = [node_id, 0]
        if not model_only:
            clip_ref = [node_id, 1]

    sampler["inputs"]["model"] = model_ref
    if not model_only:
        positive["inputs"]["clip"] = clip_ref
        negative = wf.get(neg_id)
        if negative and "clip" in negative.get("inputs", {}):
            negative["inputs"]["clip"] = clip_ref
    return wf


def submit_workflow(wf, client_id):
    res = _request("/prompt", "POST", {"prompt": wf, "client_id": client_id}, timeout=30)
    errors = res.get("node_errors") or {}
    if errors:
        raise ValueError("ComfyUI 节点校验失败: " + json.dumps(errors, ensure_ascii=False)[:1200])
    pid = res.get("prompt_id")
    if not pid:
        raise RuntimeError("ComfyUI 未返回 prompt_id: " + json.dumps(res, ensure_ascii=False)[:500])
    remember_workflow(pid, wf)
    set_progress(pid, stage="queued", pct=0, done=False, label="排队中")
    return pid


def collect_images(entry):
    images = []
    for node_out in (entry.get("outputs") or {}).values():
        for img in node_out.get("images", []) or []:
            images.append({
                "filename": img.get("filename"),
                "subfolder": img.get("subfolder", ""),
                "type": img.get("type", "output"),
            })
    return images


def read_history(pid):
    hist = _request("/history/" + urllib.parse.quote(pid), timeout=15)
    entry = hist.get(pid)
    if entry is None and len(hist) == 1:
        entry = next(iter(hist.values()))
    return entry


def wait_job(pid, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            entry = read_history(pid)
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    return "error", [], status
                if status.get("completed") or status.get("status_str") == "success":
                    return "success", collect_images(entry), status
                images = collect_images(entry)
                if images:
                    return "success", images, status
        except Exception:
            pass
        time.sleep(0.5)
    return "timeout", [], {}


def sign(url):
    """给图片 URL 附上 k 参数，<img> 标签发不了自定义头。"""
    if not API_KEY:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + "k=" + urllib.parse.quote(API_KEY)


def image_url(handler, img):
    query = urllib.parse.urlencode({
        "filename": img.get("filename", ""),
        "subfolder": img.get("subfolder", ""),
        "type": img.get("type", "output"),
    })
    host = handler.headers.get("Host", "127.0.0.1:%d" % PORT)
    return sign("http://%s/image?%s" % (host, query))


def png_to_jpeg(raw, quality=86):
    """把 ComfyUI 的 PNG 转成 JPEG，远端网络下体积能小一个数量级。"""
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(raw)) as im:
        buf = BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def cache_url(handler, img):
    name = urllib.parse.quote(img.get("filename", ""))
    host = handler.headers.get("Host", "127.0.0.1:%d" % PORT)
    return sign("http://%s/cache/%s" % (host, name))


def extract_prompt(entry):
    data = entry.get("prompt") or []
    wf = data[2] if len(data) > 2 and isinstance(data[2], dict) else {}
    best = ""
    for node in wf.values():
        if isinstance(node, dict) and node.get("class_type") == "CLIPTextEncode":
            text = ((node.get("inputs") or {}).get("text") or "").strip()
            if len(text) > len(best):
                best = text
    return best


def gallery(limit=40):
    """列出最近的成品图（含提示词与是否已进缓存池）。"""
    try:
        hist = _request("/history?max_items=%d" % max(1, min(limit, 100)), timeout=30)
    except Exception:
        return []
    items = []
    for entry in hist.values():
        ts = 0
        for msg in ((entry.get("status") or {}).get("messages") or []):
            if isinstance(msg, list) and len(msg) > 1 and isinstance(msg[1], dict):
                ts = ts or int(msg[1].get("timestamp") or 0)
        prompt = extract_prompt(entry)
        for img in collect_images(entry):
            if img.get("type") != "output":
                continue
            name = img.get("filename") or ""
            if not name:
                continue
            items.append({
                "name": name,
                "ts": ts,
                "prompt": prompt,
                "cached": os.path.exists(cache_path(name, "webp", 92)) or os.path.exists(cache_path(name, "jpeg", 86)),
            })
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items[:limit]


def encode_image(raw, fmt="webp", quality=92):
    """PNG 转 WebP/JPEG。WebP q90 体积比 JPEG q86 还小，观感却接近原图。"""
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(raw)) as im:
        rgb = im.convert("RGB")
        buf = BytesIO()
        if fmt == "webp":
            rgb.save(buf, format="WEBP", quality=quality, method=6)
        elif fmt == "png":
            rgb.save(buf, format="PNG", optimize=True)
        else:
            rgb.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def cache_path(name, fmt="webp", quality=92):
    safe = os.path.basename(name)
    stem = os.path.splitext(safe)[0]
    if fmt == "webp":
        return os.path.join(CACHE_DIR, "%s_q%d.webp" % (stem, quality))
    return os.path.join(CACHE_DIR, stem + ".jpg")


def ensure_cached(name, fmt="webp", quality=92):
    """把图按指定编码放进缓存池，返回本地路径。"""
    safe = os.path.basename(name)
    out = cache_path(safe, fmt, quality)
    if os.path.exists(out):
        return out
    query = urllib.parse.urlencode({"filename": safe, "subfolder": "", "type": "output"})
    body, _ = _request("/view?" + query, timeout=30, raw=True)
    if body[:4] == b"\x89PNG" and fmt != "png":
        body = encode_image(body, fmt, quality)
    tmp = out + ".tmp"
    with open(tmp, "wb") as f:
        f.write(body)
    os.replace(tmp, out)
    evict_cache()
    return out


THUMB_DIR = os.path.join(CACHE_DIR, "thumbs")


def thumb_path(name, width=384, fmt="webp", quality=80):
    stem = os.path.splitext(os.path.basename(name))[0]
    return os.path.join(THUMB_DIR, "%s_%d_q%d.%s" % (stem, width, quality, fmt))


def ensure_thumb(name, width=384, fmt="webp", quality=80):
    os.makedirs(THUMB_DIR, exist_ok=True)
    out = thumb_path(name, width, fmt, quality)
    if os.path.exists(out):
        return out
    src = cache_path(name, "png")
    if not os.path.exists(src):
        src = ensure_cached(name, "webp", 92)
    from PIL import Image

    with Image.open(src) as im:
        im = im.convert("RGB")
        im.thumbnail((width, width), Image.LANCZOS)
        buf = tmp = out + ".tmp"
        if fmt == "webp":
            im.save(buf, format="WEBP", quality=quality, method=6)
        else:
            im.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
    os.replace(tmp, out)
    return out


TAILSCALE_EXE = r"C:\Program Files\Tailscale\tailscale.exe"
_TS_CACHE = {"ts": 0.0, "raw": None, "peers": {}}


def tailscale_json(timeout=5):
    """只调一次 CLI，自己和对端共用同一份结果（异常状态下 CLI 会阻塞，必须缓存）。"""
    now = time.time()
    if _TS_CACHE["raw"] is not None and now - _TS_CACHE["ts"] < 15:
        return _TS_CACHE["raw"]
    info = {}
    if os.path.exists(TAILSCALE_EXE):
        try:
            out = subprocess.run([TAILSCALE_EXE, "status", "--json"],
                                 capture_output=True, text=True, timeout=timeout)
            info = json.loads(out.stdout or "{}")
        except subprocess.TimeoutExpired:
            info = {"BackendState": "Timeout"}
            log("warn", "tailscale", "status 命令 %ds 超时，Tailscale 可能卡住了" % timeout)
        except Exception as e:
            info = {"BackendState": "Error"}
            log("warn", "tailscale", "状态读取失败: %s" % type(e).__name__)
    _TS_CACHE["ts"] = now
    _TS_CACHE["raw"] = info
    _TS_CACHE["peers"] = {}
    return info


def tailscale_peers():
    """读取 tailscale 对端状态，判断到客户端是直连还是走中继。"""
    now = time.time()
    if _TS_CACHE["peers"] and now - _TS_CACHE["ts"] < 15:
        return _TS_CACHE["peers"]
    data = {}
    info = tailscale_json()
    if info:
        try:
            for peer in (info.get("Peer") or {}).values():
                entry = {
                    "host": peer.get("HostName") or "",
                    "relay": peer.get("Relay") or "",
                    "direct": bool(peer.get("CurAddr")),
                    "online": bool(peer.get("Online")),
                }
                for ip in peer.get("TailscaleIPs") or []:
                    data[ip] = entry
        except Exception as e:
            log("warn", "tailscale", "对端解析失败: %s" % type(e).__name__)
    _TS_CACHE["peers"] = data
    return data


def local_ipv4():
    """本机的局域网 IPv4（用于客户端自动填地址）。"""
    import socket as _socket

    ips = []
    try:
        s_ = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        try:
            s_.connect(("8.8.8.8", 80))
            ips.append(s_.getsockname()[0])
        finally:
            s_.close()
    except Exception:
        pass
    try:
        for info in _socket.getaddrinfo(_socket.gethostname(), None, _socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return [ip for ip in ips if _is_private(ip)]


def _is_private(ip):
    if ip.startswith("10.") or ip.startswith("192.168."):
        return True
    parts = ip.split(".")
    if len(parts) == 4 and parts[0] == "172":
        try:
            return 16 <= int(parts[1]) <= 31
        except ValueError:
            return False
    return False


def tailscale_self():
    """本机在 Tailscale 里的地址、域名与后端状态。"""
    info = {"ipv4": "", "dns": "", "state": ""}
    data = tailscale_json()
    if not data:
        return info
    info["state"] = data.get("BackendState") or ""
    me = data.get("Self") or {}
    for ip in me.get("TailscaleIPs") or []:
        if ":" not in ip:
            info["ipv4"] = ip
            break
    info["dns"] = (me.get("DNSName") or "").rstrip(".")
    return info


TS_STATE_TEXT = {
    "NoState": "服务刚启动，还没连上",
    "NeedsLogin": "未登录，需要授权",
    "Starting": "正在连接",
    "Stopped": "已被手动关闭",
    "Running": "运行中",
}


def link_info(client_ip):
    """返回客户端到本机的链路性质：lan / tailscale-direct / tailscale-relay。"""
    info = {"client_ip": client_ip, "tailscale": False,
            "direct": False, "relay": "", "host": "", "path": "lan"}
    if not client_ip.startswith("100.") and not client_ip.startswith("fd7a:"):
        return info
    info["tailscale"] = True
    if client_ip in (tailscale_self().get("ipv4") or ""):
        info["path"] = "local"
        info["host"] = "本机"
        return info
    peer = tailscale_peers().get(client_ip)
    if peer:
        info.update({"host": peer["host"], "relay": peer["relay"],
                     "direct": peer["direct"], "online": peer["online"]})
        info["path"] = "tailscale-direct" if peer["direct"] else "tailscale-relay"
    else:
        info["path"] = "tailscale"
    return info


def evict_cache():
    try:
        files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR) if f.endswith(".jpg")]
    except OSError:
        return
    if len(files) <= CACHE_LIMIT:
        return
    files.sort(key=lambda p: os.path.getmtime(p))
    for path in files[: len(files) - CACHE_LIMIT]:
        try:
            os.remove(path)
        except OSError:
            pass


HISTORY_PATH = os.path.join(HERE, "history.json")
HISTORY_LOCK = threading.Lock()
HISTORY = []


def load_history():
    global HISTORY
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        HISTORY = data if isinstance(data, list) else []
    except Exception:
        HISTORY = []


def save_history_locked():
    try:
        tmp = HISTORY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(HISTORY[-800:], f, ensure_ascii=False)
        os.replace(tmp, HISTORY_PATH)
    except Exception as e:
        print("[gateway] 历史写入失败: %s" % e, flush=True)


def record_history(pid, body, solved, meta):
    """任务提交时落一条完整参数，后续不再依赖 ComfyUI 的历史。"""
    meta = meta or {}
    loras = []
    for item in meta.get("loras") or []:
        loras.append({
            "name": item.get("name"),
            "strength": item.get("strength"),
            "auto": bool(item.get("auto")),
        })
    rec = {
        "id": pid,
        "ts": int(time.time() * 1000),
        "prompt": body.get("prompt") or "",
        "negative": body.get("negative_prompt") or "",
        "model": body.get("model") or body.get("ckpt") or "",
        "arch": meta.get("arch") or body.get("arch") or "",
        "steps": solved.get("steps"),
        "cfg": solved.get("cfg"),
        "width": solved.get("width"),
        "height": solved.get("height"),
        "seed": solved.get("seed"),
        "sampler": solved.get("sampler"),
        "scheduler": solved.get("scheduler"),
        "vae": body.get("vae") or meta.get("vae"),
        "text_encoder": body.get("text_encoder") or meta.get("text_encoder"),
        "loras": loras,
        "images": [],
        "elapsed": None,
        "status": "running",
    }
    with HISTORY_LOCK:
        HISTORY.append(rec)
        save_history_locked()
    return rec


def finalize_history(pid, images=None, elapsed=None, status="success"):
    with HISTORY_LOCK:
        for rec in reversed(HISTORY):
            if rec.get("id") == pid:
                if images:
                    rec["images"] = images
                if elapsed is not None:
                    rec["elapsed"] = round(float(elapsed), 2)
                elif status == "success" and rec.get("ts") and rec.get("elapsed") is None:
                    rec["elapsed"] = round(time.time() - rec["ts"] / 1000.0, 2)
                rec["status"] = status
                save_history_locked()
                return rec
    return None


def backfill_from_comfy(limit=150):
    """首次启动时把 ComfyUI 已有历史反查进本地库，老图也能在“历史”里看到。"""
    if HISTORY:
        return 0
    try:
        hist = _request("/history?max_items=%d" % limit, timeout=30)
    except Exception as e:
        print("[gateway] 历史回填失败: %s" % e, flush=True)
        return 0
    recs = []
    for pid, entry in hist.items():
        data = entry.get("prompt") or []
        wf = data[2] if len(data) > 2 and isinstance(data[2], dict) else {}
        status = entry.get("status") or {}
        ts = 0
        for msg in status.get("messages") or []:
            if isinstance(msg, list) and len(msg) > 1 and isinstance(msg[1], dict):
                ts = ts or int(msg[1].get("timestamp") or 0)
        names = [i.get("filename") for i in collect_images(entry) if i.get("type") == "output"]
        if not names:
            continue
        ks, latent, model = {}, {}, ""
        texts, loras = [], []
        for nid in sorted(wf, key=lambda x: (len(x), x)):
            node = wf[nid]
            cls = node.get("class_type")
            inp = node.get("inputs") or {}
            if cls == "KSampler":
                ks = inp
            elif cls in ("EmptyLatentImage", "EmptyFlux2LatentImage", "EmptySD3LatentImage"):
                latent = inp
            elif cls == "CheckpointLoaderSimple":
                model = inp.get("ckpt_name") or model
            elif cls == "UNETLoader":
                model = inp.get("unet_name") or model
            elif cls == "CLIPTextEncode":
                texts.append((inp.get("text") or "").strip())
            elif cls in ("LoraLoader", "LoraLoaderModelOnly"):
                loras.append({"name": inp.get("lora_name"),
                              "strength": inp.get("strength_model"), "auto": False})
        recs.append({
            "id": pid,
            "ts": ts or int(time.time() * 1000),
            "prompt": texts[0] if texts else "",
            "negative": texts[1] if len(texts) > 1 else "",
            "model": model,
            "arch": archs.guess_arch(model, "checkpoint" if "sd" in model.lower() else "dit") if model else "",
            "steps": ks.get("steps"),
            "cfg": ks.get("cfg"),
            "width": latent.get("width"),
            "height": latent.get("height"),
            "seed": ks.get("seed"),
            "sampler": ks.get("sampler_name"),
            "scheduler": ks.get("scheduler"),
            "vae": None,
            "text_encoder": None,
            "loras": [l for l in loras if l.get("name")],
            "images": names,
            "elapsed": None,
            "status": "success",
        })
    if not recs:
        return 0
    recs.sort(key=lambda r: r["ts"])
    with HISTORY_LOCK:
        HISTORY.extend(recs)
        save_history_locked()
    return len(recs)


def clamp_int(value, low, high, default):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))


def clamp_float(value, low, high, default):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))


GATEWAY_VERSION = "1.21.0"

# ComfyUI 只把 execution_* / progress 事件推给「提交任务时用的那个 client_id」，
# 所以提交与 WebSocket 监听必须共用同一个固定 id。
GATEWAY_CLIENT_ID = "gw-" + uuid.uuid4().hex[:10]

# ---------------------------------------------------------------- 生成进度
PROGRESS = {}
PROGRESS_LOCK = threading.Lock()
WF_CACHE = {}
WF_LOCK = threading.Lock()

NODE_LABELS = {
    "CheckpointLoaderSimple": "加载模型",
    "UNETLoader": "加载模型",
    "CLIPLoader": "加载文本编码器",
    "DualCLIPLoader": "加载文本编码器",
    "VAELoader": "加载 VAE",
    "LoraLoader": "应用 LoRA",
    "LoraLoaderModelOnly": "应用 LoRA",
    "ModelSamplingSD3": "调整采样",
    "ModelSamplingAuraFlow": "调整采样",
    "CLIPTextEncode": "解析提示词",
    "EmptyLatentImage": "创建画布",
    "EmptyFlux2LatentImage": "创建画布",
    "EmptySD3LatentImage": "创建画布",
    "KSampler": "采样",
    "VAEDecode": "解码图像",
    "SaveImage": "保存图像",
    "PreviewImage": "保存图像",
}


def remember_workflow(pid, wf):
    """缓存提交的工作流，用于把节点 id 翻译成中文阶段名。"""
    with WF_LOCK:
        WF_CACHE[pid] = wf
        if len(WF_CACHE) > 300:
            for key in list(WF_CACHE)[:150]:
                WF_CACHE.pop(key, None)


def node_label(pid, node_id):
    with WF_LOCK:
        wf = WF_CACHE.get(pid) or {}
    cls = (wf.get(str(node_id)) or {}).get("class_type", "")
    return NODE_LABELS.get(cls, cls or "执行中")


def set_progress(pid, **fields):
    if not pid:
        return
    with PROGRESS_LOCK:
        cur = PROGRESS.setdefault(pid, {})
        cur.update(fields)
        cur["ts"] = time.time()
        if len(PROGRESS) > 500:
            stale = sorted(PROGRESS.items(), key=lambda kv: kv[1].get("ts", 0))[:250]
            for key, _ in stale:
                PROGRESS.pop(key, None)


def get_progress(pid):
    with PROGRESS_LOCK:
        return dict(PROGRESS.get(pid) or {})


class WSReader:
    """极简 WebSocket 客户端：只读服务端文本帧，够订阅 ComfyUI 进度用。"""

    def __init__(self, sock, initial=b""):
        self.sock = sock
        self.buf = initial

    def _need(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("连接被关闭")
            self.buf += chunk

    def read(self):
        while True:
            self._need(2)
            opcode = self.buf[0] & 0x0F
            masked = self.buf[1] & 0x80
            length = self.buf[1] & 0x7F
            idx = 2
            if length == 126:
                self._need(4)
                length = int.from_bytes(self.buf[2:4], "big")
                idx = 4
            elif length == 127:
                self._need(10)
                length = int.from_bytes(self.buf[2:10], "big")
                idx = 10
            mask = b""
            if masked:
                self._need(idx + 4)
                mask = self.buf[idx:idx + 4]
                idx += 4
            self._need(idx + length)
            payload = self.buf[idx:idx + length]
            self.buf = self.buf[idx + length:]
            if masked:
                payload = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
            if opcode == 8:
                raise ConnectionError("服务端关闭连接")
            if opcode == 9:
                self._pong(payload)
                continue
            if opcode == 1:
                return payload.decode("utf-8", "ignore")
            if opcode == 2:
                # ComfyUI 中间预览走二进制帧：4 字节大端 event(1=PREVIEW_IMAGE)
                # + 4 字节大端 type_num(1=JPEG) + JPEG 字节。只取 JPEG。
                if len(payload) >= 8 and int.from_bytes(payload[:4], "big") == 1:
                    if int.from_bytes(payload[4:8], "big") == 1:
                        return ("preview", bytes(payload[8:]))
                # 其它二进制帧忽略，继续读下一帧
                continue

    def _pong(self, payload):
        try:
            mask = os.urandom(4)
            body = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
            self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + body)
        except OSError:
            pass


def ws_open():
    import socket as _socket

    sock = _socket.create_connection(("127.0.0.1", 8188), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode()
    req = ("GET /ws?clientId=%s HTTP/1.1\r\n"
           "Host: 127.0.0.1:8188\r\n"
           "Upgrade: websocket\r\n"
           "Connection: Upgrade\r\n"
           "Sec-WebSocket-Key: %s\r\n"
           "Sec-WebSocket-Version: 13\r\n\r\n") % (GATEWAY_CLIENT_ID, key)
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("握手阶段连接关闭")
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    if b"101" not in head.split(b"\r\n")[0]:
        raise ConnectionError("握手失败: %r" % head[:120])
    sock.settimeout(None)
    return sock, rest


def handle_progress(msg):
    kind = msg.get("type")
    data = msg.get("data") or {}
    pid = data.get("prompt_id")
    if kind == "execution_start":
        set_progress(pid, stage="start", pct=1, done=False, label="准备中")
    elif kind == "execution_cached":
        set_progress(pid, stage="cache", pct=2)
    elif kind == "executing":
        node = data.get("node")
        if not node:
            if get_progress(pid).get("stage") != "canceled":
                set_progress(pid, stage="done", pct=100, done=True, label="完成")
        else:
            set_progress(pid, stage="exec", node=str(node), label=node_label(pid, node))
    elif kind == "progress":
        value = int(data.get("value") or 0)
        total = int(data.get("max") or 0)
        pct = 4 if not total else max(4, min(94, int(value * 90 / total) + 4))
        set_progress(pid, stage="sampling", node=str(data.get("node") or ""),
                     value=value, max=total, pct=pct, label="采样")
    elif kind == "executed":
        node = data.get("node")
        set_progress(pid, stage="exec", node=str(node), label=node_label(pid, node))
    elif kind == "execution_error":
        set_progress(pid, stage="error", done=True, pct=100,
                     error=(data.get("exception_message") or "执行出错")[:300])
    elif kind == "execution_interrupted":
        set_progress(pid, stage="canceled", done=True, pct=100, label="已取消")


def progress_listener():
    last_pid = [None]
    while True:
        try:
            sock, rest = ws_open()
            reader = WSReader(sock, rest)
            print("[gateway] 进度通道已连接 ComfyUI", flush=True)
            while True:
                msg = reader.read()
                if isinstance(msg, tuple) and msg[0] == "preview":
                    # 二进制预览帧不携带 prompt_id，挂到最近正在采样的任务上。
                    pid = last_pid[0]
                    if pid:
                        import base64 as _b64
                        jpeg_b64 = _b64.b64encode(msg[1]).decode("ascii")
                        set_progress(pid, preview=jpeg_b64, preview_format="jpeg")
                    continue
                obj = json.loads(msg)
                data = obj.get("data") or {}
                pid = data.get("prompt_id")
                if pid:
                    last_pid[0] = pid
                handle_progress(obj)
        except Exception as e:
            print("[gateway] 进度通道断开（%s），3 秒后重连" % e, flush=True)
            time.sleep(3)


# ---------------- ComfyUI 兼容中继（给酒馆等第三方客户端用） ----------------
PROXY_PORT = int(os.environ.get("COMFY_PROXY_PORT", "8190"))
PROXY_TOKEN = os.environ.get("COMFY_PROXY_TOKEN", "")


class ProxyHandler(BaseHTTPRequestHandler):
    """把请求原样转给 ComfyUI（8188），让只认 ComfyUI 接口的客户端也能用。

    它跟网关（8189）互不干扰：网关有自己的 /history 等路径，这里全是 ComfyUI 的。
    """
    protocol_version = "HTTP/1.1"
    server_version = "ComfyProxy/1.0"

    def log_message(self, fmt, *args):
        return

    def _deny(self):
        self.send_response(401)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        body = json.dumps({"error": "invalid or missing token"}).encode()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ok(self):
        if not PROXY_TOKEN:
            return True
        if self.headers.get("X-API-Key") == PROXY_TOKEN:
            return True
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return query.get("token", [""])[0] == PROXY_TOKEN

    def _forward(self, method):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            # 不代理 WebSocket：告诉客户端用不了，多数客户端会退回轮询
            self.send_response(501)
            self.send_header("Content-Length", "0")
            self.end_headers()
            log("warn", "proxy", "拒绝 WebSocket 升级 %s（客户端应改用轮询）" % self.path)
            return
        if not self._ok():
            log("warn", "proxy", "拒绝未授权 %s 来自 %s"
                % (self.path, self.client_address[0] if self.client_address else "-"))
            return self._deny()

        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length > 0 else None

        target = COMFY_BASE + self.path
        headers = {}
        for key in ("Content-Type", "Accept", "Authorization"):
            if self.headers.get(key):
                headers[key] = self.headers[key]

        log("info", "proxy", "%s %s%s" % (method, self.path, " (%d B)" % length if length else ""))
        req = urllib.request.Request(target, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
                ctype = r.headers.get("Content-Type", "application/octet-stream")
                code = r.status
        except urllib.error.HTTPError as e:
            data = e.read()
            ctype = e.headers.get("Content-Type", "application/json")
            code = e.code
        except Exception as e:
            log("error", "proxy", "%s 转发失败: %s" % (self.path, type(e).__name__))
            data = json.dumps({"error": "proxy failed: %s" % type(e).__name__}).encode()
            ctype = "application/json"
            code = 502

        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if data:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        self._forward("GET")

    def do_HEAD(self):
        self._forward("GET")

    def do_POST(self):
        self._forward("POST")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()


def start_proxy():
    server = ThreadingHTTPServer(("0.0.0.0", PROXY_PORT), ProxyHandler)
    log("info", "start", "ComfyUI 兼容中继已启动: http://0.0.0.0:%d -> %s%s"
        % (PROXY_PORT, COMFY_BASE, "（需 token）" if PROXY_TOKEN else "（无鉴权）"))
    server.serve_forever()


def _check(level, label, detail, action=""):
    return {"level": level, "label": label, "detail": detail, "action": action}


def run_diagnostics(client_ip, want_log=200):
    """把"连不上"拆成一组可读的检查项，最后给一句人话结论。"""
    import shutil

    checks = []
    facts = {}

    # 1. 网关自身
    checks.append(_check("ok", "网关服务", "运行中 · 端口 %d · 版本 %s" % (PORT, GATEWAY_VERSION)))

    # 2. ComfyUI 后端
    comfy_ok = False
    try:
        t0 = time.time()
        stats = _request("/system_stats", timeout=6)
        ms = int((time.time() - t0) * 1000)
        devices = stats.get("devices") or [{}]
        dev = devices[0]
        vram_total = float(dev.get("vram_total") or 0) / (1024 ** 3)
        vram_free = float(dev.get("vram_free") or 0) / (1024 ** 3)
        facts["comfy_ms"] = ms
        facts["gpu"] = dev.get("name") or "?"
        comfy_ok = True
        checks.append(_check(
            "ok", "ComfyUI 后端",
            "%s · 显存 %.1f/%.1f GB 可用 · 响应 %dms" % (facts["gpu"], vram_free, vram_total, ms),
            "" if vram_free > 0.5 else "显存偏紧，出图可能失败；先在绘世里关掉其它占用"))
    except Exception as e:
        checks.append(_check(
            "fail", "ComfyUI 后端", "连不上 %s（%s）" % (COMFY_BASE, type(e).__name__),
            "ComfyUI 没启动或端口变了。打开绘世启动器，确认它跑在 8188"))

    # 3. 队列
    if comfy_ok:
        try:
            q = _request("/queue", timeout=6)
            running = len(q.get("queue_running") or [])
            pending = len(q.get("queue_pending") or [])
            level = "warn" if pending > 5 else "ok"
            checks.append(_check(level, "生成队列", "运行中 %d · 排队 %d" % (running, pending),
                                 "队列积压，等前面的任务跑完" if level == "warn" else ""))
        except Exception:
            checks.append(_check("warn", "生成队列", "读取失败（不影响出图）"))

    # 4. 模型
    try:
        reg = get_registry()
        checks.append(_check(
            "ok" if reg.get("diffusion_models") or reg.get("checkpoints") else "fail",
            "模型清单",
            "%d ckpt · %d DiT · %d LoRA" % (
                len(reg.get("checkpoints") or []),
                len(reg.get("diffusion_models") or []),
                len(reg.get("loras") or [])),
            "" if reg.get("diffusion_models") or reg.get("checkpoints") else "models 目录为空，检查模型路径"))
    except Exception as e:
        checks.append(_check("warn", "模型清单", "读取失败：%s" % type(e).__name__))

    # 5. 请求来源与链路
    link = link_info(client_ip)
    path = link.get("path")
    if path == "local":
        checks.append(_check("ok", "当前链路", "本机 %s" % client_ip, ""))
    elif path == "lan":
        checks.append(_check("ok", "当前链路", "局域网 %s" % client_ip, ""))
    elif path == "tailscale-direct":
        checks.append(_check("ok", "当前链路", "Tailscale 直连 %s" % client_ip, ""))
    elif path == "tailscale-relay":
        checks.append(_check(
            "warn", "当前链路",
            "Tailscale 中继（%s）· 绕行导致慢/易断" % (link.get("relay") or "?"),
            "想变快需路由器开 UPnP 或打通 IPv6；临时可在同一 WiFi 下改用局域网地址"))
    else:
        checks.append(_check("warn", "当前链路", "非局域网、非 Tailscale（来源 %s）" % client_ip,
                             "确认手机连的是家里 WiFi 或 Tailscale 已开启"))

    # 6. Tailscale 状态
    if os.path.exists(TAILSCALE_EXE):
        try:
            self_info = tailscale_self()
            peers = list((tailscale_peers() or {}).values())
            online = [p for p in peers if p.get("online")]
            if self_info.get("ipv4"):
                detail = "本机 %s" % self_info["ipv4"]
                if online:
                    detail += " · 在线设备 %d" % len(online)
                level = "ok"
                action = ""
            else:
                state = self_info.get("state") or ""
                if state in ("", "NoState", "Starting"):
                    level, detail, action = ("warn", "正在启动/连接中",
                                             "等 10 秒再点一次；一直卡在这个状态就右键托盘图标 Quit，"
                                             "再从开始菜单重新打开 Tailscale（远程会一直连不上）")
                elif state == "NeedsLogin":
                    level, detail, action = ("fail", "未登录",
                                             "打开 Tailscale 托盘图标，点 Log in 授权")
                elif state == "Stopped":
                    level, detail, action = ("fail", "已被关闭",
                                             "托盘里点 Connect 重新开启")
                else:
                    level = "warn"
                    detail = state or "无地址"
                    action = "托盘里确认已连接"
            checks.append(_check(level, "Tailscale", detail, action))
        except Exception as e:
            checks.append(_check("warn", "Tailscale", "状态读取失败：%s" % type(e).__name__))
    else:
        checks.append(_check("ok", "Tailscale", "未安装（只用局域网时正常）"))

    # 6.5 ComfyUI 兼容中继（给酒馆用）
    checks.append(_check(
        "ok", "兼容中继",
        "端口 %d 已监听 · %s" % (PROXY_PORT, "需 token" if PROXY_TOKEN else "无鉴权"),
        "" if os.environ.get("COMFY_PROXY_TOKEN") else "只在局域网/Tailscale 内使用，别映射到公网"))

    # 6.8 Local Dream 桥接
    try:
        import ld_bridge
        ld_ok = True
        for port in (ld_bridge.CONTROL_PORT, ld_bridge.GENERATION_PORT):
            s = socket.socket()
            s.settimeout(1)
            try:
                s.connect(("127.0.0.1", port))
            except Exception:
                ld_ok = False
            finally:
                s.close()
        checks.append(_check(
            "ok" if ld_ok else "error", "Local Dream 桥接",
            "控制 %d · 生成 %d · %s" % (ld_bridge.CONTROL_PORT, ld_bridge.GENERATION_PORT,
                                     "正常" if ld_ok else "端口未监听"),
            "" if ld_ok else "重启网关（start-gateway.bat）"))
    except Exception:
        checks.append(_check("warn", "Local Dream 桥接", "未加载"))

    # 7. 鉴权
    if API_KEY:
        checks.append(_check("ok", "API Key", "已启用，请求需带 X-API-Key"))
    else:
        checks.append(_check("warn", "API Key", "未启用，任何能连上的人都能调用",
                             "设置环境变量 COMFY_GATEWAY_KEY 后重启网关"))

    # 8. 磁盘
    try:
        usage = shutil.disk_usage(HERE)
        free_gb = usage.free / (1024 ** 3)
        checks.append(_check("ok" if free_gb > 3 else "warn", "磁盘空间",
                             "%.1f GB 可用" % free_gb,
                             "" if free_gb > 3 else "空间不足会导致出图和缓存写入失败"))
    except Exception:
        pass

    # 9. 最近的错误（启动类的已经在上面「上次退出」里说过，不重复）
    errs = [e for e in recent_logs(400)
            if e["level"] in ("error", "warn")
            and e["tag"] not in ("start", "stop")
            and "-> 401" not in e["msg"]]
    if errs:
        last = errs[-1]
        checks.append(_check(
            "warn", "最近异常",
            "%s · %s" % (time.strftime("%H:%M:%S", time.localtime(last["ts"])), last["msg"][:120]),
            "详见下方日志"))
    else:
        checks.append(_check("ok", "最近异常", "本次运行以来没有错误记录"))

    # 10. 上一轮是怎么结束的
    if not LAST_EXIT["seen"]:
        checks.append(_check("ok", "上次退出", "首次运行，没有历史记录"))
    elif LAST_EXIT["abnormal"]:
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(LAST_EXIT["at"]))
        checks.append(_check(
            "warn", "上次退出",
            "%s 那次没有正常停止记录，进程被强制结束" % when,
            "网关一挂手机就连不上。常见原因：电脑关机/休眠、任务管理器结束、脚本窗口被关掉"))
    else:
        checks.append(_check("ok", "上次退出", "正常停止"))

    # ---- 结论 ----
    fails = [c for c in checks if c["level"] == "fail"]
    warns = [c for c in checks if c["level"] == "warn"]
    if fails:
        top = fails[0]
        verdict = {
            "level": "fail",
            "title": top["label"] + " 出问题了",
            "detail": top["detail"],
            "action": top["action"] or "按下面的检查项逐条排查",
        }
    elif warns:
        top = warns[0]
        verdict = {
            "level": "warn",
            "title": "能连上，但「%s」不理想" % top["label"],
            "detail": top["detail"],
            "action": top["action"] or "一般不影响出图",
        }
    else:
        verdict = {
            "level": "ok",
            "title": "一切正常",
            "detail": "网关、ComfyUI、链路都通，可以放心出图",
            "action": "",
        }
        if not comfy_ok:
            verdict = {"level": "fail", "title": "ComfyUI 没启动", "detail": "", "action": ""}

    return {
        "ok": True,
        "version": GATEWAY_VERSION,
        "time": time.time(),
        "client_ip": client_ip,
        "verdict": verdict,
        "checks": checks,
        "link": link,
        "log": merged_logs(want_log),
        "log_file": log_file_tail(60),
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # BaseHTTPRequestHandler 自己的访问日志太吵，统一走 log()
        return

    def _send(self, code, body, content_type="application/json; charset=utf-8", extra=None):
        t0 = getattr(self, "_t0", time.time())
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        if body:
            started = time.time()
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError) as e:
                # 浏览器预连接/取消请求都会走到这里，通常无害，别当故障报
                log("info", "send", "%s 客户端提前断开（%s，多半是页面切换或预连接，可忽略）"
                    % (getattr(self, "_path", "?"), type(e).__name__))
                raise
            except Exception as e:
                log("warn", "send", "%s 写入失败，响应 %d 字节: %s: %s"
                    % (getattr(self, "_path", "?"), len(body), type(e).__name__, e))
                raise
            finally:
                if len(body) > 80000:
                    log("info", "send", "%s 发出 %.0f KB，用时 %.2fs"
                        % (getattr(self, "_path", "?"), len(body) / 1024.0,
                           time.time() - started))
        # 静态资源和图片不逐条记录，避免刷屏
        if not getattr(self, "_quiet", False):
            level = "error" if code >= 500 else ("warn" if code >= 400 else "info")
            extra_ip = "  %s" % getattr(self, "_client", "-") if code >= 400 else ""
            log(level, "http", "%s %s -> %d  %dms%s"
                % (getattr(self, "command", "?"), getattr(self, "_path", "?"), code,
                   int((time.time() - t0) * 1000), extra_ip))

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _authorized(self):
        if not API_KEY:
            return True
        if self.headers.get("X-API-Key") == API_KEY:
            return True
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return query.get("k", [""])[0] == API_KEY
        except Exception:
            return False

    def _serve_static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        rel = urllib.parse.unquote(path).lstrip("/")
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not (full == STATIC_DIR or full.startswith(STATIC_DIR + os.sep)):
            return False
        if not os.path.isfile(full):
            return False
        ext = os.path.splitext(full)[1].lower()
        types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            return False
        cache = {"Cache-Control": "no-cache" if ext in (".html", ".json", ".js", ".css") else "public, max-age=600"}
        self._quiet = True
        self._send(200, body, types.get(ext, "application/octet-stream"), cache)
        return True

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        self._t0 = time.time()
        self._path = parsed.path
        self._client = self.client_address[0] if self.client_address else "-"
        self._quiet = parsed.path.startswith("/cache/") or parsed.path.startswith("/thumb/") \
            or parsed.path.startswith("/original/") or parsed.path.startswith("/image")
        is_api = (parsed.path in ("/health", "/models", "/api/models", "/loras", "/queue",
                                 "/image", "/gallery", "/link", "/history", "/diagnose")
                  or parsed.path.startswith("/job/")
                  or parsed.path.startswith("/progress/")
                  or parsed.path.startswith("/cache/")
                  or parsed.path.startswith("/thumb/")
                  or parsed.path.startswith("/original/"))
        if not is_api and self._serve_static(parsed.path):
            return
        if not self._authorized():
            log("warn", "auth", "拒绝未授权请求 %s 来自 %s" % (parsed.path, self._client))
            return self._json(401, {"ok": False, "error": "invalid or missing X-API-Key"})
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/diagnose":
                want = clamp_int(query.get("log", ["200"])[0], 10, 500, 200)
                return self._json(200, run_diagnostics(self._client, want))
            if path == "/health":
                return self._json(200, {"ok": True, "service": "comfy-gateway",
                                        "version": GATEWAY_VERSION, "comfy": COMFY_BASE,
                                        "port": PORT, "proxy_port": PROXY_PORT,
                                        "lan": local_ipv4(),
                                        "tailscale": tailscale_self()})
            if path in ("/api/models", "/models"):
                return self._json(200, get_registry(force=query.get("refresh", ["0"])[0] in ("1", "true")))
            if path == "/loras":
                names = get_registry()["loras"]
                return self._json(200, {"ok": True, "loras": names})
            if path == "/queue":
                return self._json(200, _request("/queue", timeout=15))
            if path == "/image":
                img = {
                    "filename": query.get("filename", [""])[0],
                    "subfolder": query.get("subfolder", [""])[0],
                    "type": query.get("type", ["output"])[0],
                }
                q = urllib.parse.urlencode({
                    "filename": img["filename"], "subfolder": img["subfolder"], "type": img["type"]
                })
                body, ctype = _request("/view?" + q, timeout=30, raw=True)
                fmt = (query.get("format", ["png"])[0] or "png").lower()
                if fmt in ("jpeg", "jpg") and body[:4] == b"\x89PNG":
                    try:
                        quality = clamp_int(query.get("q", ["86"])[0], 40, 95, 86)
                        body = png_to_jpeg(body, quality)
                        ctype = "image/jpeg"
                    except Exception as e:
                        print("[gateway] JPEG 转换失败，回退 PNG: %s" % e, flush=True)
                return self._send(200, body, ctype or "image/png")
            if path == "/history":
                limit = clamp_int(query.get("limit", ["60"])[0], 1, 200, 60)
                with HISTORY_LOCK:
                    items = [dict(rec) for rec in HISTORY[-limit:]]
                items.reverse()
                host = self.headers.get("Host", "127.0.0.1:%d" % PORT)
                for rec in items:
                    names = rec.get("images") or []
                    name = names[0] if names else ""
                    rec["name"] = name
                    if name:
                        quoted = urllib.parse.quote(name)
                        rec["url"] = sign("http://%s/cache/%s" % (host, quoted))
                        rec["thumb"] = sign("http://%s/thumb/%s" % (host, quoted))
                return self._json(200, {"ok": True, "items": items})
            if path == "/link":
                return self._json(200, dict(link_info(self.client_address[0]), ok=True))
            if path == "/gallery":
                limit = clamp_int(query.get("limit", ["40"])[0], 1, 100, 40)
                items = gallery(limit)
                host = self.headers.get("Host", "127.0.0.1:%d" % PORT)
                for item in items:
                    quoted = urllib.parse.quote(item["name"])
                    item["url"] = sign("http://%s/cache/%s" % (host, quoted))
                    item["thumb"] = sign("http://%s/thumb/%s" % (host, quoted))
                return self._json(200, {"ok": True, "images": items})
            if path.startswith("/thumb/"):
                name = urllib.parse.unquote(path[len("/thumb/"):])
                if not name or "/" in name or "\\" in name:
                    return self._json(400, {"ok": False, "error": "bad name"})
                width = clamp_int(query.get("w", ["384"])[0], 96, 1024, 384)
                fmt = (query.get("format", ["webp"])[0] or "webp").lower()
                fmt = "webp" if fmt == "webp" else "jpeg"
                quality = clamp_int(query.get("q", ["80"])[0], 40, 100, 80)
                out = ensure_thumb(name, width, fmt, quality)
                with open(out, "rb") as f:
                    data = f.read()
                ctype = "image/webp" if fmt == "webp" else "image/jpeg"
                return self._send(200, data, ctype,
                                  {"Cache-Control": "public, max-age=31536000, immutable"})
            if path.startswith("/original/"):
                name = urllib.parse.unquote(path[len("/original/"):])
                if not name or "/" in name or "\\" in name:
                    return self._json(400, {"ok": False, "error": "bad name"})
                qs = urllib.parse.urlencode({"filename": name, "subfolder": "", "type": "output"})
                data, ctype = _request("/view?" + qs, timeout=60, raw=True)
                return self._send(200, data, ctype or "image/png",
                                  {"Cache-Control": "public, max-age=31536000, immutable"})
            if path.startswith("/cache/"):
                name = urllib.parse.unquote(path[len("/cache/"):])
                if not name or "/" in name or "\\" in name:
                    return self._json(400, {"ok": False, "error": "bad name"})
                fmt = (query.get("format", ["jpeg"])[0] or "jpeg").lower()
                if fmt in ("webp", "png"):
                    quality = clamp_int(query.get("q", ["92"])[0], 40, 100, 92)
                else:
                    fmt = "jpeg"
                    quality = clamp_int(query.get("q", ["86"])[0], 40, 100, 86)
                out = ensure_cached(name, fmt, quality)
                with open(out, "rb") as f:
                    data = f.read()
                ctype = {"webp": "image/webp", "png": "image/png"}.get(fmt, "image/jpeg")
                return self._send(200, data, ctype,
                                  {"Cache-Control": "public, max-age=31536000, immutable"})
            if path.startswith("/progress/"):
                pid = urllib.parse.unquote(path[len("/progress/"):])
                info = get_progress(pid)
                payload = {"ok": True, "prompt_id": pid, "stage": "queued", "pct": 0, "label": "排队中"}
                payload.update(info)
                return self._json(200, payload)
            if path.startswith("/job/"):
                pid = urllib.parse.unquote(path[len("/job/"):])
                entry = read_history(pid)
                if not entry:
                    return self._json(200, {"ok": True, "prompt_id": pid, "status": "running"})
                status = entry.get("status") or {}
                state = "error" if status.get("status_str") == "error" else "success"
                images = collect_images(entry)
                if state == "success":
                    finalize_history(pid, [img.get("filename") for img in images])
                    _log_done(pid, "info", "%s 完成，%d 张图" % (pid[:8], len(images)))
                else:
                    detail = ""
                    for m in (status.get("messages") or [])[-3:]:
                        if isinstance(m, list) and m and m[0] == "execution_error":
                            detail = str((m[1] or {}).get("exception_message") or "")[:200]
                    _log_done(pid, "error", "%s 执行出错: %s" % (pid[:8], detail or "未知原因"))
                return self._json(200, {
                    "ok": state == "success", "prompt_id": pid, "status": state,
                    "images": [dict(img, url=image_url(self, img), cache_url=cache_url(self, img), thumb_url=cache_url(self, img).replace("/cache/", "/thumb/")) for img in images],
                })
            return self._json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._json(502, {"ok": False, "error": str(e)})

    def handle_upscale(self):
        """把已生成的图交给 ComfyUI 的放大插件（UltimateSDUpscale / ImageScaleBy）。"""
        length = int(self.headers.get("Content-Length", "0") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length > 0 else {}
        except Exception as e:
            return self._json(400, {"ok": False, "error": "JSON 解析失败: %s" % e})

        name = (body.get("filename") or body.get("image") or "").strip()
        if not name:
            return self._json(400, {"ok": False, "error": "缺少 filename（要放大的图片文件名）"})

        registry = get_registry()
        # 没指定模型就沿用这张图当初生成时用的模型
        hist = None
        for rec in HISTORY:
            if rec.get("name") == name or name in (rec.get("images") or []):
                hist = rec
                break

        model = body.get("model") or (hist or {}).get("model") or ""
        arch_key = body.get("arch") or (hist or {}).get("arch") or ""
        vae = body.get("vae") or (hist or {}).get("vae") or ""
        text_encoder = body.get("text_encoder") or (hist or {}).get("text_encoder") or ""

        scale = clamp_float(body.get("scale"), 1.0, 4.0, 2.0)
        mode = (body.get("mode") or "ultimate").lower()
        if mode not in ("ultimate", "simple"):
            mode = "ultimate"
        up_model = body.get("upscale_model")
        if up_model is None:
            up_model = (registry.get("upscalers") or [""])[0] if registry.get("upscalers") else ""
        if mode == "ultimate" and not up_model:
            mode = "simple"
        if mode == "simple":
            mode = "simple"

        if mode == "ultimate" and not model:
            return self._json(422, {"ok": False,
                                    "error": "要重绘式放大需要知道基础模型，请传 model 或对已有历史图片放大"})
        if mode == "ultimate" and not arch_key:
            kind = "dit" if model in registry["diffusion_models"] else "checkpoint"
            arch_key = archs.guess_arch(model, kind)
        if mode == "ultimate":
            spec = archs.ARCHS.get(arch_key)
            if not spec:
                return self._json(422, {"ok": False, "error": "未知架构 %s" % arch_key})
            if spec["kind"] == "dit":
                info = registry["archs"].get(arch_key) or {}
                vae = vae or info.get("vae")
                text_encoder = text_encoder or info.get("text_encoder")
            else:
                vae = vae if vae and vae != "内置" else ""

        try:
            raw = fetch_output_image(name)
            suffix = os.path.splitext(name)[1] or ".png"
            up_name = "_upscale_%s%s" % (uuid.uuid4().hex[:8], suffix)
            uploaded = upload_image(up_name, raw)
        except Exception as e:
            return self._json(502, {"ok": False, "error": "取原图/上传失败: %s" % e})

        seed = body.get("seed")
        try:
            seed = int(seed) if seed is not None else 0
        except (TypeError, ValueError):
            seed = 0
        if seed <= 0:
            seed = random.randint(1, 2 ** 31 - 1)

        try:
            wf, meta = archs.build_upscale(
                arch_key, model if mode != "simple" else "", uploaded,
                prompt=body.get("prompt") or (hist or {}).get("prompt") or "",
                negative=body.get("negative_prompt") or (hist or {}).get("negative") or "",
                scale=scale, upscale_model=up_model,
                method=body.get("method") or "lanczos",
                steps=clamp_int(body.get("steps"), 1, 100, 12),
                cfg=clamp_float(body.get("cfg"), 0.0, 30.0, 4.0),
                sampler=body.get("sampler"), scheduler=body.get("scheduler"),
                denoise=clamp_float(body.get("denoise"), 0.0, 1.0, 0.35),
                seed=seed, vae=vae, text_encoder=text_encoder,
                clip_type=body.get("clip_type"), tile=clamp_int(body.get("tile"), 128, 2048, 512),
                batch_size=clamp_int(body.get("batch_size"), 1, 4, 1),
                filename_prefix=body.get("filename_prefix", "upscale"), mode=mode)
            pid = submit_workflow(wf, GATEWAY_CLIENT_ID)
        except Exception as e:
            log("error", "upscale", "构建失败: %s: %s" % (type(e).__name__, str(e)[:200]))
            return self._json(422, {"ok": False, "error": str(e)})

        log("info", "upscale", "提交 %s | %s ×%.1f %s | 来源图 %s"
            % (pid[:8], meta.get("mode"), scale, up_model or "无模型", name))

        if not body.get("wait", True):
            return self._json(202, {"ok": True, "prompt_id": pid, "status": "queued"})

        timeout = clamp_int(body.get("timeout"), 10, 900, 300)
        started = time.time()
        state, images, status = wait_job(pid, timeout)
        if state != "success":
            log("error", "upscale", "%s %s" % (pid[:8], state))
            return self._json(504 if state == "timeout" else 500, {
                "ok": False, "prompt_id": pid, "status": state,
                "error": json.dumps(status, ensure_ascii=False)[:600] if status else "等待超时"})

        elapsed = round(time.time() - started, 2)
        log("info", "upscale", "%s 完成 %.2fs，%d 张" % (pid[:8], elapsed, len(images)))
        return self._json(200, {
            "ok": True, "prompt_id": pid, "status": "success", "elapsed": elapsed,
            "source": name, "scale": scale, "mode": meta.get("mode"),
            "upscale_model": up_model or "",
            "images": [dict(img, url=image_url(self, img), cache_url=cache_url(self, img),
                            thumb_url=cache_url(self, img).replace("/cache/", "/thumb/"))
                       for img in images],
        })

    def handle_cancel(self):
        """取消一次生成：排队中的从队列摘掉，正在跑的才中断。"""
        length = int(self.headers.get("Content-Length", "0") or 0)
        pid = ""
        if length > 0:
            try:
                pid = (json.loads(self.rfile.read(length).decode("utf-8")) or {}).get("prompt_id") or ""
            except Exception:
                pid = ""
        result = {"ok": True, "prompt_id": pid, "deleted": False, "interrupted": False}
        try:
            queue = _request("/queue", timeout=10)
            running = [item[1] for item in (queue.get("queue_running") or []) if len(item) > 1]
            pending = [item[1] for item in (queue.get("queue_pending") or []) if len(item) > 1]
            if pid and pid in pending:
                _request("/queue", "POST", {"delete": [pid]}, timeout=10)
                result["deleted"] = True
            if pid in running or (not pid and running):
                _request("/interrupt", "POST", {}, timeout=10)
                result["interrupted"] = True
        except Exception as e:
            result["error"] = str(e)[:300]
            log("warn", "cancel", "取消失败 %s: %s" % (pid[:8] or "-", type(e).__name__))
        set_progress(pid, stage="canceled", done=True, pct=100, label="已取消")
        log("info", "cancel", "%s 删除=%s 中断=%s"
            % (pid[:8] or "-", result["deleted"], result["interrupted"]))
        return self._json(200, result)

    def do_POST(self):
        self._t0 = time.time()
        parsed = urllib.parse.urlparse(self.path)
        self._path = parsed.path
        self._client = self.client_address[0] if self.client_address else "-"
        self._quiet = False
        if not self._authorized():
            log("warn", "auth", "拒绝未授权 POST %s 来自 %s" % (parsed.path, self._client))
            return self._json(401, {"ok": False, "error": "invalid or missing X-API-Key"})
        if parsed.path == "/cancel":
            return self.handle_cancel()
        if parsed.path == "/upscale":
            return self.handle_upscale()
        if parsed.path != "/generate":
            return self._json(404, {"ok": False, "error": "not found"})
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 20 * 1024 * 1024:
            return self._json(400, {"ok": False, "error": "empty或过大的请求体"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            return self._json(400, {"ok": False, "error": "JSON 解析失败: %s" % e})

        prompt = body.get("prompt") or body.get("positive") or ""
        if not isinstance(prompt, str) or not prompt.strip():
            return self._json(400, {"ok": False, "error": "prompt 不能为空"})
        loras = body.get("loras")
        if loras is not None and not isinstance(loras, (str, dict, list)):
            return self._json(400, {"ok": False, "error": "loras 必须是名称字符串、对象或数组"})

        meta = {}
        warn = None
        try:
            if body.get("workflow"):
                # 自定义工作流模式：沿用老的模板 + 节点映射
                width = max(64, (clamp_int(body.get("width"), 64, 16384, 512) // 8) * 8)
                height = max(64, (clamp_int(body.get("height"), 64, 16384, 512) // 8) * 8)
                seed = body.get("seed")
                try:
                    seed = int(seed) if seed is not None else 0
                except (TypeError, ValueError):
                    seed = 0
                if seed <= 0:
                    seed = random.randint(1, 2 ** 31 - 1)
                params = {
                    "prompt": prompt,
                    "negative_prompt": body.get("negative_prompt", ""),
                    "seed": seed,
                    "steps": clamp_int(body.get("steps"), 1, 150, 20),
                    "cfg": clamp_float(body.get("cfg"), 0.0, 30.0, 8.0),
                    "sampler": body.get("sampler", "euler"),
                    "scheduler": body.get("scheduler", "simple"),
                    "width": width,
                    "height": height,
                    "batch_size": clamp_int(body.get("batch_size"), 1, 4, 1),
                    "ckpt": body.get("ckpt") or body.get("model"),
                    "filename_prefix": body.get("filename_prefix", "api_generate"),
                    "workflow": body.get("workflow"),
                    "node_map": body.get("node_map"),
                    "strict_map": bool(body.get("strict_map", False)),
                }
                wf = build_workflow(params)
                wf = inject_loras(wf, loras, params.get("node_map") or NODE_MAP,
                                  bool(body.get("lora_model_only", False)))
                solved = {k: params[k] for k in ("width", "height", "steps", "cfg", "seed", "sampler", "scheduler")}
            else:
                registry = get_registry()
                wf, meta, solved = build_from_arch(dict(body, prompt=prompt), registry)
                auto = (meta.get("loras") or [])
                if any(l.get("auto") for l in auto):
                    warn = "已自动挂载默认蒸馏 LoRA: %s" % next(l["name"] for l in auto if l.get("auto"))
                size_note = solved.pop("note", None)
                if size_note:
                    warn = (warn + "；" + size_note) if warn else size_note
            if body.get("dry_run"):
                payload = {"ok": True, "dry_run": True, "workflow": wf, "params": solved}
                payload.update(meta)
                if warn:
                    payload["note"] = warn
                return self._json(200, payload)
            pid = submit_workflow(wf, GATEWAY_CLIENT_ID)
            record_history(pid, body, solved, meta)
            log("info", "generate",
                "提交 %s | %s %sx%s %s步 cfg%s | LoRA %d | 来自 %s"
                % (pid[:8], meta.get("model") or solved.get("ckpt") or "?",
                   solved.get("width"), solved.get("height"), solved.get("steps"),
                   solved.get("cfg"), len(meta.get("loras") or []), self._client))
            if not body.get("wait", True):
                # 异步入队也要能把耗时补上
                pass
        except Exception as e:
            log("error", "generate", "构建/提交失败: %s: %s" % (type(e).__name__, str(e)[:300]))
            return self._json(422, {"ok": False, "error": str(e)})

        if not body.get("wait", True):
            payload = {
                "ok": True, "prompt_id": pid, "status": "queued",
                "job_url": "http://%s/job/%s" % (self.headers.get("Host", "127.0.0.1:%d" % PORT), pid),
            }
            payload.update(solved)
            payload.update(meta)
            if warn:
                payload["note"] = warn
            return self._json(202, payload)

        timeout = clamp_int(body.get("timeout"), 10, 600, 180)
        started = time.time()
        state, images, status = wait_job(pid, timeout)
        finalize_history(pid, [img.get("filename") for img in images],
                         time.time() - started, state)
        result = {
            "ok": state == "success",
            "prompt_id": pid,
            "status": state,
            "elapsed": round(time.time() - started, 2),
            "images": [dict(img, url=image_url(self, img), cache_url=cache_url(self, img), thumb_url=cache_url(self, img).replace("/cache/", "/thumb/")) for img in images],
        }
        result.update(solved)
        result.update(meta)
        if warn:
            result["note"] = warn
        if state != "success":
            detail = json.dumps(status, ensure_ascii=False)[:400] if status else "等待超时"
            log("error", "generate", "%s %s: %s" % (pid[:8], state, detail))
            result["error"] = json.dumps(status, ensure_ascii=False)[:1000] if status else "等待超时"
            return self._json(504 if state == "timeout" else 500, result)
        log("info", "generate", "%s 完成 %.2fs，%d 张图"
            % (pid[:8], time.time() - started, len(images)))
        if body.get("return_base64"):
            for img in result["images"]:
                q = urllib.parse.urlencode({
                    "filename": img["filename"], "subfolder": img["subfolder"], "type": img["type"]
                })
                raw, _ = _request("/view?" + q, timeout=30, raw=True)
                img["base64"] = base64.b64encode(raw).decode("ascii")
                img["mime"] = "image/png"
        return self._json(200, result)


LAST_EXIT = {"abnormal": False, "at": 0.0, "seen": False}
DONE_LOGGED = {}   # 避免同一任务被反复轮询时重复写"完成"


def _log_done(pid, level, msg):
    if DONE_LOGGED.get(pid):
        return
    if len(DONE_LOGGED) > 800:
        DONE_LOGGED.clear()
    DONE_LOGGED[pid] = True
    log(level, "generate", msg)


def detect_last_exit():
    """上一轮是不是"没留下停止记录就没了"——那就是被强杀/崩了。"""
    prev = log_entries_from_disk(200)
    starts = [e for e in prev if e["tag"] == "start" and "网关启动" in e["msg"]]
    stops = [e for e in prev if e["tag"] == "stop"]
    if not starts:
        return
    LAST_EXIT["seen"] = True
    last_start = starts[-1]
    if stops and stops[-1]["ts"] >= last_start["ts"]:
        return
    LAST_EXIT["abnormal"] = True
    LAST_EXIT["at"] = last_start["ts"]


def main():
    detect_last_exit()
    if LAST_EXIT["abnormal"]:
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(LAST_EXIT["at"]))
        log("warn", "start", "上一轮（%s 启动）没有正常退出记录，进程是被强制结束的" % when)
    log("info", "start", "网关启动 v%s · 端口 %d · 目标 %s · 鉴权 %s"
        % (GATEWAY_VERSION, PORT, COMFY_BASE, "开" if API_KEY else "关"))
    try:
        stats = _request("/system_stats", timeout=6)
        dev = (stats.get("devices") or [{}])[0]
        log("info", "start", "ComfyUI 可达 · %s · 显存 %.1f GB 可用"
            % (dev.get("name") or "?", float(dev.get("vram_free") or 0) / (1024 ** 3)))
    except Exception as e:
        log("error", "start", "ComfyUI 不可达 %s (%s) —— 出图会全部失败"
            % (COMFY_BASE, type(e).__name__))
    load_history()
    n = backfill_from_comfy()
    if n:
        log("info", "history", "已从 ComfyUI 回填 %d 条历史" % n)
    threading.Thread(target=progress_listener, daemon=True).start()
    threading.Thread(target=start_proxy, daemon=True).start()
    try:
        import ld_bridge
        ld_bridge.install(sys.modules[__name__])
        ld_bridge.start_servers()
    except Exception as e:
        print("[gateway] Local Dream 桥接启动失败: %s: %s" % (type(e).__name__, e), flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("ComfyUI 网关已启动: http://0.0.0.0:%d (v%s)" % (PORT, GATEWAY_VERSION), flush=True)
    print("目标 ComfyUI: %s" % COMFY_BASE, flush=True)
    print("鉴权: %s" % ("已启用 X-API-Key" if API_KEY else "未启用（仅本机调试）"), flush=True)
    print("日志: %s" % LOG_FILE, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("info", "stop", "网关收到中断，正常停止")
        server.server_close()
    except Exception as e:
        log("error", "stop", "服务循环异常退出: %s: %s" % (type(e).__name__, e))
        server.server_close()
        raise


def _install_excepthook():
    def hook(exc_type, exc, tb):
        try:
            log("error", "crash", "未捕获异常 %s: %s" % (exc_type.__name__, str(exc)[:300]))
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = hook


if __name__ == "__main__":
    _install_excepthook()
    main()
