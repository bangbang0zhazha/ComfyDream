# -*- coding: utf-8 -*-
"""
模型架构预设与文生图工作流构建。

每个架构声明自己的加载链：
  checkpoint  -> CheckpointLoaderSimple（模型+CLIP+VAE 一体）
  dit         -> UNETLoader / MOSS 专用加载器 + 独立 CLIPLoader + VAELoader

默认参数按官方推荐填写，可在请求里逐个覆盖。
"""
import re

# ---------------------------------------------------------------- 常用负向词
NEG_SD = "lowres, bad anatomy, bad hands, extra digit, fewer digits, watermark, text, jpeg artifacts, worst quality, low quality"
NEG_ANIMA = "worst quality, low quality, score_1, score_2, score_3, blurry, jpeg artifacts, sepia"
NEG_MOSS = ""

# ---------------------------------------------------------------- 尺寸预设
SIZES_SD = [
    [512, 512, "1:1"],
    [768, 768, "1:1"],
    [640, 960, "2:3"],
    [832, 1216, "2:3"],
    [1216, 832, "3:2"],
]
SIZES_ANIMA = [
    [1024, 1024, "1:1"],
    [832, 1216, "2:3"],
    [1216, 832, "3:2"],
    [768, 1024, "3:4"],
    [1024, 768, "4:3"],
]
SIZES_MOSS = [
    [1024, 1024, "1:1"],
    [1280, 768, "5:3"],
    [768, 1280, "3:5"],
    [1152, 896, "9:7"],
    [896, 1152, "7:9"],
]
SIZES_QWEN = [
    [1328, 1328, "1:1"],
    [1664, 928, "16:9"],
    [928, 1664, "9:16"],
    [1472, 1104, "4:3"],
    [1104, 1472, "3:4"],
]
SIZES_ZIMAGE = [
    [1024, 1024, "1:1"],
    [832, 1216, "2:3"],
    [1216, 832, "3:2"],
    [768, 1344, "9:16"],
    [1344, 768, "16:9"],
]

# ---------------------------------------------------------------- 架构预设
ARCHS = {
    "sd15": {
        "label": "SD 1.5",
        "default_size": [512, 512],
        "kind": "checkpoint",
        # 文本编码器容量：CLIP ViT-L/14，位置表 77（实际可用约 75 token）
        "token_max": 77,
        "token_encoder": "CLIP-L",
        "loader": "CheckpointLoaderSimple",
        "latent": "EmptyLatentImage",
        "steps": 25,
        "cfg": 7.0,
        "sampler": "euler",
        "scheduler": "normal",
        "cfg_max": 15,
        "size_step": 8,
        "sizes": SIZES_SD,
        "negative": NEG_SD,
        "lora_model_only": False,
    },
    "sdxl": {
        "label": "SDXL / Illustrious",
        "default_size": [832, 1216],
        "kind": "checkpoint",
        # 双 CLIP（CLIP-L + OpenCLIP BigG），各 77 token，ComfyUI 两路拼接
        "token_max": 154,
        "token_encoder": "CLIP-L + CLIP-G",
        "loader": "CheckpointLoaderSimple",
        "latent": "EmptyLatentImage",
        "steps": 28,
        "cfg": 5.0,
        "sampler": "euler",
        "scheduler": "normal",
        "cfg_max": 12,
        "size_step": 8,
        "sizes": SIZES_SD,
        "negative": NEG_SD,
        "lora_model_only": False,
    },
    "anima": {
        "label": "Anima（Base / Aesthetic）",
        "default_size": [832, 1216],
        "kind": "dit",
        # ComfyUI 单条 CLIPTextEncode 的实际窗口；Qwen3 tokenizer 配置很长，
        # 但编码节点仍按 ~512 分块，取 512 作为提示上限。
        "token_max": 512,
        "token_encoder": "Qwen3",
        "model_loader": "UNETLoader",
        "model_loader_inputs": {"weight_dtype": "default"},
        "clip_loader": "CLIPLoader",
        "clip_loader_inputs": {"type": "stable_diffusion", "device": "default"},
        "clip_candidates": ["qwen_3_06b_base.safetensors"],
        "vae_candidates": ["qwen_image_vae.safetensors"],
        "latent": "EmptyLatentImage",
        "sampling": None,
        "steps": 30,
        "cfg": 4.0,
        "sampler": "er_sde",
        "scheduler": "simple",
        "cfg_max": 8,
        "size_step": 8,
        "sizes": SIZES_ANIMA,
        "negative": NEG_ANIMA,
        "lora_model_only": True,
    },
    "anima_turbo": {
        "label": "Anima Turbo（8 步）",
        "default_size": [832, 1216],
        "kind": "dit",
        "token_max": 512,
        "token_encoder": "Qwen3",
        "model_loader": "UNETLoader",
        "model_loader_inputs": {"weight_dtype": "default"},
        "clip_loader": "CLIPLoader",
        "clip_loader_inputs": {"type": "stable_diffusion", "device": "default"},
        "clip_candidates": ["qwen_3_06b_base.safetensors"],
        "vae_candidates": ["qwen_image_vae.safetensors"],
        "latent": "EmptyLatentImage",
        "sampling": None,
        "steps": 8,
        "cfg": 1.0,
        "sampler": "er_sde",
        "scheduler": "simple",
        "cfg_max": 5,
        "size_step": 8,
        "sizes": SIZES_ANIMA,
        "negative": NEG_ANIMA,
        "lora_model_only": True,
    },
    "moss_image": {
        "label": "MOSS-Image（对照 moss-image 工作流）",
        "default_size": [1024, 1024],
        "kind": "dit",
        # Qwen3.5 tokenizer（配置 262144），ComfyUI 编码节点按 ~512 分块
        "token_max": 512,
        "token_encoder": "Qwen3.5",
        # 用户工作流用的是 DiffusionModelLoaderKJ（KJNodes）
        "model_loader": "DiffusionModelLoaderKJ",
        "model_input": "model_name",
        "model_loader_inputs": {
            "weight_dtype": "default",
            "compute_dtype": "default",
            "patch_cublaslinear": False,
            "sage_attention": "disabled",
            "enable_fp16_accumulation": False,
        },
        "clip_loader": "CLIPLoader",
        # 工作流里 CLIPLoader 的 type 是 stable_diffusion，不是 moss_image
        "clip_loader_inputs": {"type": "stable_diffusion", "device": "default"},
        "clip_candidates": [
            "qwen3.5_9b_w4a8_gptq.safetensors",
            "qwen3.5_9b_int8_convrot.safetensors",
        ],
        "vae_candidates": ["flux2-vae_small.safetensors", "flux2-vae.safetensors"],
        "latent": "EmptyFlux2LatentImage",
        # 工作流里 KSampler 直连加载器；ModelSamplingSD3 与 SkipLayerGuidance 是悬空节点
        "sampling": None,
        "steps": 50,
        "cfg": 3.0,
        "sampler": "euler",
        "scheduler": "sgm_uniform",
        "cfg_max": 8,
        "size_step": 16,
        "sizes": SIZES_MOSS,
        "negative": NEG_MOSS,
        "lora_model_only": True,
    },
    "qwen_image": {
        "label": "Qwen-Image",
        "default_size": [1328, 1328],
        "kind": "dit",
        # Qwen2.5-VL tokenizer，长上下文；编码节点按 ~512 分块
        "token_max": 512,
        "token_encoder": "Qwen2.5-VL",
        "model_loader": "UNETLoader",
        "model_loader_inputs": {"weight_dtype": "default"},
        "clip_loader": "CLIPLoader",
        "clip_loader_inputs": {"type": "qwen_image", "device": "default"},
        "clip_candidates": [
            "qwen_2.5_vl_7b_fp8_scaled.safetensors",
            "qwen_2.5_vl_7b.safetensors",
        ],
        "vae_candidates": ["qwen_image_vae.safetensors"],
        "latent": "EmptySD3LatentImage",
        "sampling": {"node": "ModelSamplingAuraFlow", "inputs": {"shift": 3.1}},
        "steps": 20,
        "cfg": 2.5,
        "sampler": "euler",
        "scheduler": "simple",
        "cfg_max": 8,
        "size_step": 16,
        "sizes": SIZES_QWEN,
        "negative": NEG_SD,
        "lora_model_only": True,
        # Qwen-Image 图生图默认走 edit 工作流：正向条件用带参考图的
        # TextEncodeQwenImageEdit，把原图作为视觉参考注入，而不是普通
        # CLIPTextEncode + VAEEncode 的纯重绘。
        "edit_cond_node": "TextEncodeQwenImageEdit",
    },
    "z_image_turbo": {
        "label": "Z-Image Turbo（8 步）",
        "default_size": [1024, 1024],
        "kind": "dit",
        # Lumina2 / Qwen3 tokenizer，长上下文；编码节点按 ~512 分块
        "token_max": 512,
        "token_encoder": "Qwen3 (Lumina2)",
        "model_loader": "UNETLoader",
        "model_loader_inputs": {"weight_dtype": "default"},
        "clip_loader": "CLIPLoader",
        "clip_loader_inputs": {"type": "lumina2", "device": "default"},
        "clip_candidates": ["qwen_3_4b.safetensors"],
        "vae_candidates": ["ae.safetensors"],
        "latent": "EmptySD3LatentImage",
        "sampling": None,
        "steps": 8,
        "cfg": 1.0,
        "sampler": "res_multistep",
        "scheduler": "simple",
        "cfg_max": 5,
        "size_step": 16,
        "sizes": SIZES_ZIMAGE,
        "negative": NEG_SD,
        "lora_model_only": True,
    },
    "z_image": {
        "label": "Z-Image（Base）",
        "default_size": [1024, 1024],
        "kind": "dit",
        "token_max": 512,
        "token_encoder": "Qwen3 (Lumina2)",
        "model_loader": "UNETLoader",
        "model_loader_inputs": {"weight_dtype": "default"},
        "clip_loader": "CLIPLoader",
        "clip_loader_inputs": {"type": "lumina2", "device": "default"},
        "clip_candidates": ["qwen_3_4b.safetensors"],
        "vae_candidates": ["ae.safetensors"],
        "latent": "EmptySD3LatentImage",
        "sampling": None,
        "steps": 30,
        "cfg": 4.0,
        "sampler": "euler",
        "scheduler": "simple",
        "cfg_max": 8,
        "size_step": 16,
        "sizes": SIZES_ZIMAGE,
        "negative": NEG_SD,
        "lora_model_only": True,
    },
}

DIT_KEYS = [k for k, v in ARCHS.items() if v["kind"] == "dit"]


def guess_arch(name, kind="dit"):
    """按文件名推断架构，推断不出来时给一个安全默认。"""
    low = (name or "").lower()
    if kind == "checkpoint":
        if any(t in low for t in ("illustrious", "noob", "pony", "xl", "sd_xl", "animagine")):
            return "sdxl"
        return "sd15"
    if "moss" in low:
        return "moss_image"
    if "anima" in low:
        return "anima_turbo" if "turbo" in low else "anima"
    if "z_image" in low or "zimage" in low:
        return "z_image_turbo" if "turbo" in low else "z_image"
    if "qwen" in low:
        return "qwen_image"
    if "flux" in low:
        return "qwen_image"
    return "sd15"


def pick_file(candidates, available):
    """按优先级挑第一个本地存在的文件。"""
    if not candidates or not available:
        return None
    low = {str(n).lower(): n for n in available}
    for cand in candidates:
        if cand in available:
            return cand
        hit = low.get(str(cand).lower())
        if hit:
            return hit
    return None


def pick_auto_lora(spec, loras):
    """为需要蒸馏 LoRA 的架构挑出默认 LoRA。"""
    rule = spec.get("auto_lora")
    if not rule or not loras:
        return None
    hit = pick_file(rule.get("candidates"), loras)
    if hit:
        return hit
    words = [w.lower() for w in rule.get("match", [])]
    if not words:
        return None
    for name in loras:
        low = str(name).lower()
        if all(w in low for w in words):
            return name
    return None


def _clip_encode(nodes, width, height, batch_size, latent):
    nodes["7"] = {"class_type": latent, "inputs": {"width": width, "height": height, "batch_size": batch_size}}


def build_graph(arch_key, model, prompt, negative, seed, steps, cfg, sampler, scheduler,
                width, height, batch_size=1, filename_prefix="api_generate",
                vae=None, text_encoder=None, clip_type=None, shift=None,
                loras=None, lora_model_only=None, available_loras=None, use_auto_lora=True,
                init_image=None, denoise=None):
    """按架构拼一张 ComfyUI API 格式工作流，返回 (workflow, meta)。"""
    if arch_key not in ARCHS:
        raise ValueError("未知架构 %s，可选: %s" % (arch_key, ", ".join(ARCHS)))
    spec = ARCHS[arch_key]
    nodes = {}
    meta = {"arch": arch_key, "model": model, "vae": None, "text_encoder": None, "sampler": sampler, "scheduler": scheduler}

    if spec["kind"] == "checkpoint":
        nodes["1"] = {"class_type": spec["loader"], "inputs": {"ckpt_name": model}}
        model_ref, clip_ref, vae_ref = ["1", 0], ["1", 1], ["1", 2]
        if vae:
            nodes["3"] = {"class_type": "VAELoader", "inputs": {"vae_name": vae}}
            vae_ref = ["3", 0]
            meta["vae"] = vae
        else:
            meta["vae"] = "内置"
    else:
        loader_inputs = dict(spec.get("model_loader_inputs") or {})
        loader_inputs[spec.get("model_input", "unet_name")] = model
        nodes["1"] = {"class_type": spec["model_loader"], "inputs": loader_inputs}
        clip_inputs = dict(spec.get("clip_loader_inputs") or {})
        if clip_type:
            clip_inputs["type"] = clip_type
        clip_file = text_encoder
        if not clip_file:
            raise ValueError("架构 %s 需要指定文本编码器（text_encoder）" % arch_key)
        clip_inputs["clip_name"] = clip_file
        nodes["2"] = {"class_type": spec["clip_loader"], "inputs": clip_inputs}
        if not vae:
            raise ValueError("架构 %s 需要指定 VAE（vae）" % arch_key)
        nodes["3"] = {"class_type": "VAELoader", "inputs": {"vae_name": vae}}
        model_ref, clip_ref, vae_ref = ["1", 0], ["2", 0], ["3", 0]
        meta["vae"] = vae
        meta["text_encoder"] = clip_file
        sampling = spec.get("sampling")
        if sampling:
            inputs = dict(sampling.get("inputs") or {})
            if shift is not None:
                inputs["shift"] = shift
            nodes["4"] = {"class_type": sampling["node"], "inputs": dict(inputs, model=model_ref)}
            model_ref = ["4", 0]
            meta["shift"] = inputs.get("shift")

    if init_image:
        # 图生图：照片 -> VAEEncode 当 latent，靠 denoise 控制改动幅度
        nodes["7"] = {"class_type": "LoadImage", "inputs": {"image": init_image}}
        nodes["7b"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["7", 0], "vae": vae_ref}}
        latent_ref = ["7b", 0]
        strength = 0.6 if denoise is None else max(0.0, min(1.0, float(denoise)))
    else:
        latent_ref = None
        strength = 1.0

    # 正向条件：Qwen-Image 等架构的图生图默认走 edit 工作流，把原图作为
    # 视觉参考注入 TextEncodeQwenImageEdit，而不是普通 CLIPTextEncode 重绘。
    edit_cond = spec.get("edit_cond_node") if init_image else None
    if edit_cond:
        nodes["5"] = {"class_type": edit_cond, "inputs": {
            "clip": clip_ref, "prompt": prompt, "vae": vae_ref, "image": ["7", 0],
        }}
        meta["mode"] = "edit"
    else:
        nodes["5"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": clip_ref, "text": prompt}}
    nodes["6"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": clip_ref, "text": negative or ""}}

    if latent_ref is None:
        _clip_encode(nodes, width, height, batch_size, spec["latent"])
        latent_ref = ["7", 0]
        strength = 1.0
    nodes["8"] = {"class_type": "KSampler", "inputs": {
        "model": model_ref, "positive": ["5", 0], "negative": ["6", 0], "latent_image": latent_ref,
        "seed": seed, "steps": steps, "cfg": cfg, "sampler_name": sampler,
        "scheduler": scheduler, "denoise": strength,
    }}
    nodes["9"] = {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": vae_ref}}
    nodes["10"] = {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": filename_prefix}}

    if lora_model_only is None:
        lora_model_only = spec.get("lora_model_only", True)

    chain = []
    if loras:
        for item in loras:
            if isinstance(item, str):
                item = {"name": item}
            name = item.get("name") or item.get("lora_name")
            if name:
                chain.append({
                    "name": name,
                    "strength_model": item.get("strength_model", item.get("strength", 1.0)),
                    "strength_clip": item.get("strength_clip", item.get("strength", 1.0)),
                })
    elif use_auto_lora and available_loras:
        auto = pick_auto_lora(spec, available_loras)
        if auto:
            chain.append({"name": auto, "strength_model": spec["auto_lora"].get("strength", 1.0),
                          "strength_clip": 1.0, "auto": True})

    if chain:
        next_id = 20
        for item in chain:
            nid = str(next_id)
            next_id += 1
            inputs = {"model": model_ref, "lora_name": item["name"],
                      "strength_model": float(item["strength_model"])}
            if not lora_model_only:
                inputs["clip"] = clip_ref
                inputs["strength_clip"] = float(item["strength_clip"])
            nodes[nid] = {
                "class_type": "LoraLoaderModelOnly" if lora_model_only else "LoraLoader",
                "inputs": inputs,
                "_meta": {"title": "LoRA"},
            }
            model_ref = [nid, 0]
            if not lora_model_only:
                clip_ref = [nid, 1]
        nodes["8"]["inputs"]["model"] = model_ref
        if not lora_model_only:
            nodes["5"]["inputs"]["clip"] = clip_ref
            nodes["6"]["inputs"]["clip"] = clip_ref
        meta["loras"] = [dict(name=c["name"], strength=float(c["strength_model"]),
                              auto=bool(c.get("auto"))) for c in chain]

    return nodes, meta


def snap_size(value, step):
    value = max(64, int(value))
    return max(step, (value // step) * step)


def slug(text):
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", str(text))[:40] or "image"


def build_upscale(arch_key, model, image_name, prompt="", negative="",
                  scale=2.0, upscale_model="", method="lanczos",
                  steps=12, cfg=None, sampler=None, scheduler=None,
                  denoise=0.35, seed=0, vae=None, text_encoder=None,
                  clip_type=None, tile=512, batch_size=1,
                  filename_prefix="upscale", mode="ultimate"):
    """LoadImage -> 放大 -> SaveImage。

    mode="simple"   只做像素放大（ImageScaleBy），秒出，不改内容；
    mode="ultimate" 走 UltimateSDUpscale（分块重绘），细节更多但要采样。
    """
    nodes = {}

    # 纯像素放大不需要任何模型，直接 LoadImage -> ImageScaleBy
    if mode == "simple":
        m = method if method in ("nearest-exact", "bilinear", "area", "bicubic", "lanczos") else "lanczos"
        nodes["20"] = {"class_type": "LoadImage", "inputs": {"image": image_name}}
        nodes["21"] = {"class_type": "ImageScaleBy",
                       "inputs": {"image": ["20", 0], "upscale_method": m,
                                  "scale_by": float(scale)}}
        nodes["30"] = {"class_type": "SaveImage",
                       "inputs": {"images": ["21", 0], "filename_prefix": filename_prefix}}
        return nodes, {"mode": "simple", "scale": float(scale), "upscale_model": ""}

    if arch_key not in ARCHS:
        raise ValueError("未知架构 %s" % arch_key)
    spec = ARCHS[arch_key]

    if spec["kind"] == "checkpoint":
        nodes["1"] = {"class_type": spec["loader"], "inputs": {"ckpt_name": model}}
        model_ref, clip_ref, vae_ref = ["1", 0], ["1", 1], ["1", 2]
        if vae:
            nodes["3"] = {"class_type": "VAELoader", "inputs": {"vae_name": vae}}
            vae_ref = ["3", 0]
    else:
        loader_inputs = dict(spec.get("model_loader_inputs") or {})
        loader_inputs[spec.get("model_input", "unet_name")] = model
        nodes["1"] = {"class_type": spec["model_loader"], "inputs": loader_inputs}
        clip_inputs = dict(spec.get("clip_loader_inputs") or {})
        if clip_type:
            clip_inputs["type"] = clip_type
        if not text_encoder:
            raise ValueError("架构 %s 需要文本编码器" % arch_key)
        clip_inputs["clip_name"] = text_encoder
        nodes["2"] = {"class_type": spec["clip_loader"], "inputs": clip_inputs}
        if not vae:
            raise ValueError("架构 %s 需要 VAE" % arch_key)
        nodes["3"] = {"class_type": "VAELoader", "inputs": {"vae_name": vae}}
        model_ref, clip_ref, vae_ref = ["1", 0], ["2", 0], ["3", 0]
        sampling = spec.get("sampling")
        if sampling:
            inputs = dict(sampling.get("inputs") or {})
            nodes["4"] = {"class_type": sampling["node"], "inputs": dict(inputs, model=model_ref)}
            model_ref = ["4", 0]

    nodes["20"] = {"class_type": "LoadImage", "inputs": {"image": image_name}}

    if mode == "simple" or not upscale_model:
        m = method if method in ("nearest-exact", "bilinear", "area", "bicubic", "lanczos") else "lanczos"
        nodes["21"] = {"class_type": "ImageScaleBy",
                       "inputs": {"image": ["20", 0], "upscale_method": m,
                                  "scale_by": float(scale)}}
        out = ["21", 0]
    else:
        nodes["5"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": clip_ref, "text": prompt or ""}}
        nodes["6"] = {"class_type": "CLIPTextEncode", "inputs": {"clip": clip_ref, "text": negative or ""}}
        nodes["21"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": upscale_model}}
        nodes["22"] = {"class_type": "UltimateSDUpscale", "inputs": {
            "image": ["20", 0], "model": model_ref, "positive": ["5", 0], "negative": ["6", 0],
            "vae": vae_ref, "upscale_by": float(scale), "seed": int(seed) or 1,
            "steps": int(steps), "cfg": float(cfg if cfg is not None else spec["cfg"]),
            "sampler_name": sampler or spec["sampler"],
            "scheduler": scheduler or spec["scheduler"],
            "denoise": float(denoise), "upscale_model": ["21", 0],
            "mode_type": "Linear", "tile_width": int(tile), "tile_height": int(tile),
            "mask_blur": 8, "tile_padding": 32, "seam_fix_mode": "None",
            "seam_fix_denoise": 1.0, "seam_fix_width": 64, "seam_fix_mask_blur": 8,
            "seam_fix_padding": 16, "force_uniform_tiles": True, "tiled_decode": False,
            "batch_size": max(1, int(batch_size)),
        }}
        out = ["22", 0]

    nodes["30"] = {"class_type": "SaveImage",
                   "inputs": {"images": out, "filename_prefix": filename_prefix}}
    meta = {"mode": "ultimate" if out[0] == "22" else "simple", "scale": float(scale),
            "upscale_model": upscale_model or "", "arch": arch_key, "model": model}
    return nodes, meta
