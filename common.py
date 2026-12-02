"""AICG3D-CSR · H3 单链人物/场景替换 —— 公共工具与默认模型表。

四个节点用一条线串起来：
  ① 模型与 LoRA  ->  ② 素材载入  ->  ③ 提示词·参考绑定·生成设置  ->  ④ 采样合成输出
中间传递的是一束自定义数据 H3_ONEWIRE（dict），所以画布上只有 4 个节点、3 条线。
"""

import os
import math
from fractions import Fraction

import torch
import folder_paths
import comfy.utils

# ---------------------------------------------------------------------------
# 自定义数据线类型
# ---------------------------------------------------------------------------
import comfy_api.latest as _comfy_api

io = _comfy_api.io

H3_ONEWIRE = io.Custom("H3_ONEWIRE")

# H3 硬性规格
H3_FPS = 24
CANVAS_MULTIPLE = 32
FRAME_MOD = 17          # 帧数必须满足 n % 17 == 5
FRAME_OFFSET = 5
TRAINED_MIN_FRAMES = 124
TRAINED_MAX_FRAMES = 362


# ---------------------------------------------------------------------------
# 默认模型（全部是这台机器上真实存在的文件；找不到时按关键字回退）
# ---------------------------------------------------------------------------
DEFAULTS = {
    "base_model": "MiniMax\\DasiwaMinimaxH3_V4_int8文戏  对话  情绪特写  中等动态叙事.safetensors",
    "text_encoder": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    "video_vae": "minimax_h3_lynnreal_light_vae_int8_convrot.safetensors",
    "audio_vae": "minimax_h3_audio_vae_fp32.safetensors",
    "lora_1": "minimax\\minimax_h3_turbo_v4_step600_ema_DasiwaREF2VAHybridV1_0_curveproj1025_compat_v001.safetensors",
    "lora_2": "minimax\\h3_character_swap_v1.5角色替换.safetensors",
    "lora_3": "minimax\\Motion_Repair_V2.safetensors",
    "lora_4": "none",
}

# 关键字回退：文件名（含中文名/空格）万一有出入，也能自动挑到同类文件
KEYWORDS = {
    "base_model": ("diffusion_models", ["Dasiwa", "V4"]),
    "text_encoder": ("text_encoders", ["qwen3vl", "minimax"]),
    "video_vae": ("vae", ["minimax", "vae", "int8"]),
    "audio_vae": ("vae", ["minimax", "audio_vae"]),
    "lora_1": ("loras", ["turbo", "step600"]),
    "lora_2": ("loras", ["character_swap", "v1.5"]),
    "lora_3": ("loras", ["Motion_Repair", "V2"]),
}


def model_list(folder):
    try:
        return list(folder_paths.get_filename_list(folder))
    except Exception:
        return []


def pick(key):
    """返回默认模型文件名；精确名不存在时按关键字模糊匹配。"""
    exact = DEFAULTS.get(key, "")
    if key == "lora_4" or key not in KEYWORDS:
        return exact
    folder, kws = KEYWORDS[key]
    names = model_list(folder)
    if exact in names:
        return exact
    for n in names:
        low = n.lower()
        if all(k.lower() in low for k in kws):
            return n
    return exact


def combo_options(folder, allow_none=False):
    names = model_list(folder)
    if allow_none:
        names = ["none"] + names
    return names or (["none"] if allow_none else ["<没有可用文件>"])


H3_TEXT_ENCODER_CONTRACT = (
    "H3 Qwen3-VL-32B 条件编码结构"
    "（model.layers.49.self_attn.q_proj.weight + visual.deepstack_merger_list.0.norm.weight）"
)
_H3_TEXT_ENCODER_CACHE = {}


def inspect_h3_text_encoder(name):
    """只读 safetensors header，判断文件是否真的是 H3 条件文本编码器。

    这里不按文件名或模型清单做白名单。ComfyUI 的 minimax CLIP 加载器只接受
    Qwen3-VL-32B 截断到 50 层、并带 DeepStack 视觉层的 H3 条件编码器；选成
    H3 视频 VAE 或普通 Qwen3-VL 8B 时，加载过程会生成 meta 张量，直到节点③
    才以 "Cannot copy out of meta tensor" 崩溃。提前检查结构可以给出明确错误。
    """
    full_path = folder_paths.get_full_path("text_encoders", name)
    if not full_path:
        return {
            "valid": False,
            "name": name,
            "path": None,
            "reason": "文件在 text_encoders 目录中不存在",
        }

    try:
        stat = os.stat(full_path)
    except OSError as exc:
        return {
            "valid": False,
            "name": name,
            "path": full_path,
            "reason": "无法读取文件信息：%s" % exc,
        }

    cache_key = (full_path, int(stat.st_size), int(stat.st_mtime_ns))
    cached = _H3_TEXT_ENCODER_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    result = {
        "valid": False,
        "name": name,
        "path": full_path,
        "size": int(stat.st_size),
        "reason": "",
    }
    try:
        from safetensors import safe_open

        with safe_open(full_path, framework="pt", device="cpu") as handle:
            keys = set(handle.keys())
            metadata = handle.metadata() or {}

        has_language_layer_50 = any(
            key.endswith("layers.49.self_attn.q_proj.weight") for key in keys
        )
        has_deepstack = any(
            key.endswith("deepstack_merger_list.0.norm.weight") for key in keys
        )
        video_vae_hint = "minimax_h3_video_vae" in metadata
        h3_te_hint = "minimax_h3_te" in metadata
        result.update({
            "has_language_layer_50": has_language_layer_50,
            "has_deepstack": has_deepstack,
            "video_vae_hint": video_vae_hint,
            "h3_te_hint": h3_te_hint,
        })

        if has_language_layer_50 and has_deepstack:
            result["valid"] = True
            result["reason"] = "结构匹配" + ("，metadata 也标记为 minimax_h3_te" if h3_te_hint else "")
        elif video_vae_hint:
            result["reason"] = "这是 H3 视频 VAE，不是 H3 Qwen3-VL-32B 文本编码器"
        else:
            missing = []
            if not has_language_layer_50:
                missing.append("缺少第 50 层语言模型")
            if not has_deepstack:
                missing.append("缺少 Qwen3-VL DeepStack 视觉层")
            result["reason"] = "不是 H3 文本编码器（%s）" % "、".join(missing)
    except Exception as exc:
        result["reason"] = "无法按 safetensors 读取结构：%s" % exc

    _H3_TEXT_ENCODER_CACHE[cache_key] = dict(result)
    return result


def resolve_h3_text_encoder(selected):
    """返回结构有效的 H3 文本编码器；选错时自动回退，不限制底模或 LoRA。"""
    selected_info = inspect_h3_text_encoder(selected)
    if selected_info.get("valid"):
        return selected

    seen = {selected}
    candidates = [pick("text_encoder")]
    candidates.extend(model_list("text_encoders"))
    for candidate in candidates:
        if not candidate or candidate == "none" or candidate in seen:
            continue
        seen.add(candidate)
        info = inspect_h3_text_encoder(candidate)
        if info.get("valid"):
            print(
                "[AICG3D-CSR] 文本编码器选择无效：%s ｜ %s；"
                "已按模型结构自动改用 %s。底模与 LoRA 保持你当前的选择，插件不限制底模或 LoRA。"
                % (selected, selected_info.get("reason", "结构不匹配"), candidate)
            )
            return candidate

    raise RuntimeError(
        "没有找到可用的 %s。当前选择“%s”：%s。"
        "请选择 qwen3vl_32b_minimax_h3_* 条件编码器；"
        "这是文本编码器结构不匹配，不是底模或 LoRA 限制。"
        % (H3_TEXT_ENCODER_CONTRACT, selected, selected_info.get("reason", "结构不匹配"))
    )


def input_files(content_types=("image",), allow_none=False):
    """input 目录里的素材文件名（与 LoadImage / LoadVideo 的下拉一致）。"""
    d = folder_paths.get_input_directory()
    try:
        files = [f for f in os.listdir(d) if os.path.isfile(os.path.join(d, f))]
    except Exception:
        files = []
    try:
        files = folder_paths.filter_files_content_types(files, list(content_types))
    except Exception:
        pass
    files = sorted(files)
    if allow_none:
        files = ["none"] + files
    return files or (["none"] if allow_none else ["<input 目录为空>"])


# ---------------------------------------------------------------------------
# 帧数 / 画布
# ---------------------------------------------------------------------------
def snap_frames(raw):
    """把任意帧数向下取到满足 n % 17 == 5 的合法长度。"""
    raw = int(max(FRAME_OFFSET, raw))
    n = raw - ((raw - FRAME_OFFSET) % FRAME_MOD)
    if n < FRAME_OFFSET:
        n = raw
    return n


def snap_up_frames(raw):
    """把任意帧数向上取到满足 n % 17 == 5 的合法长度（分段衔接时生成长度要比
    「上下文帧 + 本段帧数」更长，需要向上对齐而不是向下截断）。"""
    raw = int(max(FRAME_OFFSET, raw))
    return raw + ((FRAME_OFFSET - raw) % FRAME_MOD)


def frame_advice(n):
    if n < TRAINED_MIN_FRAMES:
        return f"帧数 {n} 低于训练常用区间（约 {TRAINED_MIN_FRAMES}-{TRAINED_MAX_FRAMES} 帧，即 5~15 秒），质量可能下降。"
    if n > TRAINED_MAX_FRAMES:
        return f"帧数 {n} 超出训练常用区间（约 {TRAINED_MIN_FRAMES}-{TRAINED_MAX_FRAMES} 帧），建议分段生成。"
    return ""


def snap_multiple(v, minimum=CANVAS_MULTIPLE):
    v = int(round(v / float(CANVAS_MULTIPLE))) * CANVAS_MULTIPLE
    return max(CANVAS_MULTIPLE, v)


def fit_size(src_w, src_h, target_w, target_h, max_up=1.0):
    """保持长宽比，把尺寸缩放到接近 target 面积，并对齐到 32 的倍数。"""
    target_area = float(max(64, target_w) * max(64, target_h))
    src_area = max(1.0, float(src_w) * float(src_h))
    scale = math.sqrt(target_area / src_area)
    if max_up is not None and scale > max_up:
        scale = max_up
    w = snap_multiple(src_w * scale)
    h = snap_multiple(src_h * scale)
    return int(w), int(h)


def resize_frames(frames, dst_w, dst_h, method="lanczos"):
    """frames: [N,H,W,3] -> [N,dw,dh,3]"""
    if frames.ndim != 4:
        raise RuntimeError(f"期望 4 维视频张量，实际得到 {tuple(frames.shape)}")
    h, w = int(frames.shape[1]), int(frames.shape[2])
    if (w, h) == (dst_w, dst_h):
        return frames
    out = comfy.utils.common_upscale(frames.movedim(-1, 1), dst_w, dst_h, method, "center")
    return out.movedim(1, -1).contiguous()


def cap_short_edge(img, short_limit=2048):
    """参考图只缩不放，短边不超过 short_limit。img: [1,H,W,3]"""
    h, w = int(img.shape[1]), int(img.shape[2])
    if min(h, w) <= short_limit:
        return img
    if h <= w:
        nh, nw = short_limit, snap_multiple(w * short_limit / float(h))
    else:
        nw, nh = short_limit, snap_multiple(h * short_limit / float(w))
    return resize_frames(img, nw, nh)


def load_rgb_image(filename):
    """从 input 目录读图，带 alpha 时与白底合成，返回 [1,H,W,3]（0~1）。

    注意：ComfyUI LoadImage 返回的 mask 是「透明度取反」（1 = 透明区域），
    白底合成的正确公式是 img*(1-mask) + 白*mask。
    旧实现把方向写反了，会把「带 alpha 但完全不透明」的图（截图、部分导出 PNG）
    整张刷成纯白——这正是此前“场景图绑定时变成白板”的原因。
    """
    from nodes import LoadImage

    img, mask = LoadImage().load_image(filename)
    if img.ndim == 3:
        img = img.unsqueeze(0)
    img = img[..., :3].clamp(0, 1)
    try:
        if mask is not None:
            m = mask
            if m.ndim == 2:
                m = m.unsqueeze(0)
            if m.ndim == 3:
                m = m.unsqueeze(-1)
            # 只有真的存在透明区域（mask 里出现 >0）时才补白底；
            # 完全不透明的图 mask 全 0，直接用原图。
            if m.numel() == img[:, :, :, 0].numel() and float(m.max()) > 0.001:
                m = m[..., :1].to(img.device)
                img = img * (1.0 - m) + torch.ones_like(img) * m
    except Exception:
        pass
    return cap_short_edge(img.contiguous())


def slice_audio(audio, sr_target_hint, start_s, end_s):
    """按秒裁切 AUDIO dict（audio: {waveform[B,ch,samples], sample_rate}）。"""
    if not audio or "waveform" not in audio:
        return audio
    wf = audio["waveform"]
    sr = float(audio.get("sample_rate", sr_target_hint) or sr_target_hint)
    a = max(0, int(round(start_s * sr)))
    b = min(int(wf.shape[-1]), int(round(end_s * sr)))
    if b <= a:
        return None
    out = dict(audio)
    out["waveform"] = wf[..., a:b]
    return out


def human_note(parts):
    return " | ".join([p for p in parts if p])


# ---------------------------------------------------------------------------
# 进度上报（节点③④用；前端进度条读 progress_state 事件）
# ---------------------------------------------------------------------------
import time as _time


def current_node_id():
    try:
        from comfy_execution.utils import get_executing_context
        ctx = get_executing_context()
        return getattr(ctx, "node_id", None)
    except Exception:
        return None


def report_progress(value, total):
    """把当前节点的进度推给 ComfyUI 的 progress_state（前端进度条按节点显示百分比）。"""
    total = float(max(1e-6, total))
    value = min(max(0.0, float(value)), total)
    nid = current_node_id()
    if nid is None:
        return
    try:
        from comfy_execution.progress import get_progress_state
        get_progress_state().update_progress(str(nid), value, total)
    except Exception:
        pass


class StageTimer:
    """阶段计时：一边推进度一边在控制台打印「百分之几 ｜ 已用 ｜ 预计还需」。"""

    def __init__(self, total=100.0, label=""):
        self.total = float(total)
        self.label = label
        self.t0 = _time.perf_counter()
        self.last = 0.0

    def fmt(self, sec):
        sec = max(0.0, float(sec))
        m, s = divmod(int(round(sec)), 60)
        return ("%d 分 %02d 秒" % (m, s)) if m else ("%d 秒" % s)

    def step(self, value, phase=""):
        self.last = float(value)
        report_progress(value, self.total)
        elapsed = _time.perf_counter() - self.t0
        pct = 100.0 * self.last / self.total
        eta = elapsed * (self.total - self.last) / max(1e-6, self.last) if self.last > 0 else 0.0
        line = "[AICG3D-CSR] %s%s ｜ %.0f%% ｜ 已用 %s ｜ 预计还需约 %s" % (
            self.label, (" · " + phase) if phase else "", pct, self.fmt(elapsed), self.fmt(eta))
        print(line)
        return line

    def done(self, phase="完成"):
        return self.step(self.total, phase)


# ---------------------------------------------------------------------------
# 参考绑定预览图（节点③底部预览）
# ---------------------------------------------------------------------------
_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\Dengb.ttf",
    r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
)


def _cn_font(size):
    try:
        from PIL import ImageFont
    except Exception:
        return None
    for p in _FONT_CANDIDATES:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def build_montage(tiles, cols=4, cell=212, header_lines=(), note=""):
    """把参考视频首/尾帧与所有参考图拼成一张对照表，用来核对绑定关系。

    tiles: [(标签, tensor[H,W,3] 0~1)]，返回 [H,W,3] 的 tensor。
    """
    import numpy as np
    from PIL import Image as PILImage, ImageDraw

    tiles = [(lab, t) for lab, t in tiles if t is not None]
    cols = max(1, min(int(cols), max(1, len(tiles))))
    rows = max(1, int(math.ceil(len(tiles) / float(cols)))) if tiles else 1
    pad, lab_h = 8, 24
    head_h = 26 * max(1, len(header_lines))
    w = cols * (cell + pad) + pad
    h = rows * (cell + lab_h + pad) + pad + head_h + (22 if note else 0)
    canvas = PILImage.new("RGB", (w, h), (26, 28, 34))
    draw = ImageDraw.Draw(canvas)
    f_small = _cn_font(15)
    f_lab = _cn_font(14)

    y = 4
    for line in header_lines:
        if f_small:
            draw.text((pad + 2, y), line, fill=(226, 232, 240), font=f_small)
        y += 26

    for i, (label, t) in enumerate(tiles):
        try:
            arr = (t.detach().cpu().clamp(0, 1).float().numpy() * 255.0 + 0.5).astype(np.uint8)
            img = PILImage.fromarray(arr).convert("RGB")
        except Exception:
            continue
        tw, th = img.size
        scale = min(float(cell) / max(1, tw), float(cell) / max(1, th))
        nw, nh = max(1, int(round(tw * scale))), max(1, int(round(th * scale)))
        img = img.resize((nw, nh), PILImage.LANCZOS)
        c, r = i % cols, i // cols
        x = pad + c * (cell + pad) + (cell - nw) // 2
        yy = y + r * (cell + lab_h + pad) + (cell - nh) // 2
        draw.rectangle([x - 1, yy - 1, x + nw, yy + nh], outline=(96, 112, 138))
        canvas.paste(img, (x, yy))
        if f_lab:
            draw.text((pad + c * (cell + pad), yy + nh + 3), label, fill=(198, 210, 226), font=f_lab)

    if note and f_small:
        draw.text((pad + 2, h - 22), note, fill=(255, 206, 128), font=f_small)

    return torch.from_numpy(np.array(canvas)).float() / 255.0

