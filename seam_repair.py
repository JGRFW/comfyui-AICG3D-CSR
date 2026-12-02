# 借鉴自 AICG3D-CSR 旧版（K:\13.Codex workai\comfyui-AICG3D-CSR\sequence_seam.py，
# Adapted from ComfyUI-AICG3D, Copyright (c) nkxx188, MIT License）。
"""跨段接缝修复：分段替换合并时的曝光锁定、开场调色匹配与运动桥接。

旧版在合并写盘时对流式帧做四步修复，这里移植为「内存张量版」，直接作用于
节点④逐段解码后的画面（F,H,W,C，float 0-1），逻辑与阈值保持一致：

1. 全段亮度锁定（_match_segment_luma）：把本段的中位亮度对齐到上一段（±0.04）；
2. 开场调色匹配（_match_opening_grade）：本段前 12 帧的低频色彩/曝光向后段尾帧靠拢；
3. 开场亮度渐变（_additive_opening）：首帧附近做小步长亮度过渡，压掉跳变尖峰；
4. 运动桥接（_motion_bridge）：接缝步长异常大于正常运动时，用线性外推帧混合首帧；
5. 原片硬切识别：低频差与结构差同时超阈值时判定为原片本身的剪辑切换，跳过修复。
"""

from __future__ import annotations

from typing import Any

import torch
import torch.nn.functional as F

SEGMENT_LUMA_MAX = 0.04
SEGMENT_LUMA_EPSILON = 0.002
GRADE_FRAMES = 12
GRADE_WEIGHT = 0.70
GRADE_BLUR = 64
ADD_LUMA_FRAMES = 12
ADD_LUMA_MAX = 0.10
SEAM_LUMA_EPSILON = 0.008
BRIDGE_RATIO = 1.75
BRIDGE_MIN_STEP = 0.025
BRIDGE_MAX_STEP = 0.090
CUT_LOWFREQ = 0.045
CUT_STRUCTURE = 0.022
BRIDGE_MIN_WEIGHT = 0.10
BRIDGE_MAX_WEIGHT = 0.45


def _frame_luma(frame: torch.Tensor) -> float:
    return float((frame.float() * frame.new_tensor([0.299, 0.587, 0.114])).sum(-1).mean())


def _robust_luma(frames: torch.Tensor) -> float:
    if frames.ndim != 4 or frames.numel() == 0:
        return 0.0
    step = max(1, int(frames.shape[0]) // 24)
    values = (frames[::step].float() * frames.new_tensor([0.299, 0.587, 0.114])).sum(-1).mean((1, 2))
    return float(values.median())


def _fit(frame: torch.Tensor, width: int, height: int) -> torch.Tensor:
    if frame.ndim == 4:
        frame = frame[0]
    if tuple(frame.shape[:2]) == (height, width):
        return frame
    value = frame.permute(2, 0, 1).unsqueeze(0).float()
    return F.interpolate(value, size=(height, width), mode="bilinear", align_corners=False)[0].permute(1, 2, 0).to(frame.dtype)


def _blur(frames: torch.Tensor, kernel: int = GRADE_BLUR) -> torch.Tensor:
    source = frames.detach().float()
    if source.ndim == 3:
        source = source.unsqueeze(0)
    kernel = max(3, int(kernel) | 1)
    value = source.permute(0, 3, 1, 2)
    value = F.pad(value, (kernel // 2, kernel // 2, kernel // 2, kernel // 2), mode="replicate")
    return F.avg_pool2d(value, kernel, stride=1).permute(0, 2, 3, 1)


def _mae(left: torch.Tensor, right: torch.Tensor) -> float:
    if left.ndim == 4:
        left = left[0]
    if right.ndim == 4:
        right = right[0]
    if tuple(left.shape) != tuple(right.shape):
        right = _fit(right, int(left.shape[1]), int(left.shape[0]))
    return float((left.float() - right.float()).abs().mean())


def _snapshot(frames: torch.Tensor, tail: torch.Tensor) -> dict[str, float]:
    guide = _fit(tail[-1], int(frames.shape[2]), int(frames.shape[1]))
    body = frames[0]
    y0, y1, y2, start = _frame_luma(body), _frame_luma(frames[min(1, len(frames) - 1)]), _frame_luma(frames[min(2, len(frames) - 1)]), _frame_luma(guide)
    left, right = _blur(guide)[0], _blur(body)[0]
    structure_left = left - left.mean((0, 1), keepdim=True)
    structure_right = right - right.mean((0, 1), keepdim=True)
    return {
        "seam_gap": abs(y0 - start),
        "opening_spike": abs(y1 - y0) + abs(y2 - y1),
        "lowfreq_diff": _mae(left, right),
        "structure_diff": _mae(structure_left, structure_right),
    }


def _match_segment_luma(frames: torch.Tensor, target: float | None) -> tuple[torch.Tensor, float]:
    if target is None:
        return frames, 0.0
    offset = max(-SEGMENT_LUMA_MAX, min(SEGMENT_LUMA_MAX, target - _robust_luma(frames)))
    if abs(offset) >= SEGMENT_LUMA_EPSILON:
        frames.add_(offset).clamp_(0, 1)
    return frames, float(offset)


def _match_opening_grade(frames: torch.Tensor, tail: torch.Tensor) -> torch.Tensor:
    count = min(GRADE_FRAMES, len(frames))
    guide = _fit(tail[-1], int(frames.shape[2]), int(frames.shape[1]))
    source = frames[:count].float()
    source_blur = _blur(source)
    guide_blur = _blur(guide)[0]
    weights = frames.new_tensor([GRADE_WEIGHT * (1.0 - index / count) for index in range(count)]).view(-1, 1, 1, 1)
    corrected = (source + weights * (guide_blur.unsqueeze(0) - source_blur)).clamp_(0, 1)
    result = frames.clone()
    result[:count] = corrected.to(frames.dtype)
    return result


def _additive_opening(frames: torch.Tensor, tail: torch.Tensor) -> tuple[torch.Tensor, float, float]:
    count = min(ADD_LUMA_FRAMES, max(0, len(frames) - 1))
    if count < 2:
        return frames, 0.0, 0.0
    guide = _fit(tail[-1], int(frames.shape[2]), int(frames.shape[1]))
    start = _frame_luma(guide)
    y0, y1, y2 = _frame_luma(frames[0]), _frame_luma(frames[1]), _frame_luma(frames[2])
    end = _frame_luma(frames[count])
    before = abs(y0 - start) + abs(y1 - y0) + abs(y2 - y1)
    result = frames
    for index in range(count):
        target = start * (1.0 - index / count) + end * (index / count)
        delta = max(-ADD_LUMA_MAX, min(ADD_LUMA_MAX, target - _frame_luma(result[index])))
        if abs(delta) >= 1e-5:
            result[index] = (result[index].float() + delta).clamp_(0, 1).to(frames.dtype)
    after = _snapshot(result, tail)["opening_spike"]
    return result, before, after


def _motion_bridge(frames: torch.Tensor, tail: torch.Tensor, lowfreq: float) -> tuple[torch.Tensor, float]:
    if len(frames) < 2 or len(tail) < 2 or lowfreq > CUT_LOWFREQ:
        return frames, 0.0
    previous = _fit(tail[-2], int(frames.shape[2]), int(frames.shape[1]))
    last = _fit(tail[-1], int(frames.shape[2]), int(frames.shape[1]))
    body = _fit(frames[0], int(frames.shape[2]), int(frames.shape[1]))
    following = _fit(frames[1], int(frames.shape[2]), int(frames.shape[1]))
    regular = max(_mae(previous, last), _mae(body, following), 1e-6)
    seam = _mae(last, body)
    if seam < BRIDGE_MIN_STEP or seam > BRIDGE_MAX_STEP or seam / regular < BRIDGE_RATIO:
        return frames, 0.0
    severity = max(0.0, min(1.0, max(
        (seam - BRIDGE_MIN_STEP) / max(1e-6, BRIDGE_MAX_STEP - BRIDGE_MIN_STEP),
        (seam / regular - BRIDGE_RATIO) / max(1e-6, 5.0 - BRIDGE_RATIO),
    )))
    weight = BRIDGE_MIN_WEIGHT + (BRIDGE_MAX_WEIGHT - BRIDGE_MIN_WEIGHT) * severity
    predicted = (last.float() * 2.0 - previous.float()).clamp_(0, 1)
    bridge = predicted * 0.65 + last.float() * 0.35
    frames[0] = (body.float() * (1.0 - weight) + bridge * weight).clamp_(0, 1).to(frames.dtype)
    return frames, float(weight)


def boundary_is_hard_cut(prev_frame: torch.Tensor, cur_frame: torch.Tensor,
                         check_size: int = 64) -> bool:
    """判断源视频在分段边界处是否本身存在硬切（真剪辑点）。

    只比较原视频相邻两帧的低频差与结构差，与生成结果无关；是真切就跳过
    链式引导与接缝修复，尊重原片的剪辑。
    """
    try:
        a = _blur(_fit(prev_frame, check_size, check_size))[0]
        b = _blur(_fit(cur_frame, check_size, check_size))[0]
        lowfreq = _mae(a, b)
        sa = a - a.mean((0, 1), keepdim=True)
        sb = b - b.mean((0, 1), keepdim=True)
        structure = _mae(sa, sb)
        return lowfreq > CUT_LOWFREQ and structure > CUT_STRUCTURE
    except Exception:
        return False


class SequenceSeamMatcher:
    """逐段接缝修复器：对每段解码后的画面调用 apply(frames, index)。"""

    def __init__(self, enabled: bool = True):
        self.enabled = bool(enabled)
        self.previous_tail: torch.Tensor | None = None
        self.previous_luma: float | None = None
        self.records: list[dict[str, Any]] = []

    def apply(self, frames: torch.Tensor, index: int, skip: bool = False) -> torch.Tensor:
        """skip=True 表示调用方已用**原视频相邻帧**判定该边界为原片硬切，
        此时尊重原片剪辑、跳过修复；禁止用生成帧差异自行判硬切——
        两段生成结果不同（如场景替换失败）恰恰是需要修复的对象。"""
        repaired = frames
        if self.previous_tail is None:
            self.previous_tail = repaired[-min(3, len(repaired)):].detach().cpu().contiguous()
            self.previous_luma = _robust_luma(repaired)
            return repaired
        before = _snapshot(repaired, self.previous_tail)
        hard_cut = bool(skip)
        bridge = 0.0
        offset = 0.0
        if self.enabled and not hard_cut:
            repaired, bridge = _motion_bridge(repaired, self.previous_tail, before["lowfreq_diff"])
            repaired = _match_opening_grade(repaired, self.previous_tail)
            repaired, offset = _match_segment_luma(repaired, self.previous_luma)
            repaired, opening_before, opening_after = _additive_opening(repaired, self.previous_tail)
        else:
            opening_before, opening_after = before["opening_spike"], before["opening_spike"]
        after = _snapshot(repaired, self.previous_tail)
        self.records.append(
            {
                "from_segment": index - 1,
                "to_segment": index,
                "enabled": self.enabled,
                "hard_cut": hard_cut,
                "seam_gap_before": round(before["seam_gap"], 6),
                "seam_gap_after": round(after["seam_gap"], 6),
                "opening_spike_before": round(opening_before, 6),
                "opening_spike_after": round(opening_after, 6),
                "lowfreq_diff": round(before["lowfreq_diff"], 6),
                "structure_diff": round(before["structure_diff"], 6),
                "global_offset": round(offset, 6),
                "bridge_weight": round(bridge, 6),
            }
        )
        self.previous_tail = repaired[-min(3, len(repaired)):].detach().cpu().contiguous()
        self.previous_luma = _robust_luma(repaired)
        return repaired

    def summary_line(self) -> str:
        if not self.records:
            return ""
        cuts = sum(1 for r in self.records if r["hard_cut"])
        fixed = len(self.records) - cuts
        return "接缝修复：%d 处已修复（亮度锁定+调色匹配），%d 处判定为原片硬切跳过" % (fixed, cuts)
