# -*- coding: utf-8 -*-
"""⑤ 场景合成器（抠像换景）

为什么需要这个节点（同种子五组实测结论，2026-11-30）：
  H3 ref2va 的 <Video 1> 参考携带完整外观（含环境），124 帧原环境的 token 权重
  碾压任何单张场景图——实测换措辞/步数/参考尺寸/去掉干扰参考共四种组合，
  环境迁移全部失败。所以「只换场景」不走生成路线，走抠像合成路线：
  前景成片（人物正确，来自 ①→④ 链或任意视频）→ 人形抠像 → 合成到场景图上
  → 边缘羽化 + 光晕融合 + 接触阴影 → 输出带音轨的成片。

抠像来源（2026-12 重构）：
  1. 离线主体先验抠像（原创实现，见 _matte_offline）：逐帧矩形先验 GrabCut，
     不下载任何权重、不联网、不读模型目录里的 .py，固定机位单人素材可直接用；
  2. 可选的 rembg 分割模型（u2net / isnet 系列），首次使用会由 rembg 自行
     下载约 170MB 权重，权重许可由使用者自行确认。
  本节点不加载、不执行任何来自模型目录的 Python 文件。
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

# 顺序即下拉顺序；第一项是默认值
MATTE_MODELS = [
    "离线抠像(原创·无需下载·推荐)",
    "u2net_human_seg(人形·需下载·快)",
    "isnet-anime(动漫二次元·需下载)",
    "isnet-general-use(通用·需下载)",
    "u2net(通用·含物品·需下载)",
]
_MODEL_KEYS = {
    MATTE_MODELS[0]: "bgsub",
    MATTE_MODELS[1]: "u2net_human_seg",
    MATTE_MODELS[2]: "isnet-anime",
    MATTE_MODELS[3]: "isnet-general-use",
    MATTE_MODELS[4]: "u2net",
}

_REMBG_SESSIONS = {}


def _rembg_session(key):
    if key not in _REMBG_SESSIONS:
        from rembg import new_session
        try:
            _REMBG_SESSIONS[key] = new_session(
                key, providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
        except TypeError:
            _REMBG_SESSIONS[key] = new_session(key)
    return _REMBG_SESSIONS[key]


def _rembg_mask(pil_img, model_key):
    """rembg 单帧抠像，返回 [0,1] float32 mask。"""
    from rembg import remove
    mask = remove(pil_img, session=_rembg_session(model_key), only_mask=True)
    return np.asarray(mask, np.float32) / 255.0


# ---------------------------------------------------------------------------
# 原创离线抠像：时序背景中值 + Lab 色差 + GrabCut 精修
# ---------------------------------------------------------------------------
def _component_keep(mask_u8, keep_top=2):
    """只保留面积最大的若干个连通域，去掉零散噪点。"""
    num, labels, stats, _ = cv2.connectedComponentsWithStats(mask_u8, 8)
    if num <= 1:
        return mask_u8
    order = np.argsort(stats[1:, cv2.CC_STAT_AREA])[::-1][:keep_top] + 1
    out = np.zeros_like(mask_u8)
    for idx in order:
        if stats[idx, cv2.CC_STAT_AREA] < 0.001 * mask_u8.size:
            continue
        out[labels == idx] = 255
    return out


def _fill_holes(mask_u8):
    """把前景内部的小洞补上（人物衣服上的暗块、反光点等）。"""
    h, w = mask_u8.shape[:2]
    flood = mask_u8.copy()
    pad = np.zeros((h + 2, w + 2), np.uint8)
    cv2.floodFill(flood, pad, (0, 0), 255)
    holes = cv2.bitwise_not(flood)
    return cv2.bitwise_or(mask_u8, holes)


def _grabcut(bgr_small, rect, iters=3):
    """矩形先验 GrabCut：矩形外判背景，矩形内按颜色模型分离前景。"""
    h, w = bgr_small.shape[:2]
    mask = np.full((h, w), cv2.GC_PR_BGD, np.uint8)
    bgd, fgd = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
    cv2.grabCut(bgr_small, mask, rect, bgd, fgd, iters, cv2.GC_INIT_WITH_RECT)
    return np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)


def _matte_one(rgb_u8, max_side=512):
    """单帧离线抠像：主体先验 → GrabCut → 闭运算 → 补洞 → 取最大连通域 → 羽化。"""
    h, w = rgb_u8.shape[:2]
    scale = min(1.0, float(max_side) / float(max(h, w)))
    sw, sh = max(32, int(round(w * scale))), max(32, int(round(h * scale)))
    small = cv2.resize(rgb_u8, (sw, sh), interpolation=cv2.INTER_AREA)
    rect = (int(sw * 0.06), int(sh * 0.03), int(sw * 0.88), int(sh * 0.95))

    core = _grabcut(small, rect)
    core = cv2.morphologyEx(core, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    core = _fill_holes(core)
    core = _component_keep(core, 1)

    soft = cv2.GaussianBlur(core.astype(np.float32) / 255.0, (0, 0), 2.0)
    return cv2.resize(np.clip(soft, 0.0, 1.0), (w, h), interpolation=cv2.INTER_LINEAR)


def _matte_offline(frames_u8, timer=None):
    """整段离线抠像（原创实现，无权重、无联网）。

    逐帧在「画面中部矩形」内跑 GrabCut，再闭运算、补洞、只留最大连通域、轻羽化。
    刻意不用「时间中值背景 + 色差」那条路：人物长期站在画面中部时，中值背景
    本身就会被人物污染，色差分割会在「刚站过的位置」留下竖条，把旧背景一起
    抠进来。矩形先验不依赖背景板，全片面积最稳定。

    适用：固定机位的单人镜头。多人、人物很小或镜头运动明显时，请改用 rembg 分割模型。
    """
    n = int(frames_u8.shape[0])
    alphas = np.zeros((n,) + frames_u8.shape[1:3], np.float32)
    for i in range(n):
        try:
            alphas[i] = _matte_one(frames_u8[i])
        except Exception as exc:
            print("[AICG3D-CSR] 第 %d 帧离线抠像失败，按全前景处理：%s" % (i + 1, exc))
            alphas[i] = 1.0
        if timer is not None and ((i + 1) % 20 == 0 or i + 1 == n):
            timer.step(90.0 * (i + 1) / max(1, n), "离线抠像 %d/%d 帧" % (i + 1, n))
    return alphas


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
                               tooltip="离线抠像：原创算法（矩形先验 + GrabCut），固定机位单人镜头首选，"
                                       "不下载权重、不联网。"
                                       "u2net_human_seg：人形分割，速度快，首次使用 rembg 会下载约 170MB 权重；"
                                       "其权重许可请自行确认。isnet 系同理。"),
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
            is_output_node=True,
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
        model_key = _MODEL_KEYS.get(str(p.get("matte_model")), "bgsub")
        frames_np = (images.numpy() * 255.0).astype(np.uint8)

        if model_key == "bgsub":
            alphas = _matte_offline(frames_np, timer)
        else:
            try:
                alphas = np.zeros((F, H, W), np.float32)
                for i in range(F):
                    alphas[i] = _rembg_mask(_np_to_pil(frames_np[i]), model_key)
                    if (i + 1) % 20 == 0 or i + 1 == F:
                        timer.step(90.0 * (i + 1) / max(1, F), "抠像 %d/%d 帧" % (i + 1, F))
            except ImportError as exc:
                print("[AICG3D-CSR] rembg 不可用（%s），本次改用离线抠像。" % exc)
                model_key = "bgsub"
                alphas = _matte_offline(frames_np, timer)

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
