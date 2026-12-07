# -*- coding: utf-8 -*-
"""段间接缝一致性校准（本插件原创实现，未使用任何第三方代码）。

分段生成时每一段都是独立采样得到的，拼起来会在边界处出现三类问题：

    1. 曝光跳变      —— 两段的整体亮度不在一个水平；
    2. 开场色偏      —— 新段头几帧的色温、对比度和上一段不接；
    3. 动作突跳      —— 接缝处位移量远大于正常帧间位移。

对应三组校正，互相独立、按顺序叠加：

    A 曝光锁定   整段加一个常值偏移，把中位亮度拉到上一段水平（限幅 ±0.04）；
    B 开场色调   前 N 帧逐通道仿射对齐（增益 + 偏置），权重线性衰减到 0；
    C 残差斜坡   对齐后仍有亮度台阶时，在前 N 帧做一次幅度很小的线性过渡；
    D 运动桥接   仅当跳变 > 1.7 倍常规帧间差时，用线性外推帧混入首帧。

另有 boundary_is_hard_cut()：只比较**原视频**相邻两帧，判断分段边界是否
正好落在原片自身的剪辑点上。是的话调用方跳过上面四步，尊重原剪辑。

本模块只依赖 torch，不读写文件、不联网、不加载任何模型。
"""

from __future__ import annotations

from typing import Any

import torch
import torch.nn.functional as F

# BT.601 亮度权重
LUMA_WEIGHTS = (0.299, 0.587, 0.114)

EXPOSURE_LIMIT = 0.04        # 整段曝光偏移上限
EXPOSURE_DEADBAND = 0.002    # 小于此值不动，避免无意义抖动
TONE_FRAMES = 12             # 开场色调 / 残差斜坡覆盖帧数
TONE_FIRST_WEIGHT = 0.85     # 首帧校正权重
TONE_GAIN_RANGE = (0.90, 1.12)
TONE_BIAS_LIMIT = 0.05
RAMP_LIMIT = 0.06

BRIDGE_TRIGGER = 1.70        # 接缝跳变 / 常规帧间差 的触发倍数
BRIDGE_MIN_WEIGHT = 0.12
BRIDGE_MAX_WEIGHT = 0.42
BRIDGE_STEP_MIN = 0.020      # 小于此跳变不值得桥接
BRIDGE_STEP_MAX = 0.100      # 大于此跳变说明换了镜头，桥接反而糊

CUT_LAYOUT = 0.045           # 低通（整体色调/布局）差阈值
CUT_EDGE = 0.020             # 梯度场（结构）差阈值


# ---------------------------------------------------------------------------
# 基础运算
# ---------------------------------------------------------------------------
def _weights(frame: torch.Tensor) -> torch.Tensor:
    return frame.new_tensor(LUMA_WEIGHTS)


def _luma(frame: torch.Tensor) -> torch.Tensor:
    """[H,W,3] -> [H,W]"""
    return (frame.float() * _weights(frame)).sum(-1)


def _mean_luma(frames: torch.Tensor) -> float:
    """抽样取每帧平均亮度的中位数，抗单帧异常。"""
    if frames is None or not torch.is_tensor(frames) or frames.numel() == 0:
        return 0.0
    n = int(frames.shape[0])
    if n <= 0:
        return 0.0
    step = max(1, n // 16)
    per_frame = _luma(frames[::step]).mean(dim=(1, 2))
    return float(per_frame.median())


def _fit(frame: torch.Tensor, h: int, w: int) -> torch.Tensor:
    """任意 [H,W,3] / [1,H,W,3] 双线性缩放到 h×w，返回 float [h,w,3]。"""
    x = frame
    if x.ndim == 4:
        x = x[0]
    x = x.float()
    if int(x.shape[0]) == h and int(x.shape[1]) == w:
        return x
    y = x.permute(2, 0, 1).unsqueeze(0)
    y = F.interpolate(y, size=(h, w), mode="bilinear", align_corners=False)
    return y[0].permute(1, 2, 0)


def _box(frame: torch.Tensor, kernel: int) -> torch.Tensor:
    """均值模糊（replicate 填充），[H,W,C] 或 [N,H,W,C]。"""
    x = frame.float()
    squeeze = x.ndim == 3
    if squeeze:
        x = x.unsqueeze(0)
    k = max(3, int(kernel) | 1)
    y = x.permute(0, 3, 1, 2)
    y = F.pad(y, (k // 2, k // 2, k // 2, k // 2), mode="replicate")
    y = F.avg_pool2d(y, k, stride=1)
    y = y.permute(0, 2, 3, 1)
    return y[0] if squeeze else y


def _mae(a: torch.Tensor, b: torch.Tensor) -> float:
    a = a.float()
    b = b.float()
    if tuple(a.shape) != tuple(b.shape):
        b = _fit(b, int(a.shape[0]), int(a.shape[1]))
    return float((a - b).abs().mean())


def _gray(frame: torch.Tensor) -> torch.Tensor:
    return _luma(frame)


def _grad(mask: torch.Tensor) -> torch.Tensor:
    """简单前向差分梯度幅值，用来比较画面结构。"""
    gx = torch.zeros_like(mask)
    gy = torch.zeros_like(mask)
    gx[:, 1:] = (mask[:, 1:] - mask[:, :-1]).abs()
    gy[1:, :] = (mask[1:, :] - mask[:-1, :]).abs()
    return gx + gy


def _dual_band(prev: torch.Tensor, cur: torch.Tensor, size: int = 64) -> tuple[float, float]:
    """返回 (低通差, 梯度场差)。

    低通差：缩到 size×size 再按 8×8 块求均值，反映整体色调与构图是否换了；
    梯度场差：同一尺度上的边缘分布是否被整体重排。原片真剪辑两值会同时偏高。
    """
    a = _gray(_fit(prev, size, size))
    b = _gray(_fit(cur, size, size))
    block = max(2, size // 8)
    la = F.avg_pool2d(a.unsqueeze(0).unsqueeze(0), block).flatten()
    lb = F.avg_pool2d(b.unsqueeze(0).unsqueeze(0), block).flatten()
    layout = float((la - lb).abs().mean())
    edge = _mae(_grad(a), _grad(b))
    return layout, edge


# ---------------------------------------------------------------------------
# A 曝光锁定
# ---------------------------------------------------------------------------
def _lock_exposure(frames: torch.Tensor, target: float | None) -> tuple[torch.Tensor, float]:
    if target is None:
        return frames, 0.0
    delta = float(target) - _mean_luma(frames)
    delta = max(-EXPOSURE_LIMIT, min(EXPOSURE_LIMIT, delta))
    if abs(delta) < EXPOSURE_DEADBAND:
        return frames, 0.0
    frames = (frames.float() + delta).clamp_(0.0, 1.0)
    return frames, float(delta)


# ---------------------------------------------------------------------------
# B 开场色调匹配：逐通道仿射，权重线性衰减
# ---------------------------------------------------------------------------
def _match_opening_tone(frames: torch.Tensor, ref: torch.Tensor) -> tuple[torch.Tensor, float]:
    n = min(TONE_FRAMES, int(frames.shape[0]))
    if n <= 0:
        return frames, 0.0
    h, w = int(frames.shape[1]), int(frames.shape[2])
    guide = _fit(ref, h, w)
    head = frames[0].float()

    g_mean = guide.mean(dim=(0, 1))
    g_std = guide.std(dim=(0, 1)).clamp_min(1e-3)
    h_mean = head.mean(dim=(0, 1))
    h_std = head.std(dim=(0, 1)).clamp_min(1e-3)

    gain = (g_std / h_std).clamp(*TONE_GAIN_RANGE)
    bias = (g_mean - gain * h_mean).clamp(-TONE_BIAS_LIMIT, TONE_BIAS_LIMIT)

    out = frames.clone().float()
    total = 0.0
    for i in range(n):
        weight = TONE_FIRST_WEIGHT * (1.0 - i / float(n))
        if weight <= 1e-4:
            continue
        cur = out[i]
        corrected = (cur * gain + bias).clamp_(0.0, 1.0)
        out[i] = (cur + (corrected - cur) * weight).clamp_(0.0, 1.0)
        total += weight
    return out, total / max(1, n)


# ---------------------------------------------------------------------------
# C 残差亮度斜坡：把首帧亮度接到上一段尾帧，再平滑回本段自身水平
# ---------------------------------------------------------------------------
def _ramp_opening(frames: torch.Tensor, ref: torch.Tensor) -> tuple[torch.Tensor, float]:
    n = min(TONE_FRAMES, int(frames.shape[0]))
    if n < 2:
        return frames, 0.0
    h, w = int(frames.shape[1]), int(frames.shape[2])
    target = float(_luma(_fit(ref, h, w)).mean())
    start = float(_luma(frames[0]).mean())
    if abs(target - start) < 0.006:
        return frames, 0.0

    end = float(_luma(frames[n - 1]).mean())
    out = frames.clone().float()
    applied = 0.0
    for i in range(n):
        want = target * (1.0 - i / float(n)) + end * (i / float(n))
        delta = max(-RAMP_LIMIT, min(RAMP_LIMIT, want - float(_luma(out[i]).mean())))
        if abs(delta) > 1e-5:
            out[i] = (out[i] + delta).clamp_(0.0, 1.0)
            applied = max(applied, abs(delta))
    return out, applied


# ---------------------------------------------------------------------------
# D 运动桥接：线性外推帧混入首帧
# ---------------------------------------------------------------------------
def _bridge_motion(frames: torch.Tensor, tail: torch.Tensor | None,
                   layout: float) -> tuple[torch.Tensor, float]:
    if tail is None or int(tail.shape[0]) < 2 or int(frames.shape[0]) < 2:
        return frames, 0.0
    if layout > CUT_LAYOUT:
        return frames, 0.0

    h, w = int(frames.shape[1]), int(frames.shape[2])
    back2 = _fit(tail[-2], h, w)
    back1 = _fit(tail[-1], h, w)
    head = frames[0].float()
    next1 = _fit(frames[1], h, w)

    normal = max(_mae(_gray(back2), _gray(back1)), _mae(_gray(head), _gray(next1)), 1e-6)
    seam = _mae(_gray(back1), _gray(head))
    if seam < BRIDGE_STEP_MIN or seam > BRIDGE_STEP_MAX:
        return frames, 0.0

    ratio = seam / normal
    if ratio < BRIDGE_TRIGGER:
        return frames, 0.0

    severity = min(1.0, (ratio - BRIDGE_TRIGGER) / 3.0)
    weight = BRIDGE_MIN_WEIGHT + (BRIDGE_MAX_WEIGHT - BRIDGE_MIN_WEIGHT) * severity
    predicted = (back1 * 2.0 - back2).clamp_(0.0, 1.0)
    blend = predicted * 0.70 + back1 * 0.30

    out = frames.clone().float()
    out[0] = (head * (1.0 - weight) + blend * weight).clamp_(0.0, 1.0)
    return out, float(weight)


# ---------------------------------------------------------------------------
# 原片硬切判定（只看源视频相邻帧）
# ---------------------------------------------------------------------------
def boundary_is_hard_cut(prev_frame: torch.Tensor, cur_frame: torch.Tensor,
                         check_size: int = 64) -> bool:
    """分段边界在原片里是否本身就是剪辑点。

    只比较源视频相邻两帧：整体色调/构图被换掉（低通差大）且边缘分布被
    重排（梯度场差大），两个条件同时成立才算硬切。任何异常都返回 False，
    宁可多修一次接缝，也不误判后放过真接缝。
    """
    try:
        layout, edge = _dual_band(prev_frame, cur_frame, check_size)
        return bool(layout > CUT_LAYOUT and edge > CUT_EDGE)
    except Exception:
        return False


class SequenceSeamMatcher:
    """逐段接缝校准器：对每段解码后的画面调用 apply(frames, index)。"""

    def __init__(self, enabled: bool = True):
        self.enabled = bool(enabled)
        self._tail: torch.Tensor | None = None
        self._luma: float | None = None
        self.records: list[dict[str, Any]] = []

    # -- 内部：缓存本段尾部三帧与亮度基准 -------------------------------
    def _remember(self, frames: torch.Tensor) -> None:
        if frames is None or frames.numel() == 0:
            return
        keep = min(3, int(frames.shape[0]))
        self._tail = frames[-keep:].detach().to("cpu").clone().float()
        self._luma = _mean_luma(frames)

    def apply(self, frames: torch.Tensor, index: int, skip: bool = False) -> torch.Tensor:
        """skip=True 表示调用方已确认该边界是**原片**硬切，此时不做任何校正。

        注意：不要用生成结果自身的差异来判硬切——两段生成不一致（比如换景
        失败）恰恰是要修复的对象。
        """
        if not torch.is_tensor(frames) or frames.ndim != 4 or frames.shape[0] == 0:
            raise RuntimeError("接缝校准需要 [F,H,W,3] 的视频张量")

        work = frames.clone().float()

        if self._tail is None:
            self._remember(work)
            return work

        layout, edge = _dual_band(self._tail[-1], work[0])
        gap_before = abs(float(_luma(work[0]).mean()) - float(_luma(self._tail[-1]).mean()))

        bridge = exposure = tone = ramp = 0.0
        if self.enabled and not skip:
            work, bridge = _bridge_motion(work, self._tail, layout)
            work, exposure = _lock_exposure(work, self._luma)
            work, tone = _match_opening_tone(work, self._tail[-1])
            work, ramp = _ramp_opening(work, self._tail[-1])

        gap_after = abs(float(_luma(work[0]).mean()) - float(_luma(self._tail[-1]).mean()))

        self.records.append({
            "from_segment": index - 1,
            "to_segment": index,
            "enabled": self.enabled,
            "hard_cut": bool(skip),
            "seam_gap_before": round(gap_before, 6),
            "seam_gap_after": round(gap_after, 6),
            "lowfreq_diff": round(layout, 6),
            "structure_diff": round(edge, 6),
            "global_offset": round(exposure, 6),
            "tone_strength": round(tone, 6),
            "ramp_amount": round(ramp, 6),
            "bridge_weight": round(bridge, 6),
        })

        self._remember(work)
        return work

    def summary_line(self) -> str:
        if not self.records:
            return ""
        cuts = sum(1 for r in self.records if r["hard_cut"])
        fixed = len(self.records) - cuts
        return ("接缝校准：%d 处已对齐（曝光锁定 + 开场色调 + 运动桥接），"
                "%d 处判定为原片硬切跳过" % (fixed, cuts))
