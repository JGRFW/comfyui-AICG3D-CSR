# -*- coding: utf-8 -*-
"""⑤ 场景合成器（抠像换景）

为什么需要这个节点（同种子五组实测结论，2026-11-30）：
  H3 ref2va 的 <Video 1> 参考携带完整外观（含环境），124 帧原环境的 token 权重
  碾压任何单张场景图——实测换措辞/步数/参考尺寸/去掉干扰参考共四种组合，
  环境迁移全部失败。所以"只换场景"不走生成路线，走抠像合成路线：
  前景成片（人物正确，来自 ①→④ 链或任意视频）→ 人形抠像 → 合成到场景图上
  → 边缘羽化 + 光晕融合 + 接触阴影 → 输出带音轨的成片。
"""
import os
import time
from fractions import Fraction

import numpy as np
import torch
import cv2
import folder_paths

from comfy_api.latest import io, InputImpl, Types

from .common import StageTimer, report_progress

MATTE_MODELS = [
    "BiRefNet-RMBG2.0(高精度·推荐)",
    "u2net_human_seg(人形·快)",
    "isnet-anime(动漫二次元)",
    "isnet-general-use(通用)",
    "u2net(通用·含物品)",
]
_MODEL_KEYS = {
    MATTE_MODELS[0]: "birefnet",
    MATTE_MODELS[1]: "u2net_human_seg",
    MATTE_MODELS[2]: "isnet-anime",
    MATTE_MODELS[3]: "isnet-general-use",
    MATTE_MODELS[4]: "u2net",
}

_REMBG_SESSIONS = {}
_BIREFNET_STATE = {"model": None, "device": None, "transform": None}


def _get_rembg_session(key):
    if key not in _REMBG_SESSIONS:
        from rembg import new_session
        try:
            _REMBG_SESSIONS[key] = new_session(key, providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
        except TypeError:
            _REMBG_SESSIONS[key] = new_session(key)
    return _REMBG_SESSIONS[key]


def _get_birefnet():
    """加载本地缓存的 RMBG-2.0 (BiRefNet)：models/RMBG/RMBG-2.0/。"""
    if _BIREFNET_STATE["model"] is not None:
        return _BIREFNET_STATE
    import importlib.util
    import sys
    from safetensors.torch import load_file
    from torchvision import transforms as T
    base = os.path.join(folder_paths.models_dir, "RMBG", "RMBG-2.0")
    config_path = os.path.join(base, "BiRefNet_config.py")
    model_path = os.path.join(base, "birefnet.py")
    weights_path = os.path.join(base, "model.safetensors")
    for f in (config_path, model_path, weights_path):
        if not os.path.exists(f):
            raise RuntimeError("BiRefNet RMBG-2.0 模型文件缺失（%s）。请改用 u2net_human_seg，"
                               "或把 RMBG-2.0 模型放到 models/RMBG/RMBG-2.0/。" % base)
    spec = importlib.util.spec_from_file_location("BiRefNet_config_csr", config_path)
    cfg = importlib.util.module_from_spec(spec)
    sys.modules["BiRefNet_config_csr"] = cfg
    spec.loader.exec_module(cfg)
    spec2 = importlib.util.spec_from_file_location("birefnet_csr", model_path)
    mod = importlib.util.module_from_spec(spec2)
    sys.modules["birefnet_csr"] = mod
    src = open(model_path, "r", encoding="utf-8").read().replace("from .BiRefNet_config", "from BiRefNet_config_csr")
    exec(compile(src, model_path, "exec"), mod.__dict__)
    model = mod.BiRefNet(cfg.BiRefNetConfig())
    model.load_state_dict(load_file(weights_path))
    model.eval()
    try:
        torch.set_float32_matmul_precision("high")
    except Exception:
        pass
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model.to(device)
    _BIREFNET_STATE.update(
        model=model, device=device,
        transform=T.Compose([
            T.Resize((1024, 1024), interpolation=T.InterpolationMode.BICUBIC),
            T.ToTensor(),
            T.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
        ]),
    )
    return _BIREFNET_STATE


def _matte_mask(pil_img, model_key):
    """返回 [0,1] float32 mask（H,W）。"""
    if model_key == "birefnet":
        st = _get_birefnet()
        t = st["transform"](pil_img).unsqueeze(0).to(st["device"]).float()
        with torch.no_grad():
            preds = st["model"](t)
            pred = preds[-1].sigmoid().cpu()[0].squeeze()
        from torchvision import transforms as T
        from PIL import Image as _PILImage
        mask = T.ToPILImage()(pred).resize(pil_img.size, _PILImage.BICUBIC)
        return np.asarray(mask, np.float32) / 255.0
    from rembg import remove
    mask = remove(pil_img, session=_get_rembg_session(model_key), only_mask=True)
    return np.asarray(mask, np.float32) / 255.0


def _scene_cover(scene_rgb, w, h):
    """场景图 cover 裁切到画布尺寸，不拉伸。"""
    sh, sw = scene_rgb.shape[:2]
    scale = max(w / sw, h / sh)
    nw, nh = max(w, int(round(sw * scale))), max(h, int(round(sh * scale)))
    big = cv2.resize(scene_rgb, (nw, nh), interpolation=cv2.INTER_LANCZOS4)
    x0 = (nw - w) // 2
    y0 = (nh - h) // 2
    return big[y0:y0 + h, x0:x0 + w].copy()


def _place(fg_rgb, alpha, w, h, scale, ax, ay):
    """按缩放/锚点把前景与 alpha 放到画布坐标系，返回同尺寸数组与有效偏移。"""
    if abs(scale - 1.0) > 1e-3:
        nw = max(8, int(round(w * scale)))
        nh = max(8, int(round(h * scale)))
        fg_rgb = cv2.resize(fg_rgb, (nw, nh), interpolation=cv2.INTER_LANCZOS4)
        alpha = cv2.resize(alpha, (nw, nh), interpolation=cv2.INTER_LINEAR)
    else:
        nh, nw = alpha.shape[:2]
    cx = int(round(ax * w))
    by = int(round(ay * h))
    x0 = cx - nw // 2
    y0 = by - nh
    canvas_a = np.zeros((h, w), np.float32)
    canvas_f = np.zeros((h, w, 3), np.float32)
    sx0, sy0 = max(0, -x0), max(0, -y0)
    dx0, dy0 = max(0, x0), max(0, y0)
    cw = min(nw - sx0, w - dx0)
    ch = min(nh - sy0, h - dy0)
    if cw > 0 and ch > 0:
        canvas_a[dy0:dy0 + ch, dx0:dx0 + cw] = alpha[sy0:sy0 + ch, sx0:sx0 + cw]
        canvas_f[dy0:dy0 + ch, dx0:dx0 + cw] = fg_rgb[sy0:sy0 + ch, sx0:sx0 + cw]
    return canvas_f, canvas_a


class AICG3DCompositeStage(io.ComfyNode):
    """⑤ 场景合成器（抠像换景）：前景成片 + 场景图 → 真正完成环境替换。"""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="AICG3DCompositeStage",
            display_name="⑤ 场景合成器（抠像换景）",
            category="image/video/AICG3D-CSR",
            description="把前景成片里的人物抠像后合成到场景图上，实现 ref2va 做不到的环境替换。"
                        "接在 ④ 成片之后：④负责把人换对，本节点负责把场景换对。",
            inputs=[
                io.Video.Input("video", display_name="前景成片",
                               tooltip="要换场景的视频（接 ④ 成片，或 LoadVideo。人物/姿势/机位原样保留，只换背后的世界）。"),
                io.Image.Input("scene_image", display_name="场景图",
                               tooltip="目标环境图片。按 cover 方式裁切到画布尺寸，不拉伸。"),
                io.Combo.Input("matte_model", options=MATTE_MODELS, default=MATTE_MODELS[0],
                               display_name="抠像模型",
                               tooltip="BiRefNet-RMBG2.0：高精度显著性抠像（模型已随包缓存于 models/RMBG/），"
                                       "特写/边缘最稳，首选。u2net_human_seg：人形分割，速度快。"
                                       "isnet-anime / isnet-general-use：首次使用会自动下载（约 170MB）。"),
                io.Float.Input("scale", default=1.0, min=0.3, max=2.0, step=0.05,
                               display_name="人物缩放",
                               tooltip="前景在场景里的缩放。场景图与原视频构图接近时保持 1.0。"),
                io.Float.Input("anchor_x", default=0.5, min=0.0, max=1.0, step=0.01,
                               display_name="水平位置",
                               tooltip="人物中心在画面宽度的比例位置（0=最左，1=最右）。"),
                io.Float.Input("anchor_y", default=1.0, min=0.0, max=1.0, step=0.01,
                               display_name="底部锚点",
                               tooltip="人物底部贴在画面高度的比例位置（1=贴底）。"),
                io.Float.Input("feather", default=1.5, min=0.0, max=8.0, step=0.5,
                               display_name="边缘羽化",
                               tooltip="alpha 边缘模糊半径（像素）。抠像边缘发硬时调大。"),
                io.Float.Input("light_wrap", default=0.25, min=0.0, max=1.0,
                               display_name="光晕融合",
                               tooltip="让场景光从人物边缘渗一点进来，减少「贴上去」的割裂感。0=关闭。"),
                io.Float.Input("shadow", default=0.3, min=0.0, max=0.8,
                               display_name="接触阴影",
                               tooltip="人物脚底/接触面压暗，让人物「站进」场景。0=关闭。"),
                io.Int.Input("temporal_smooth", default=3, min=1, max=9, step=2,
                             display_name="时序平滑",
                             tooltip="对 alpha 做逐帧中值滤波（帧数窗口），抑制抠像闪烁。1=不平滑。"),
                io.Boolean.Input("keep_audio", default=True, display_name="保留音轨"),
                io.String.Input("filename_prefix", default="AICG3D-CSR/场景合成", display_name="保存路径前缀"),
            ],
            outputs=[
                io.Video.Output(display_name="合成成片"),
                io.String.Output(display_name="保存路径"),
            ],
        )

    @classmethod
    def execute(cls, video, scene_image, **p) -> io.NodeOutput:
        timer = StageTimer(100, "场景合成")
        comps = video.get_components()
        images = comps.images
        audio = comps.audio if p.get("keep_audio", True) else None
        fps = getattr(comps, "frame_rate", None) or Fraction(24, 1)
        if images is None or int(images.shape[0]) == 0:
            raise RuntimeError("前景成片没有帧。")
        images = images.detach().cpu().float().clamp_(0, 1)
        F, H, W, _ = [int(v) for v in images.shape]

        scene_rgb = (scene_image[0].detach().cpu().float().clamp(0, 1).numpy() * 255.0).astype(np.uint8)
        scene_rgb = _scene_cover(scene_rgb, W, H)  # cover 裁切到画布尺寸，不拉伸
        scene_f = scene_rgb.astype(np.float32)

        # ---- 1. 抠像：逐帧 alpha ----
        model_key = _MODEL_KEYS.get(str(p.get("matte_model")), "birefnet")
        alphas = np.zeros((F, H, W), np.float32)
        frames_np = (images.numpy() * 255.0).astype(np.uint8)
        for i in range(F):
            pil = _np_to_pil(frames_np[i])
            alphas[i] = _matte_mask(pil, model_key)
            if (i + 1) % 20 == 0 or i + 1 == F:
                timer.step(90.0 * (i + 1) / max(1, F), "抠像 %d/%d 帧" % (i + 1, F))

        # ---- 2. 时序平滑：奇数窗中值滤波，抑制闪烁 ----
        win = int(p.get("temporal_smooth", 3))
        if win >= 3:
            k = win - (1 - win % 2)
            pad = k // 2
            padded = np.pad(alphas, ((pad, pad), (0, 0), (0, 0)), mode="edge")
            alphas = np.median(np.stack([padded[j:j + F] for j in range(k)]), axis=0)

        feather = float(p.get("feather", 1.5))
        wrap = float(p.get("light_wrap", 0.25))
        shadow = float(p.get("shadow", 0.3))
        scale = float(p.get("scale", 1.0))
        ax = float(p.get("anchor_x", 0.5))
        ay = float(p.get("anchor_y", 1.0))

        # ---- 3. 逐帧合成 ----
        out = np.zeros_like(frames_np, np.uint8)
        blur_scene = cv2.GaussianBlur(scene_f, (0, 0), 9.0) if wrap > 0 else scene_f
        for i in range(F):
            a = alphas[i]
            if feather > 0:
                a = cv2.GaussianBlur(a, (0, 0), feather)
            fg_rgb, a = _place(frames_np[i], a, W, H, scale, ax, ay)
            a3 = a[..., None]

            base = scene_f
            if shadow > 0:
                ys, xs = np.nonzero(a > 0.5)
                if len(xs) > 0:
                    bw = max(8, int(xs.max() - xs.min()))
                    bh = max(6, int((ys.max() - ys.min()) * 0.14))
                    band = np.zeros((H, W), np.float32)
                    cv2.ellipse(band, (int(xs.mean()), int(ys.max() - bh // 3)),
                                (int(bw * 0.42), max(4, int(bh * 0.6))), 0, 0, 360, 1.0, -1)
                    band = cv2.GaussianBlur(band, (0, 0), 6.0) * (a > 0.02)
                    band = np.clip(band, 0.0, 1.0)[..., None]
                    base = base * (1.0 - shadow * band)
            if wrap > 0:
                band = cv2.GaussianBlur(a, (0, 0), 6.0)
                band = np.clip(band - a, 0.0, 1.0)[..., None] * wrap
                base = base * (1.0 - band) + blur_scene * band
            out[i] = (fg_rgb * a3 + base * (1.0 - a3)).clip(0, 255).astype(np.uint8)
            report_progress(F + 1 + i, F + 2)
            if (i + 1) % 40 == 0 or i + 1 == F:
                timer.step(90.0 + 10.0 * (i + 1) / max(1, F), "合成 %d/%d 帧" % (i + 1, F))

        out_images = torch.from_numpy(out.astype(np.float32) / 255.0)
        out_video = InputImpl.VideoFromComponents(
            Types.VideoComponents(images=out_images, frame_rate=fps, audio=audio)
        )

        saved = ""
        prefix = str(p.get("filename_prefix") or "AICG3D-CSR/场景合成")
        full_output_folder, filename, counter, _sub, _pre = folder_paths.get_save_image_path(
            prefix, folder_paths.get_output_directory(), W, H
        )
        file = "%s_%05d_.mp4" % (filename, counter)
        full_path = os.path.join(full_output_folder, file)
        kwargs = {"format": Types.VideoContainer("mp4"), "codec": Types.VideoCodec("h264"), "crf": 18}
        try:
            out_video.save_to(full_path, preset="medium", **kwargs)
        except TypeError:
            out_video.save_to(full_path, **kwargs)
        saved = full_path

        timer.done("已保存合成成片")
        print("[AICG3D-CSR] 场景合成：%s ｜ %d 帧 / %dx%d / %s 音轨 ｜ 抠像=%s" % (
            saved, F, W, H, "有" if audio is not None else "无", model_key))
        return io.NodeOutput(out_video, saved)


def _np_to_pil(arr):
    from PIL import Image
    return Image.fromarray(arr)
