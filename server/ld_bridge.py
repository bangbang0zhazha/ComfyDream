# -*- coding: utf-8 -*-
"""
Local Dream 宿主协议桥接（v1.0.0）

让手机上的原版 Local Dream 通过「设备互联」直接驱动 ComfyUI：
  - 8808  控制口：/info /models /select /status /stop
  - 8081  生成口：/health /tokenize /generate(SSE) /upscale

本模块不自己实现推理，所有请求都翻译成 ComfyUI 工作流交给 gateway.py。
因此手机端跑的是原版 Compose UI（滑动/点击/缩放都原生），电脑端跑 ComfyUI。
"""
import base64
import io
import json
import os
import random
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONTROL_PORT = int(os.environ.get("LD_CONTROL_PORT", "8808"))
GENERATION_PORT = int(os.environ.get("LD_GENERATION_PORT", "8081"))
BRIDGE_VERSION = "1.0.0"

# 结果图编码缓存：异网下 App 会分片并行 + 失败重试同一个文件，
# 若每次都重新 fetch_output_image + WebP method=6 编码，服务端 CPU 会被打爆。
# key=(文件名, 格式) value=(bytes, mime, w, h, has_alpha)。带上限防止无限增长。
_RESULT_MEMO = {}
_RESULT_MEMO_MAX = 24
_RESULT_MEMO_LOCK = None  # install() 里和 ACTIVE_LOCK 一起初始化


# gateway 模块引用，由 install() 注入
GW = None
SELECTED = {"model_id": "", "width": 1024, "height": 1024}
ACTIVE = {}          # pid -> {"model_id":..., "cancel":False}
ACTIVE_LOCK = None   # 用 GW 的锁即可，这里单独建


# ---------------------------------------------------------------- 工具
def install(gateway_module):
    global GW, ACTIVE_LOCK, _RESULT_MEMO_LOCK
    GW = gateway_module
    import threading
    ACTIVE_LOCK = threading.Lock()
    _RESULT_MEMO_LOCK = threading.Lock()


def _memo_result(key, producer):
    """带锁的结果图缓存；命中直接返回，未命中才编码。超出上限淘汰最早条目。"""
    with _RESULT_MEMO_LOCK:
        hit = _RESULT_MEMO.get(key)
        if hit is not None:
            return hit
    value = producer()
    with _RESULT_MEMO_LOCK:
        _RESULT_MEMO[key] = value
        if len(_RESULT_MEMO) > _RESULT_MEMO_MAX:
            oldest = next(iter(_RESULT_MEMO))
            _RESULT_MEMO.pop(oldest, None)
    return value


def _base_tail(name):
    return os.path.splitext(os.path.basename(name))[0]


def _scheduler_to_ld(sampler, scheduler):
    """ComfyUI 的 sampler+scheduler → Local Dream 的 scheduler id。"""
    s = (sampler or "").lower()
    sc = (scheduler or "").lower()
    if "ancestral" in s:
        return "euler_a_karras" if "karras" in sc else "euler_a"
    if "lcm" in s:
        return "lcm"
    if "dpmpp_2m_sde" in s or "dpm_2m_sde" in s:
        return "dpm_sde_karras" if "karras" in sc else "dpm_sde"
    if "dpmpp" in s or "dpm_2m" in s:
        return "dpm_karras" if "karras" in sc else "dpm"
    if "euler" in s:
        return "euler_karras" if "karras" in sc else "euler"
    return "dpm"


LD_SCHED_MAP = {
    "dpm": ("dpmpp_2m", "normal"),
    "dpm_karras": ("dpmpp_2m", "karras"),
    "dpm_sde": ("dpmpp_2m_sde", "normal"),
    "dpm_sde_karras": ("dpmpp_2m_sde", "karras"),
    "euler": ("euler", "normal"),
    "euler_karras": ("euler", "karras"),
    "euler_a": ("euler_ancestral", "normal"),
    "euler_a_karras": ("euler_ancestral", "karras"),
    "lcm": ("lcm", "normal"),
}


def build_catalog():
    """把 ComfyUI 模型清单映射成 Local Dream 的 /models 目录。"""
    reg = GW.get_registry()
    models = []
    for item in reg.get("models") or []:
        name = item.get("name") or ""
        kind = item.get("kind") or "checkpoint"
        arch_key = item.get("arch") or "sd15"
        spec = (GW.archs.ARCHS.get(arch_key) or {})
        arch_info = (reg.get("archs") or {}).get(arch_key) or {}
        sampler = arch_info.get("sampler") or spec.get("sampler") or "euler"
        scheduler = arch_info.get("scheduler") or spec.get("scheduler") or "normal"
        default_sched = _scheduler_to_ld(sampler, scheduler)
        token_max = int(spec.get("token_max") or 77)
        token_encoder = spec.get("token_encoder") or "CLIP"
        # 统一走 DiT 自由尺寸分支：resolutions 为空 + dit_kind 非空 → LD 显示宽/高滑块
        models.append({
            "id": name,
            "name": _base_tail(name),
            "description": "%s · %s" % (spec.get("label") or arch_key,
                                        "DiT" if kind == "dit" else "Checkpoint"),
            "run_on_cpu": False,
            "is_sdxl": False,
            "is_anima": False,
            # 非空 → isDit=true → 自由分辨率滑块；用具体值区分两大架构分组
            # （App 侧 Checkpoints / Diffusion Models 页签按此值分流）
            "dit_kind": "checkpoint" if kind == "checkpoint" else "dit",
            "is_custom": True,
            "generation_size": 1024,
            # 每个模型自己的提示词 token 上限与文本编码器（供 App 显示/判断）
            "token_max": token_max,
            "token_encoder": token_encoder,
            # 全部候选都下发，App 的高级设置弹窗才能让用户点选；
            # 当前架构的默认值仍由 defaults/build_graph 决定，不影响生成。
            "vaes": [v for v in (reg.get("vae") or [])],
            "text_encoders": [t for t in (reg.get("text_encoders") or [])],
            "loras": [l for l in (reg.get("loras") or [])],
            "defaults": {
                "prompt": "",
                "negative_prompt": spec.get("negative", "") or "",
                "steps": float(spec.get("steps") or 20),
                "cfg": float(spec.get("cfg") or 7),
                "scheduler": default_sched,
            },
            "resolutions": [],
        })

    ups = []
    for name in (reg.get("upscalers") or []):
        ups.append({"id": name, "path": name})
    if not ups:
        ups.append({"id": "comfy_lanczos", "path": "comfy_lanczos"})
    return {"use_img2img": True, "models": models, "upscalers": ups}


def _cors(handler):
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, X-Upscaler-Path, X-Image-Width, X-Image-Height, Authorization")


# ---------------------------------------------------------------- SD WebUI 兼容层
# 原版 Local Dream 的后端默认只监听 127.0.0.1:8081，提供 SD WebUI(/sdapi/v1/*)
# 接口；酒馆填固定地址即用当前加载的模型。这里把同一套接口补到本桥的 8081，
# 模型直接取 SELECTED（App 点进模型时调 /select 设置），实现"点进模型即加载模型"。
# 酒馆是同步 HTTP 请求，故 txt2img 内部同步等待 ComfyUI 出图后返回 base64 列表。

# SD WebUI 常驻进度状态：酒馆生图时会轮询 /sdapi/v1/progress。
_SD_PROGRESS = {"progress": 0.0, "current_image": None, "state": {}, "eta": 0}


# ComfyUI KSampler 支持的完整采样器/调度器。优先用网关从 /object_info 动态
# 读到的真实列表（当前整合包装了什么就显示什么），读不到时回退到这份全量
# 内置表，保证酒馆下拉框不再只有写死的 6 个。
_SD_SAMPLER_FALLBACK = [
    "euler", "euler_cfg_pp", "euler_ancestral", "euler_ancestral_cfg_pp",
    "heun", "heunpp2", "exp_heun_2_x0", "exp_heun_2_x0_sde",
    "dpm_2", "dpm_2_ancestral", "lms", "dpm_fast", "dpm_adaptive",
    "dpmpp_2s_ancestral", "dpmpp_2s_ancestral_cfg_pp",
    "dpmpp_sde", "dpmpp_sde_gpu", "dpmpp_2m", "dpmpp_2m_cfg_pp",
    "dpmpp_2m_sde", "dpmpp_2m_sde_gpu", "dpmpp_2m_sde_heun",
    "dpmpp_2m_sde_heun_gpu", "dpmpp_3m_sde", "dpmpp_3m_sde_gpu",
    "ddpm", "lcm", "ipndm", "ipndm_v", "deis", "cfgpp_ud10_ab",
    "res_multistep", "res_multistep_cfg_pp", "res_multistep_ancestral",
    "res_multistep_ancestral_cfg_pp", "gradient_estimation",
    "gradient_estimation_cfg_pp", "er_sde", "seeds_2", "seeds_3",
    "sa_solver", "sa_solver_pece", "ddim", "uni_pc", "uni_pc_bh2",
]
_SD_SCHEDULER_FALLBACK = [
    "simple", "sgm_uniform", "karras", "exponential", "ddim_uniform",
    "beta", "normal", "linear_quadratic", "kl_optimal",
]

# SD WebUI 采样器显示名 → ComfyUI sampler_name。酒馆/A1111 传的
# sampler_name 是这里左边的名字（可能带 Karras 后缀），必须翻译成 ComfyUI
# 真正认识的名字，否则选了新增采样器也会静默退回架构默认值。
_SD_SAMPLER_TO_COMFY = {name: name for name in _SD_SAMPLER_FALLBACK}
_SD_SAMPLER_TO_COMFY.update({
    "euler a": "euler_ancestral",
    "dpm2": "dpm_2", "dpm2 a": "dpm_2_ancestral",
    "dpm fast": "dpm_fast", "dpm adaptive": "dpm_adaptive",
    "dpm++ 2s a": "dpmpp_2s_ancestral",
    "dpm++ sde": "dpmpp_sde", "dpm++ 2m": "dpmpp_2m", "dpm": "dpmpp_2m",
    "dpm++ 2m sde": "dpmpp_2m_sde", "dpm++ 3m sde": "dpmpp_3m_sde",
    "unipc": "uni_pc",
})

# 显示名（酒馆下拉框里看到的）。凡是 ComfyUI 实际列表里有的，用其原名；
# 额外给出常见的 SD WebUI 友好别名，便于用户按熟悉的名字选择。
_SD_SAMPLER_LABELS = {
    "euler": "Euler", "euler_cfg_pp": "Euler CFG++",
    "euler_ancestral": "Euler a", "euler_ancestral_cfg_pp": "Euler a CFG++",
    "heun": "Heun", "heunpp2": "HeunPP2",
    "exp_heun_2_x0": "Exp Heun 2 X0", "exp_heun_2_x0_sde": "Exp Heun 2 X0 SDE",
    "dpm_2": "DPM2", "dpm_2_ancestral": "DPM2 a",
    "lms": "LMS", "dpm_fast": "DPM Fast", "dpm_adaptive": "DPM Adaptive",
    "dpmpp_2s_ancestral": "DPM++ 2S a", "dpmpp_2s_ancestral_cfg_pp": "DPM++ 2S a CFG++",
    "dpmpp_sde": "DPM++ SDE", "dpmpp_sde_gpu": "DPM++ SDE (GPU)",
    "dpmpp_2m": "DPM++ 2M", "dpmpp_2m_cfg_pp": "DPM++ 2M CFG++",
    "dpmpp_2m_sde": "DPM++ 2M SDE", "dpmpp_2m_sde_gpu": "DPM++ 2M SDE (GPU)",
    "dpmpp_2m_sde_heun": "DPM++ 2M SDE Heun", "dpmpp_2m_sde_heun_gpu": "DPM++ 2M SDE Heun (GPU)",
    "dpmpp_3m_sde": "DPM++ 3M SDE", "dpmpp_3m_sde_gpu": "DPM++ 3M SDE (GPU)",
    "ddpm": "DDPM", "lcm": "LCM", "ipndm": "iPNDM", "ipndm_v": "iPNDM-V",
    "deis": "DEIS", "cfgpp_ud10_ab": "CFG++ UD10 AB",
    "res_multistep": "Res Multistep", "res_multistep_cfg_pp": "Res Multistep CFG++",
    "res_multistep_ancestral": "Res Multistep a", "res_multistep_ancestral_cfg_pp": "Res Multistep a CFG++",
    "gradient_estimation": "Gradient Est", "gradient_estimation_cfg_pp": "Gradient Est CFG++",
    "er_sde": "ER SDE", "seeds_2": "SEEDS2", "seeds_3": "SEEDS3",
    "sa_solver": "SA Solver", "sa_solver_pece": "SA Solver PECE",
    "ddim": "DDIM", "uni_pc": "UniPC", "uni_pc_bh2": "UniPC BH2",
}


def _comfy_samplers():
    """当前 ComfyUI 真实支持的采样器列表（读不到则全量回退）。"""
    names = []
    if GW:
        try:
            names = list(((GW.get_registry(cache_only=True) or {}).get("samplers") or []))
        except Exception:
            names = []
    return names or list(_SD_SAMPLER_FALLBACK)


def _comfy_schedulers():
    """当前 ComfyUI 真实支持的调度器列表（读不到则全量回退）。"""
    names = []
    if GW:
        try:
            names = list(((GW.get_registry(cache_only=True) or {}).get("schedulers") or []))
        except Exception:
            names = []
    # 把内置表里真实列表缺失的常见项也补进来，去重且保持稳定顺序。
    out = list(names)
    for n in _SD_SCHEDULER_FALLBACK:
        if n not in out:
            out.append(n)
    return out or list(_SD_SCHEDULER_FALLBACK)


def _sd_samplers():
    out = []
    for name in _comfy_samplers():
        out.append({
            "name": _SD_SAMPLER_LABELS.get(name, name),
            "aliases": [name, name.replace("_", " ")],
            "options": {},
        })
    return out or [{"name": "Euler", "aliases": ["euler"], "options": {}}]


def _sd_schedulers():
    return [{"name": n, "aliases": [n], "options": {}} for n in _comfy_schedulers()]


def _sd_models():
    """SD WebUI /sdapi/v1/sd-models：所有可选模型，title 用文件名。"""
    reg = GW.get_registry() if GW else {}
    out = []
    for item in reg.get("models") or []:
        name = item.get("name") or ""
        if not name:
            continue
        out.append({
            "name": name, "title": name, "filename": name,
            "model_name": _base_tail(name), "hash": "", "mtime": 0,
        })
    return out


def _sd_options():
    """当前选项，关键是 sd_model_checkpoint=当前点进的模型。"""
    with ACTIVE_LOCK:
        mid = SELECTED.get("model_id") or ""
    return {
        "sd_model_checkpoint": mid,
        "sd_model_refiner": "",
        "sd_samplers": [s["name"] for s in _sd_samplers()],
        "img2img_fix_steps": False,
        "sd_steps": 20, "sd_cfg_scale": 7.0,
        "sd_width": 1024, "sd_height": 1024,
        "outdir_samples": "", "outdir_txt2img_samples": "",
    }


def _sd_apply_options(body):
    """POST /options：酒馆/第三方可切换当前模型（等价于 App 点进模型时的 /select）。"""
    mid = body.get("sd_model_checkpoint") or ""
    if mid:
        names = [m.get("name") for m in _sd_models()]
        if mid not in names:
            # 允许用短名匹配一次，容错酒馆传 model_name
            hit = next((n for n in names if _base_tail(n) == mid), None)
            if not hit:
                return False
            mid = hit
        with ACTIVE_LOCK:
            SELECTED["model_id"] = mid
        GW.log("info", "sdapi", "切换当前模型(SD WebUI): %s" % mid)
    return True


def _sd_txt2img(body):
    """同步文生图：把 SD WebUI 参数翻译成 our payload → 提交 → 轮询 → 返回图片。

    返回 (code, obj)；成功时 obj={"images":[base64 jpeg], "parameters":{}, "info":...}。
    """
    from PIL import Image
    prompt = body.get("prompt") or ""
    negative = body.get("negative_prompt") or ""
    steps = int(float(body.get("steps") or 20))
    cfg = float(body.get("cfg_scale") or body.get("cfg") or 7)
    width = int(float(body.get("width") or 1024))
    height = int(float(body.get("height") or 1024))
    seed = body.get("seed")
    try:
        seed = int(seed) if seed is not None else -1
    except (TypeError, ValueError):
        seed = -1
    sampler_name = (body.get("sampler_name") or body.get("sampler") or "").lower()
    scheduler_name = (body.get("scheduler") or "").lower()

    with ACTIVE_LOCK:
        mid = SELECTED.get("model_id") or ""
    if not mid:
        return 422, {"error": "未选择模型，请先在 App 里点进一个模型"}

    reg = GW.get_registry()
    arch_key = (reg.get("archs") or {}).get(mid, {}).get("arch") or ""
    if not arch_key:
        _, arch_key = guess_arch_for(mid, reg)
    spec = GW.archs.ARCHS.get(arch_key) or {}
    info = (reg.get("archs") or {}).get(arch_key) or {}

    # sampler/scheduler：架构默认值优先，SD WebUI 显式指定时映射覆盖。
    sampler = info.get("sampler") or spec.get("sampler") or "euler"
    scheduler = info.get("scheduler") or spec.get("scheduler") or "normal"
    # SD WebUI 传来的 sampler_name 可能是显示名（如 "DPM++ 2M SDE"）或
    # ComfyUI 原名，也可能带 Karras 后缀；统一翻译成 ComfyUI sampler_name。
    if sampler_name:
        key = sampler_name.strip().lower()
        # 先剥掉 Karras 后缀，按 ComfyUI 原名/显示名映射
        base = key[:-7].strip() if key.endswith(" karras") else key
        hit = _SD_SAMPLER_TO_COMFY.get(base)
        if not hit:
            comfy = set(_comfy_samplers())
            hit = key if key in comfy else (base if base in comfy else None)
        if hit:
            sampler = hit
            if key.endswith(" karras") and not scheduler_name:
                scheduler = "karras"
    # scheduler：用当前 ComfyUI 实际支持的列表校验，不再写死 7 个
    if scheduler_name:
        sched_key = scheduler_name.strip().lower()
        if sched_key in set(_comfy_schedulers()):
            scheduler = sched_key

    # 图生图：SD WebUI 传 init_images[0]（base64，可带 data: 前缀）
    init_image = None
    denoise = None
    imgs = body.get("init_images") or []
    if imgs:
        v = imgs[0] if isinstance(imgs[0], str) else ""
        if v:
            init_image = v.split(",", 1)[1] if v.startswith("data:") else v
            denoise = float(body.get("denoising_strength") or 0.6)

    payload = {
        "model": mid, "arch": arch_key,
        "prompt": prompt, "negative_prompt": negative,
        "steps": steps, "cfg": cfg, "seed": seed,
        "width": width, "height": height,
        "sampler": sampler, "scheduler": scheduler,
        "batch_size": 1, "filename_prefix": "localdream",
    }
    if init_image:
        payload["init_image"] = init_image
        payload["denoise"] = denoise

    try:
        wf, meta, solved = GW.build_from_arch(payload, reg)
        pid = GW.submit_workflow(wf, GW.GATEWAY_CLIENT_ID)
        GW.record_history(pid, payload, solved, meta)
    except Exception as e:
        GW.log("error", "sdapi", "提交失败: %s: %s" % (type(e).__name__, str(e)[:300]))
        return 422, {"error": str(e)[:300]}

    with ACTIVE_LOCK:
        ACTIVE[pid] = {"model_id": mid, "cancel": False}
    _SD_PROGRESS.update({"progress": 0.0, "current_image": None, "state": {}, "eta": 0})

    try:
        total = max(1, int(solved.get("steps") or steps))
        started = time.time()
        while time.time() - started < 600:
            # 取消：客户端断开或 /sdapi/v1/interrupt
            with ACTIVE_LOCK:
                if ACTIVE.get(pid, {}).get("cancel"):
                    GW.interrupt()
                    ACTIVE.pop(pid, None)
                    return 500, {"error": "已中断"}
            pr = GW.get_progress(pid)
            if (pr.get("stage") or "") == "sampling":
                _SD_PROGRESS["progress"] = min(0.95, (int(pr.get("value") or 0) /
                                                       max(1, int(pr.get("max") or total))))
            entry = None
            try:
                entry = GW.read_history(pid)
            except Exception:
                pass
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    GW.finalize_history(pid, status="error")
                    ACTIVE.pop(pid, None)
                    return 500, {"error": json.dumps(status, ensure_ascii=False)[:400]}
                if status.get("completed") or status.get("status_str") == "success":
                    images = GW.collect_images(entry)
                    if not images:
                        ACTIVE.pop(pid, None)
                        return 500, {"error": "无输出图片"}
                    raw = GW.fetch_output_image(images[0]["filename"])
                    # SD WebUI 返回 PNG/JPEG；用 JPEG q92 体积远小于 PNG，酒馆可直接显示。
                    with Image.open(io.BytesIO(raw)) as im:
                        rgb = im.convert("RGB")
                        buf = io.BytesIO()
                        rgb.save(buf, format="JPEG", quality=92, optimize=True)
                        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                    GW.finalize_history(pid, [i.get("filename") for i in images],
                                        time.time() - started, "success")
                    ACTIVE.pop(pid, None)
                    _SD_PROGRESS["progress"] = 1.0
                    out_seed = solved.get("seed") or seed
                    info_obj = {"seed": out_seed, "steps": steps, "cfg": cfg,
                                "width": rgb.width, "height": rgb.height,
                                "model": mid, "sampler": sampler, "scheduler": scheduler}
                    return 200, {
                        "images": [b64],
                        "parameters": {"prompt": prompt, "negative_prompt": negative,
                                       "steps": steps, "cfg_scale": cfg,
                                       "width": rgb.width, "height": rgb.height,
                                       "seed": out_seed, "sampler_name": sampler},
                        "info": json.dumps(info_obj, ensure_ascii=False),
                    }
            time.sleep(0.3)
        ACTIVE.pop(pid, None)
        return 504, {"error": "生成超时"}
    except Exception as e:
        ACTIVE.pop(pid, None)
        GW.log("error", "sdapi", "生成失败: %s: %s" % (type(e).__name__, str(e)[:300]))
        return 500, {"error": str(e)[:300]}



# ---------------------------------------------------------------- 结果图编码
# 生成结果保持接近原图的质量：有 alpha 用无损 WebP（比 PNG 小 ~26%），
# 无 alpha 用高质 WebP q95（观感无损，远好于旧的 JPEG q88）。
# WebP 是 Android 原生格式，App 的 BitmapFactory 可直接解码。
def _encode_result(raw, fmt="webp"):
    """把 ComfyUI 原始 PNG 编码成 (bytes, mime, width, height, has_alpha)。"""
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as im:
        has_alpha = "A" in im.getbands() and im.getchannel("A").getextrema()[0] < 255
        rgb = im.convert("RGBA" if has_alpha else "RGB")
        ow, oh = rgb.size
        buf = io.BytesIO()
        if fmt == "png":
            rgb.save(buf, format="PNG", optimize=True)
            mime = "image/png"
        else:
            # method=6 最慢但体积最小；生成图只编码一次，值得。
            if has_alpha:
                rgb.save(buf, format="WEBP", lossless=True, method=6)
            else:
                rgb.save(buf, format="WEBP", quality=95, method=6)
            mime = "image/webp"
    return buf.getvalue(), mime, ow, oh, has_alpha


def _encode_thumb(raw, max_side=768, quality=82):
    """SSE 里内嵌的小预览，仅用于生图完成的即时显示；高清走 /result 直链。"""
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as im:
        has_alpha = "A" in im.getbands() and im.getchannel("A").getextrema()[0] < 255
        rgb = im.convert("RGBA" if has_alpha else "RGB")
        rgb.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = io.BytesIO()
        if has_alpha:
            rgb.save(buf, format="WEBP", lossless=True, method=4)
        else:
            rgb.save(buf, format="WEBP", quality=quality, method=4)
    return buf.getvalue()


def _send_json(handler, code, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    _cors(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _read_json(handler):
    length = int(handler.headers.get("Content-Length", "0") or 0)
    if length <= 0:
        return {}
    try:
        return json.loads(handler.rfile.read(length).decode("utf-8") or "{}")
    except Exception:
        return {}


# ---------------------------------------------------------------- 8808 控制口
class ControlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        _cors(self)
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/info":
            # 探活接口必须秒回：只读缓存，绝不触发 object_info 刷新。
            # ComfyUI 忙时刷新会串行请求多个节点信息，把智能连接探测卡住。
            device = "ComfyUI PC"
            try:
                reg = GW.get_registry(cache_only=True)
                if reg:
                    device = "ComfyUI · %d 模型 · 桥接 %s" % (
                        len(reg.get("models") or []), BRIDGE_VERSION,
                    )
            except Exception:
                pass
            return _send_json(self, 200, {
                "app": "localdream", "protocol": 1,
                "version": BRIDGE_VERSION, "device": device,
            })
        if path == "/models":
            try:
                return _send_json(self, 200, build_catalog())
            except Exception as e:
                GW.log("error", "ld", "目录构建失败: %s" % e)
                return _send_json(self, 500, {"models": [], "upscalers": [], "use_img2img": True})
        if path == "/status":
            with ACTIVE_LOCK:
                mid = SELECTED["model_id"]
                w = SELECTED["width"]
                h = SELECTED["height"]
            state = "error" if not mid else "running"
            return _send_json(self, 200, {
                "serving_model_id": mid or None,
                "state": state,
                "message": None if mid else "尚未选择模型",
                "error_model_id": None,
                "width": w, "height": h,
            })
        if path == "/health":
            return _send_json(self, 200, {"ok": True})
        return _send_json(self, 404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        body = _read_json(self)
        if path == "/select":
            mid = body.get("model_id") or ""
            w = int(body.get("width") or 1024)
            h = int(body.get("height") or 1024)
            with ACTIVE_LOCK:
                SELECTED["model_id"] = mid
                SELECTED["width"] = w
                SELECTED["height"] = h
            GW.log("info", "ld", "选择模型 %s %dx%d" % (mid[:40], w, h))
            return _send_json(self, 200, {"ok": True, "model_id": mid})
        if path == "/stop":
            # ComfyDream: 取消当前生成。ComfyUI 进程保持常驻（不 kill），
            # 但要中断正在跑的任务，否则手机取消后端到尾仍在烧显存。
            mid = body.get("model_id") or ""
            with ACTIVE_LOCK:
                for v in ACTIVE.values():
                    v["cancel"] = True
            ok = GW.interrupt()
            GW.log("info", "ld", "收到 stop：中断当前生成 model=%s ok=%s（ComfyUI 常驻）" %
                   (mid[:40], ok))
            return _send_json(self, 200, {"ok": True, "interrupted": ok})
        return _send_json(self, 404, {"error": "not found"})


# ---------------------------------------------------------------- 8081 生成口
def _estimate_tokens(text, encoder="CLIP"):
    """估算 token 数，仅用于 App 端显示计数与溢出位置。

    - CLIP BPE：中文每字约 1~2 token，英文约 4 字符 1 token。
    - Qwen / T5 类 SentencePiece：中文约 1 字 1 token，英文约 4 字符 1 token，
      对中文明显更友好，不能沿用 CLIP 的估法否则会误报超限。
    """
    chinese = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    rest = len(text) - chinese
    if encoder.startswith("Qwen") or encoder.startswith("T5"):
        return chinese + max(1, (rest + 2) // 4)
    return chinese * 2 + max(1, rest // 4)


def _token_limit_for_selected():
    """按当前选中模型的架构返回提示词 token 上限与编码器名。"""
    reg = GW.get_registry()
    with ACTIVE_LOCK:
        mid = SELECTED["model_id"]
    token_max, encoder = 77, "CLIP"
    if mid:
        _, arch_key = guess_arch_for(mid, reg)
        spec = (GW.archs.ARCHS.get(arch_key) or {})
        token_max = int(spec.get("token_max") or 77)
        encoder = spec.get("token_encoder") or "CLIP"
    return token_max, encoder


class GenerationHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        _cors(self)
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            _cors(self)
            self.end_headers()
            self.wfile.write(b"ok")
        elif path.startswith("/result/"):
            return self._result_image(urllib.parse.unquote(path[len("/result/"):]))
        elif path.startswith("/sdapi/v1/"):
            return self._sdapi_get(path)
        else:
            _send_json(self, 404, {"error": "not found"})

    def _sdapi_get(self, path):
        """SD WebUI GET 接口（酒馆启动时探测这些）。"""
        tail = path[len("/sdapi/v1/"):]
        if tail == "sd-models":
            return _send_json(self, 200, _sd_models())
        if tail == "samplers":
            return _send_json(self, 200, _sd_samplers())
        if tail == "schedulers":
            return _send_json(self, 200, _sd_schedulers())
        if tail == "options":
            return _send_json(self, 200, _sd_options())
        if tail == "progress":
            return _send_json(self, 200, dict(_SD_PROGRESS))
        if tail in ("versions", "cmd-flags"):
            return _send_json(self, 200, {})
        if tail == "interrupt":
            with ACTIVE_LOCK:
                for v in ACTIVE.values():
                    v["cancel"] = True
            GW.interrupt()
            return _send_json(self, 200, {})
        return _send_json(self, 404, {"error": "not found"})

    def _result_image(self, name):
        """生图结果的高质量直链：原始 PNG → WebP（保留 alpha / q95）。

        App 生图完成后按 image_url 走二进制下载，避免 base64 膨胀 33%、
        也绕开 SSE 单行文本对大图的限制。文件名可复用到缓存，强缓存头省流量。
        """
        if not name or "/" in name or "\\" in name or ".." in name:
            return _send_json(self, 400, {"error": "bad name"})
        # 格式只看显式查询参数，绝不能从文件名后缀猜——ComfyUI 产物都叫 .png，
        # 那样会全部退化成 PNG，WebP 优化等于没做。
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        fmt = "png" if (query.get("format", ["webp"])[0].lower() == "png") else "webp"

        def produce():
            raw = GW.fetch_output_image(name)
            value = _encode_result(raw, fmt)
            GW.log("info", "ld", "结果图编码 %s %dx%d %dKB (%s)" %
                   (name[:40], value[2], value[3], len(value[0]) // 1024,
                    "无损" if value[4] else "q95"))
            return value

        try:
            data, mime, ow, oh, has_alpha = _memo_result((name, fmt), produce)
        except Exception as e:
            GW.log("error", "ld", "结果图编码失败 %s: %s" % (name[:40], e))
            return _send_json(self, 500, {"error": str(e)[:200]})

        total = len(data)
        # 断点续传 / 分片并行：解析 Range: bytes=start-end。
        # 异网丢包时只需重下失败的那一片，而不是整张图重来。
        range_header = self.headers.get("Range", "")
        start, end = 0, total - 1
        is_partial = False
        if range_header.startswith("bytes="):
            try:
                spec = range_header[6:].split(",")[0].strip()
                if "-" in spec:
                    s, _, e = spec.partition("-")
                    if s == "":
                        # bytes=-500 表示最后 500 字节
                        suffix = int(e)
                        start = max(0, total - suffix)
                        end = total - 1
                    else:
                        start = int(s)
                        end = int(e) if e.strip() else total - 1
                    start = max(0, min(start, total - 1))
                    end = max(start, min(end, total - 1))
                    is_partial = True
            except (ValueError, TypeError):
                start, end, is_partial = 0, total - 1, False

        body = data[start:end + 1]
        self.send_response(206 if is_partial else 200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        if is_partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.send_header("X-Result-Width", str(ow))
        self.send_header("X-Result-Height", str(oh))
        _cors(self)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/sdapi/v1/"):
            return self._sdapi_post(path)
        if path == "/tokenize":
            body = _read_json(self)
            text = body.get("prompt") or ""
            token_max, encoder = _token_limit_for_selected()
            count = _estimate_tokens(text, encoder)
            return _send_json(self, 200, {
                "count": count, "max_length": token_max,
                # App 字段：overflowOffset 也是 UTF-16 下标，这里给 token 超额量，
                # 仅用于高亮提示；语义与 App 原 CLIP 版本保持一致。
                "overflow_offset": count - token_max if count > token_max else -1,
                "encoder": encoder,
            })
        if path == "/upscale":
            return self._upscale()
        if path == "/generate":
            return self._generate()
        return _send_json(self, 404, {"error": "not found"})

    def _sdapi_post(self, path):
        """SD WebUI POST 接口：txt2img / img2img / options / interrupt。"""
        tail = path[len("/sdapi/v1/"):]
        if tail in ("txt2img", "img2img"):
            try:
                body = _read_json(self)
            except Exception as e:
                return _send_json(self, 400, {"error": "bad json: %s" % e})
            code, obj = _sd_txt2img(body)
            return _send_json(self, code, obj)
        if tail == "options":
            try:
                body = _read_json(self)
            except Exception:
                return _send_json(self, 400, {"error": "bad json"})
            ok = _sd_apply_options(body)
            return _send_json(self, 200 if ok else 404,
                              {} if ok else {"error": "模型不存在"})
        if tail == "interrupt":
            with ACTIVE_LOCK:
                for v in ACTIVE.values():
                    v["cancel"] = True
            GW.interrupt()
            return _send_json(self, 200, {})
        return _send_json(self, 404, {"error": "not found"})

    # -------------------- 放大 --------------------
    def _upscale(self):
        w = int(self.headers.get("X-Image-Width", "512") or 512)
        h = int(self.headers.get("X-Image-Height", "512") or 512)
        up_path = self.headers.get("X-Upscaler-Path", "") or ""
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            from PIL import Image
            if len(raw) < w * h * 3:
                raise ValueError("RGB 数据不足：%d < %d" % (len(raw), w * h * 3))
            im = Image.frombytes("RGB", (w, h), raw[:w * h * 3])
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            png = buf.getvalue()
            name = GW.upload_image("_ld_up_%s.png" % uuid_hex(), png)
            reg = GW.get_registry()
            up_model = up_path if up_path in (reg.get("upscalers") or []) else ""
            if not up_model and (reg.get("upscalers") or []):
                up_model = reg["upscalers"][0]
            with ACTIVE_LOCK:
                mid = SELECTED["model_id"]
            kind = "dit" if mid in (reg.get("diffusion_models") or []) else "checkpoint"
            arch_key = GW.archs.guess_arch(mid, kind) if mid else "sd15"
            wf, meta = GW.archs.build_upscale(
                arch_key, mid if mid and up_model else "", name,
                upscale_model=up_model, scale=2.0, mode="ultimate" if up_model else "simple",
                steps=12, denoise=0.35,
            )
            pid = GW.submit_workflow(wf, GW.GATEWAY_CLIENT_ID)
            state, images, _ = GW.wait_job(pid, 300)
            if state != "success" or not images:
                raise RuntimeError("放大失败: %s" % state)
            result = GW.fetch_output_image(images[0]["filename"])
            with Image.open(io.BytesIO(result)) as out:
                rgb = out.convert("RGB")
                jbuf = io.BytesIO()
                # 放大图是二进制直传（无 base64 膨胀），q95 保画质；
                # 保持 JPEG 以兼容 App 端 upscaled_temp_*.jpg 的扩展名假设。
                rgb.save(jbuf, format="JPEG", quality=95, optimize=True, progressive=True)
                jpeg = jbuf.getvalue()
                ow, oh = rgb.size
            GW.log("info", "ld", "放大完成 %dx%d → %dx%d (%d KB)" % (w, h, ow, oh, len(jpeg) // 1024))
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpeg)))
            self.send_header("X-Image-Width", str(ow))
            self.send_header("X-Image-Height", str(oh))
            _cors(self)
            self.end_headers()
            self.wfile.write(jpeg)
        except Exception as e:
            GW.log("error", "ld", "放大失败: %s: %s" % (type(e).__name__, str(e)[:200]))
            _send_json(self, 500, {"error": str(e)[:300]})

    # -------------------- 生成 --------------------
    def _generate(self):
        _t_gen_recv = time.time()
        body = _read_json(self)
        prompt = body.get("prompt") or ""
        negative = body.get("negative_prompt") or ""
        steps = int(float(body.get("steps") or 20))
        cfg = float(body.get("cfg") or 7)
        width = int(body.get("width") or 1024)
        height = int(body.get("height") or 1024)
        seed = body.get("seed")
        try:
            seed = int(seed) if seed is not None else 0
        except (TypeError, ValueError):
            seed = 0
        # ComfyDream: App 的「显示生成过程」开关。关闭时手机端不接收中间预览
        # 图（仍推进度数字），过程画面改由 ComfyUI 网页端自行显示。
        show_process = bool(body.get("show_diffusion_process", False))
        with ACTIVE_LOCK:
            mid = SELECTED["model_id"]
        if not mid:
            return _send_json(self, 422, {"error": "未选择模型"})
        # 提交流用缓存优先：ComfyUI 忙时刷新 object_info 会阻塞几十秒，
        # 而生成只需要架构/采样器清单，用上一轮缓存完全够用。
        reg = GW.get_registry(cache_only=True) or GW.get_registry()
        arch_key = (reg.get("archs") or {}).get(mid, {}).get("arch") or ""
        if not arch_key:
            _, arch_key = guess_arch_for(mid, reg)
        LD_SCHED_MAP = globals()["LD_SCHED_MAP"]
        raw_sched = (body.get("scheduler") or "dpm").lower()
        spec = GW.archs.ARCHS.get(arch_key) or {}
        info = (reg.get("archs") or {}).get(arch_key) or {}
        def_sampler = info.get("sampler") or spec.get("sampler") or "euler"
        def_scheduler = info.get("scheduler") or spec.get("scheduler") or "normal"

        if "|" in raw_sched:
            # ComfyDream 高级设置传 "sampler|scheduler"（KSampler 完整清单）：
            # 两个维度都原样写进 KSampler 节点；任一维不在当前支持列表就用架构默认。
            s_name, c_name = raw_sched.split("|", 1)
            sampler = s_name if s_name in set(_comfy_samplers()) else def_sampler
            scheduler = c_name if c_name in set(_comfy_schedulers()) else def_scheduler
        else:
            # 旧 LD 调度器 id（dpm/euler/lcm + karras）：先按映射翻译，
            # 若正是架构默认则用架构专用 sampler/scheduler（turbo/dit 等）。
            sampler, scheduler = LD_SCHED_MAP.get(raw_sched, ("euler", "normal"))
            default_ld = _scheduler_to_ld(def_sampler, def_scheduler)
            if raw_sched == default_ld:
                sampler = def_sampler
                scheduler = def_scheduler

        # LoRA / VAE / 文本编码器（Local Dream 高级设置里传过来）
        # App 传的是 "文件:强度,文件:强度" 字符串，解析成 dict 让网关注入强度
        loras = body.get("loras") or []
        if isinstance(loras, str):
            parsed = []
            for part in loras.split(","):
                part = part.strip()
                if not part:
                    continue
                if ":" in part:
                    name, _, w = part.rpartition(":")
                    try:
                        strength = float(w)
                    except ValueError:
                        name, strength = part, 1.0
                    parsed.append({"name": name.strip(), "strength_model": strength})
                else:
                    parsed.append({"name": part})
            loras = parsed
        vae = body.get("vae") or ""
        text_encoder = body.get("text_encoder") or body.get("text_encoders") or ""
        clip_type = body.get("clip_type") or ""

        init_image = None
        img_b64 = body.get("image")
        if img_b64:
            try:
                if img_b64.startswith("data:"):
                    img_b64 = img_b64.split(",", 1)[1]
                # build_from_arch 的 init_image 字段接受 base64，内部会解码并上传
                init_image = img_b64
            except Exception as e:
                GW.log("warn", "ld", "图生图图片处理失败，转文生图: %s" % e)

        payload = {
            "model": mid, "arch": arch_key,
            "prompt": prompt, "negative_prompt": negative,
            "steps": steps, "cfg": cfg, "seed": seed,
            "width": width, "height": height,
            "sampler": sampler, "scheduler": scheduler,
            "batch_size": 1,
            "filename_prefix": "localdream",
        }
        if loras:
            payload["loras"] = loras
        if vae:
            payload["vae"] = vae
        if text_encoder:
            payload["text_encoder"] = text_encoder
        if clip_type:
            payload["clip_type"] = clip_type
        if init_image:
            payload["init_image"] = init_image
            payload["denoise"] = float(body.get("denoise_strength") or 0.6)

        try:
            wf, meta, solved = GW.build_from_arch(payload, reg)
            pid = GW.submit_workflow(wf, GW.GATEWAY_CLIENT_ID)
            GW.record_history(pid, payload, solved, meta)
            GW.log("info", "ld", "提交耗时 %.1fs（收到请求->ComfyUI 已受理）" %
                   (time.time() - _t_gen_recv))
        except Exception as e:
            GW.log("error", "ld", "提交失败: %s: %s" % (type(e).__name__, str(e)[:300]))
            return _send_json(self, 422, {"error": str(e)[:300]})

        with ACTIVE_LOCK:
            ACTIVE[pid] = {"model_id": mid, "cancel": False}

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        _cors(self)
        self.end_headers()

        total = max(1, int(solved.get("steps") or steps))
        last_step = -1
        done = False
        started = time.time()
        while time.time() - started < 900 and not done:
            # ComfyDream: 用户取消后立刻退出，不等 history/超时。
            # /sdapi/v1/interrupt 和 /stop 会置 ACTIVE.cancel 并中断 ComfyUI；
            # ComfyUI 回 execution_interrupted 后 stage 变 canceled。
            with ACTIVE_LOCK:
                if ACTIVE.get(pid, {}).get("cancel"):
                    break
            pr = GW.get_progress(pid)
            st = pr.get("stage") or ""
            if st == "canceled":
                break
            if st == "sampling":
                step = int(pr.get("value") or 0)
                tsteps = int(pr.get("max") or 0) or total
                if step != last_step:
                    last_step = step
                    # 中间预览（ComfyUI latent2rgb/TAESD）从进度通道缓存里取，
                    # 塞进 SSE 让手机边采样边看到画面；异网下体感从"黑屏几十秒"
                    # 变成"秒级出图、逐步清晰"。
                    # 异网节流：每帧预览 ~50KB base64，20 步全推会超过 1MB，
                    # 比成图还大。限定最多推 8 帧、且至少隔 2 步，其余只推进度数字。
                    preview_stride = max(2, tsteps // 8)
                    preview = ""
                    # 只在 App 开启「显示生成过程」时把预览图推给手机；
                    # 关闭时仍推进度数字（step/total），但 image 留空，过程
                    # 画面由 ComfyUI 网页端显示（预览帧已改为广播）。
                    if show_process and (step % preview_stride == 0 or step >= tsteps - 1):
                        preview = pr.get("preview") or ""
                    if not self._sse("progress", {
                            "step": step, "total_steps": tsteps,
                            "image": preview,
                            "format": pr.get("preview_format") or "jpeg"}):
                        break
            elif st == "done":
                if not self._sse("progress", {"step": total, "total_steps": total}):
                    break
            entry = None
            try:
                entry = GW.read_history(pid)
            except Exception:
                pass
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    msg = json.dumps(status, ensure_ascii=False)[:300]
                    self._sse("error", {"message": msg})
                    GW.finalize_history(pid, status="error")
                    done = True
                    break
                if status.get("completed") or status.get("status_str") == "success":
                    images = GW.collect_images(entry)
                    if images:
                        try:
                            fname = images[0]["filename"]
                            raw = GW.fetch_output_image(fname)
                            # 高清结果：App 收到 image_url 后单独走 HTTP 下载，
                            # 无 base64 膨胀、无 SSE 单行阻塞，画质接近原图。
                            result, mime, ow, oh, has_alpha = _encode_result(raw, "webp")
                            # 内嵌缩略图：仅用于即时显示与旧版 App 回退。
                            thumb = _encode_thumb(raw, 768, 82)
                            b64 = base64.b64encode(thumb).decode("ascii")
                            host = self.headers.get("Host", "127.0.0.1:%d" % GENERATION_PORT)
                            quoted = urllib.parse.quote(fname)
                            image_url = "http://%s/result/%s" % (host, quoted)
                            # 电脑侧真实生图耗时（SSE 建立 -> 出图编码完成），
                            # 回报给 App 用于拆分"生成"与"传输"两段耗时，
                            # 避免把网络往返算进生成时间。
                            gen_ms = int((time.time() - started) * 1000)
                            self._sse("complete", {
                                "image": b64, "format": "webp",
                                "image_url": image_url,
                                "mime": mime,
                                "seed": solved.get("seed") or seed,
                                "width": ow, "height": oh,
                                "channels": 4 if has_alpha else 3,
                                "full_bytes": len(result),
                                "thumb_bytes": len(thumb),
                                "gen_ms": gen_ms,
                            })
                            GW.finalize_history(pid, [i.get("filename") for i in images],
                                                time.time() - started, "success")
                            GW.log("info", "ld", "完成 %s %dx%d %.1fs 高清%dKB/缩略%dKB" %
                                   (pid[:8], ow, oh, time.time() - started,
                                    len(result) // 1024, len(thumb) // 1024))
                        except Exception as e:
                            self._sse("error", {"message": "取图失败: %s" % e})
                    done = True
                    break
            time.sleep(0.35)

        if not done:
            # 用户取消 / 连接断开 / 超时：中断 ComfyUI，避免后台继续烧显存。
            with ACTIVE_LOCK:
                user_cancel = bool(ACTIVE.get(pid, {}).get("cancel"))
            reason = "用户取消" if user_cancel else "断开/超时"
            ok = GW.interrupt()
            try:
                GW.finalize_history(pid, status="canceled")
            except Exception:
                pass
            GW.log("info", "ld", "%s %s，中断ComfyUI=%s" % (pid[:8], reason, ok))
        with ACTIVE_LOCK:
            ACTIVE.pop(pid, None)
        try:
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except Exception:
            pass

    def _sse(self, kind, payload):
        obj = dict(payload)
        obj["type"] = kind
        line = ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
        try:
            self.wfile.write(line)
            self.wfile.flush()
            return True
        except Exception:
            return False


def guess_arch_for(name, reg):
    kind = "dit" if name in (reg.get("diffusion_models") or []) else "checkpoint"
    return kind, GW.archs.guess_arch(name, kind)


def uuid_hex():
    import uuid
    return uuid.uuid4().hex[:8]


def start_servers():
    control = ThreadingHTTPServer(("0.0.0.0", CONTROL_PORT), ControlHandler)
    generation = ThreadingHTTPServer(("0.0.0.0", GENERATION_PORT), GenerationHandler)
    print("Local Dream 桥接已启动: 控制 %d · 生成 %d (v%s)" %
          (CONTROL_PORT, GENERATION_PORT, BRIDGE_VERSION), flush=True)
    GW.log("info", "ld", "桥接启动 控制%d 生成%d v%s" % (CONTROL_PORT, GENERATION_PORT, BRIDGE_VERSION))
    import threading
    threading.Thread(target=control.serve_forever, daemon=True, name="ld-control").start()
    threading.Thread(target=generation.serve_forever, daemon=True, name="ld-generation").start()
    return control, generation
