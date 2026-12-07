"""节点④：逐段采样 + 无损合并 + 可选 RelayVSR 放大 + 合成输出（带进度与剩余时间）。

H3 使用 BasicGuider（没有 negative，也没有 cfg），所以这里直接：
  Guider_Basic -> calculate_sigmas(含 SigmaShift) -> guider.sample
节点②开了「替换分段数」时，这里逐段采样、逐段解码，最后把所有段的画面与音轨
无损拼接（torch.cat）成一个成片；再可选挂 RelayVSR 视频超分（开关 + 模型选择），
放大后才写盘输出。采样过程通过 progress_state 上报百分比。
"""

import os
import time
from fractions import Fraction

import numpy as np
from PIL import Image as PILImage
import torch
import folder_paths
import comfy.model_management
import comfy.samplers
import comfy.sample
import comfy.utils
import comfy.sd

from comfy_api.latest import io, InputImpl, Types
from comfy_extras.nodes_custom_sampler import Guider_Basic
from comfy_extras.nodes_minimax_h3 import MiniMaxH3AddGuide
from comfy_extras.nodes_wan import RelayVSRConditioning, VSRDecode

from .common import H3_ONEWIRE, H3_FPS, current_node_id, report_progress, StageTimer
from .seam_repair import SequenceSeamMatcher, boundary_is_hard_cut

FORMATS = ["mp4", "mkv", "webm", "mov"]
CODECS = ["auto", "h264", "av1", "prores"]

# 实时预览：一次推给前端循环播放的帧数与预览宽度（像素）
PREVIEW_FRAMES = 10
PREVIEW_WIDTH = 384


def _relay_vsr_models():
    try:
        names = folder_paths.get_filename_list("diffusion_models")
    except Exception:
        names = []
    out = [n for n in names if "relayvsr" in str(n).lower()]
    return out or ["<未找到 RelayVSR 模型（models\\diffusion_models\\reayvsr）>"]


RELAY_VSR_MODELS = _relay_vsr_models()


def _relay_vsr_vaes():
    """RelayVSR 放大用 VAE 下拉列表：默认自动按模型 x2/x4 匹配，也可手动指定文件。"""
    try:
        names = folder_paths.get_filename_list("vae")
    except Exception:
        names = []
    out = [n for n in names if "relayvsr" in str(n).lower()]
    return ["自动(按模型匹配 x2/x4)"] + out


RELAY_VSR_VAES = _relay_vsr_vaes()


def _decode_video(vae, video_latent, tiled, tile_size, overlap, temporal_size, temporal_overlap):
    """整块解码；显存不够时用原生 decode_tiled（与 VAEDecodeTiled 同一套参数换算）。"""
    if tiled:
        try:
            comp = vae.spacial_compression_decode() or 8
            tcomp = vae.temporal_compression_decode()
            if tcomp is not None:
                ts = max(2, int(temporal_size) // tcomp)
                to = max(1, min(ts // 2, int(temporal_overlap) // tcomp))
            else:
                ts, to = None, None
            if tile_size < overlap * 4:
                overlap = tile_size // 4
            return vae.decode_tiled(
                video_latent,
                tile_x=max(8, int(tile_size) // comp),
                tile_y=max(8, int(tile_size) // comp),
                overlap=max(0, int(overlap) // comp),
                tile_t=ts,
                overlap_t=to,
            )
        except Exception as exc:
            print("[AICG3D-CSR] 分块解码不可用，回退整块解码：%s" % exc)
    return vae.decode(video_latent)


def _decode_audio(audio_vae, samples):
    if audio_vae is None:
        return None
    try:
        from comfy_extras.nodes_audio import vae_decode_audio
        return vae_decode_audio(audio_vae, {"samples": samples})
    except Exception as exc:
        print("[AICG3D-CSR] 音频解码失败，输出无声视频：%s" % exc)
        return None


class AICG3DSynthStage(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="AICG3DSynthStage",
            display_name="④ 采样合成与输出",
            category="AICG3D-CSR/人物场景替换",
            description=(
                "对节点③的每段音视频 latent 逐段采样（BasicGuider，无 negative/cfg），"
                "逐段解码后无损拼接画面与音轨；可选开启 RelayVSR 视频超分放大后再输出。"
                "节点上会显示采样百分比与预计剩余时间。"
            ),
            inputs=[
                H3_ONEWIRE.Input("bundle", display_name="任务数据包"),
                io.String.Input("filename_prefix", default="AICG3D-CSR/人物场景替换",
                                display_name="保存路径前缀",
                                tooltip="保存路径前缀，可含子目录（在 output 目录下）。"),
                io.Combo.Input("format", options=FORMATS, default="mp4", display_name="封装格式"),
                io.Combo.Input("codec", options=CODECS, default="h264", display_name="编码器",
                               tooltip="h264 兼容性最好；av1 体积小但导出慢，需要 webm。"),
                io.Int.Input("crf", default=18, min=0, max=51, step=1, display_name="导出质量（crf）", advanced=True,
                             tooltip="导出质量，18 接近视觉无损；数值越大文件越小越糊。"),
                io.String.Input("preset", default="medium", display_name="编码预设", advanced=True,
                                tooltip="x264 预设：ultrafast/veryfast/faster/fast/medium/slow/slower。"),
                io.Boolean.Input("save_output", default=True, display_name="保存到 output 目录",
                                 tooltip="关掉则只在内存里产出 VIDEO，由下游节点自己保存。"),
                io.Boolean.Input("decode_tiled", default=True, display_name="分块解码", advanced=True,
                                 tooltip="分块解码 VAE，长视频/高分辨率时省显存（16GB 显存强烈建议保持开启）。"),
                io.Int.Input("tile_size", default=512, min=64, max=4096, step=32, display_name="分块大小", advanced=True,
                             tooltip="空间分块大小（像素）。16GB 显存建议 256~512。"),
                io.Int.Input("overlap", default=64, min=0, max=4096, step=32, display_name="分块重叠", advanced=True),
                io.Int.Input("temporal_size", default=64, min=8, max=4096, step=4, display_name="时间分块帧数", advanced=True,
                             tooltip="一次解码多少帧。16GB 显存建议 32~64。"),
                io.Int.Input("temporal_overlap", default=8, min=4, max=4096, step=4, display_name="时间分块重叠", advanced=True),
                io.Boolean.Input("rvsr_enable", default=False, display_name="RelayVSR 放大",
                                 tooltip=("开启后在输出前用 RelayVSR 把画面超分放大（x2 或 x4，由所选模型决定），"
                                          "放大完成后才保存。会增加一段额外耗时与显存占用；"
                                          "长视频放大很吃显存，务必保持分块解码开启。")),
                io.Combo.Input("rvsr_model", options=RELAY_VSR_MODELS, default=RELAY_VSR_MODELS[0],
                               display_name="RelayVSR 模型",
                               tooltip=("RelayVSR 模型文件（models\\diffusion_models\\reayvsr 目录）。"
                                        "x2 = 放大 2 倍，x4 = 放大 4 倍；配套的 RelayVSR VAE 默认按 x2/x4 自动匹配，"
                                        "也可在下面的「RelayVSR VAE」里手动指定。")),
                io.Combo.Input("rvsr_vae", options=RELAY_VSR_VAES, default=RELAY_VSR_VAES[0],
                               display_name="RelayVSR VAE",
                               tooltip=("放大用的 VAE 解码器（models\\vae\\relayvsr 目录）。"
                                        "默认「自动」按所选模型的 x2/x4 匹配；也可手动指定文件。"
                                        "注意：x2 模型必须配 x2 VAE，x4 模型必须配 x4 VAE，"
                                        "混用会导致放大倍率错误或输出异常。")),
                io.Float.Input("rvsr_detail", default=1.0, min=0.0, max=1.0, step=0.01,
                               display_name="RelayVSR 细节强度", advanced=True,
                               tooltip="1 = 完整模型细节；调低可减弱放大后的锐化感。"),
                # 实时预览放在最后：紧贴节点下方的预览画面，开关和画面不隔着别的参数
                io.Boolean.Input("live_preview", default=True, display_name="采样实时预览",
                                 tooltip=("开启后，采样过程中节点下方用**单张大画面循环播放**当前生成的画面"
                                          "（视频式实时预览，约每 1.2 秒推 10 帧小样，左上角显示步数），"
                                          "替代原来的多帧横条。预览要用 VAE 解码中间结果，会略微增加总耗时与显存占用；"
                                          "显存紧张或追求速度时关闭。预览出错时会自动停用，不影响正常出片。")),
            ],
            outputs=[
                io.Video.Output(display_name="成片"),
                io.String.Output(display_name="保存路径"),
            ],
            is_output_node=True,
        )

    @classmethod
    def execute(cls, bundle, **p) -> io.NodeOutput:
        if not isinstance(bundle, dict) or ("segments_data" not in bundle and
                                           ("positive" not in bundle or "latent" not in bundle)):
            raise RuntimeError("上游节点③没有产出条件与音视频 latent。")

        model = bundle["model"]
        vae = bundle["vae"]
        audio_vae = bundle.get("audio_vae")

        segs = list(bundle.get("segments_data") or [])
        if not segs:
            segs = [{"positive": bundle["positive"], "latent": bundle["latent"],
                     "length": int(bundle.get("length") or 0), "off": 0, "prefix": 0,
                     "has_video": True}]
        n_seg = len(segs)
        src_frames = bundle.get("frames")   # 源视频帧（用于分段边界硬切判定）

        steps = int(bundle["steps"])
        # 三套 AICG3D 格式均为「描述成片」结构，8 步 euler 已实测可从第 0 帧完成替换，不再需要 16 步保护。
        if n_seg > 1 and steps < 8:
            # 质量保护：分段模式下低步数会让 ref2va 的参考条件欠采样，
            # 场景替换（最弱的信号）最先失守——自动提升到 8 步
            print("[AICG3D-CSR] 质量保护：分段替换步数已从 %d 自动提升到 8（步数过低时身份/场景一致性明显下降，"
                  "容易出现个别段背景没换、人物漂回原人物）。" % steps)
            steps = 8
        sampler_name = str(bundle["sampler_name"])
        scheduler = str(bundle["scheduler"])
        denoise = float(bundle.get("denoise", 1.0))
        seed = int(bundle["seed"])
        keep_audio = bundle.get("keep_audio", True)
        regen_audio = bool(bundle.get("regen_audio", False))
        # 「保留源音轨」= 源视频原声直通（音画严格对齐）；「重新生成音频」= 用 H3 生成的音轨
        source_audio = (bundle.get("audio_full") or bundle.get("audio")) if (keep_audio and not regen_audio) else None
        source_audio_ok = bool(source_audio and source_audio.get("waveform") is not None)
        if keep_audio and not regen_audio and not source_audio_ok:
            print("[AICG3D-CSR] 音轨：源视频没有可用音轨，回退为 H3 生成音轨。")

        timer = StageTimer(total=100.0, label="④ 生成")
        report_progress(0, 100)

        # ---- 采样板数：H3 用 BasicGuider，无 negative / 无 cfg ----
        model_sampling = model.get_model_object("model_sampling")
        if denoise >= 1.0:
            sigmas = comfy.samplers.calculate_sigmas(model_sampling, scheduler, steps)
        else:
            planned = max(steps, int(steps / max(1e-6, denoise)))
            sigmas = comfy.samplers.calculate_sigmas(model_sampling, scheduler, planned)[-(steps + 1):]
        if sigmas.numel() < 2:
            raise RuntimeError("采样板数不足（steps 太小或 denoise 太低）。")
        sampler_obj = comfy.samplers.sampler_object(sampler_name)

        # ---- 实时预览通道（自定义事件推送，前端循环播放）----
        live_preview = bool(p.get("live_preview", True))
        preview_srv = None
        if live_preview:
            try:
                import server as _server
                preview_srv = _server.PromptServer.instance
            except Exception:
                preview_srv = None
            if preview_srv is None:
                print("[AICG3D-CSR] 采样实时预览不可用（服务未就绪），本次不显示预览。")
        preview_state = {"last_t": 0.0, "failed": False}
        pv_tiled = bool(p.get("decode_tiled", True))
        pv_args = (int(p.get("tile_size", 512)), int(p.get("overlap", 64)),
                   int(p.get("temporal_size", 64)), int(p.get("temporal_overlap", 8)))

        def _send_preview(x0, force=False, step=0, total=0):
            """视频式实时预览：解码一小段连续帧，以自定义事件推给前端循环播放。

            不再走原生「多帧横条」预览通道（那张 768×106 的条状图），前端在节点
            下方用单张大画面按 ~6fps 循环播放，效果接近实时视频。"""
            if preview_srv is None or preview_state["failed"]:
                return
            now = time.perf_counter()
            if not force and now - preview_state["last_t"] < 1.2:
                return
            preview_state["last_t"] = now
            try:
                import base64 as _b64
                import io as _io

                vlat = x0.tensors[0] if getattr(x0, "is_nested", False) else x0
                try:
                    vl = vlat
                    if vl.ndim == 5 and int(vl.shape[2]) > 12:
                        vl = vl[:, :, :12]   # 预览只解前面一段，提速
                    dec = _decode_video(vae, vl, pv_tiled, *pv_args)
                except Exception:
                    dec = _decode_video(vae, vlat, pv_tiled, *pv_args)
                if dec.ndim == 5:
                    dec = dec.reshape(-1, *dec.shape[-3:])
                dec = dec[..., :3].detach().cpu().clamp(0, 1)
                n = int(dec.shape[0])
                if n < 1:
                    return
                # 均匀抽 10 帧，去重保序，构成一小段可循环的"视频"
                picks = []
                for i in range(PREVIEW_FRAMES):
                    idx = int(round(i * (n - 1) / max(1, PREVIEW_FRAMES - 1)))
                    if idx not in picks:
                        picks.append(idx)
                h0, w0 = int(dec.shape[1]), int(dec.shape[2])
                pw = min(PREVIEW_WIDTH, w0)
                ph = max(8, int(round(h0 * pw / float(w0))))
                frames = []
                for i in picks:
                    img = PILImage.fromarray(
                        (dec[i].numpy() * 255.0 + 0.5).astype("uint8")
                    ).resize((pw, ph), PILImage.BILINEAR)
                    buf = _io.BytesIO()
                    img.save(buf, format="JPEG", quality=70)
                    frames.append(_b64.b64encode(buf.getvalue()).decode("ascii"))
                nid = current_node_id()
                if nid is None:
                    return
                preview_srv.send_sync(
                    "csr_preview",
                    {"node": str(nid), "step": int(step or 0), "total": int(total or 0),
                     "frames": frames, "w": pw, "h": ph},
                    preview_srv.client_id,
                )
            except Exception as exc:
                preview_state["failed"] = True
                print("[AICG3D-CSR] 采样实时预览出错，本次剩余步骤不再预览（不影响出片）：%s" % exc)

        # ---- 逐段采样 + 逐段解码 + 段间链式衔接 ----
        # 本插件自研的两层一致性方案：
        #   ① 生成期衔接：第 2 段起，把上一段生成结果的尾帧（前缀帧数）经 AddGuide
        #      钉进本段开头（原片边界硬切时自动跳过），段的参考视频已带上下文前缀；
        #   ② 合并期校准：SequenceSeamMatcher 逐段做曝光锁定/开场色调/运动桥接。
        images_list = []
        audio_list = []
        prev_tail = None                 # 上一段保留帧的尾部（画布分辨率，float 0-1）
        matcher = SequenceSeamMatcher(enabled=n_seg > 1)
        for k, seg in enumerate(segs):
            latent = seg["latent"]
            samples_in = latent["samples"] if isinstance(latent, dict) else latent
            if not getattr(samples_in, "is_nested", False):
                raise RuntimeError("第 %d 段不是 MiniMax H3 的音视频 latent。" % (k + 1))

            ln = max(1, int(seg.get("length") or int(bundle.get("length") or 0)))
            pre = max(0, int(seg.get("prefix", 0)))
            off = max(0, int(seg.get("off", 0)))

            # ---- 段间链式引导：上一段尾帧钉进本段开头（硬切时跳过）----
            hard_cut = False
            if k > 0 and seg.get("slot_cut"):
                # 按时间段换人：这一段的边界是「换身份」，不能把上一个人的脸/调色钉进来
                hard_cut = True
                print("[AICG3D-CSR] 第 %d 段是按时间段换人的身份切换点：跳过尾帧引导与接缝调色，"
                      "直接按时间点硬切（与用户写的时间表一致）。" % (k + 1))
            if k > 0 and pre > 0 and prev_tail is not None and not hard_cut:
                if src_frames is not None and off > 0 and off < int(src_frames.shape[0]):
                    hard_cut = boundary_is_hard_cut(src_frames[off - 1], src_frames[off])
                if hard_cut:
                    print("[AICG3D-CSR] 第 %d 段边界处原片本身是硬切，跳过尾帧引导（尊重原片剪辑）。" % (k + 1))
                else:
                    tail = prev_tail[-min(pre, int(prev_tail.shape[0])):]
                    guide_img = tail if int(tail.shape[0]) >= 5 else tail[-1:]
                    seg["positive"] = MiniMaxH3AddGuide.execute(
                        seg["positive"], latent, 0, vae=vae, image=guide_img,
                    ).result[0]
                    print("[AICG3D-CSR] 第 %d 段已注入上一段尾帧引导（%d 帧），锁定背景/人物/曝光衔接。" % (
                        k + 1, int(guide_img.shape[0])))

            guider = Guider_Basic(model)
            guider.set_conds(seg["positive"])
            seg_seed = seed   # 各段用同一种子（噪声模式一致，段间风格/曝光更稳）
            noise = comfy.sample.prepare_noise(samples_in, seg_seed)
            print("[AICG3D-CSR] 开始采样 第 %d/%d 段：生成 %d 帧（内容 %d 帧 + 衔接 %d 帧）｜ %d 步 ｜ %s / %s ｜ denoise=%.2f ｜ 种子=%d" % (
                k + 1, n_seg, int(seg.get("model_frames", ln)), ln, pre,
                steps, sampler_name, scheduler, denoise, seg_seed))
            timer.step(3.0 + 82.0 * k / n_seg, "准备 第 %d/%d 段" % (k + 1, n_seg))

            last_step = [0]
            total_per_seg = max(1, steps)

            def _on_step(step, x0, x, total_steps, k=k, last_step=last_step):
                try:
                    total_steps = max(1, int(total_steps))
                    step = min(int(step), total_steps)
                    if step > last_step[0]:
                        last_step[0] = step
                    done_steps = k * total_per_seg + last_step[0]
                    all_steps = n_seg * total_per_seg
                    timer.step(3.0 + 82.0 * done_steps / all_steps,
                               "采样 第%d/%d段 %d/%d 步" % (k + 1, n_seg, last_step[0], total_steps))
                    if live_preview:
                        _send_preview(x0, force=(last_step[0] >= total_steps and k == n_seg - 1),
                                      step=last_step[0], total=total_steps)
                except Exception:
                    pass

            out = guider.sample(
                noise,
                samples_in,
                sampler_obj,
                sigmas,
                callback=_on_step,
                disable_pbar=True,
                seed=seg_seed,
            )
            if not getattr(out, "is_nested", False) or len(out.tensors) != 2:
                raise RuntimeError("第 %d 段模型输出不是 MiniMax H3 的音视频 latent。" % (k + 1))

            out = out.to(torch.device("cpu"))
            decoded = _decode_video(
                vae, out.tensors[0],
                bool(p.get("decode_tiled", True)),
                int(p.get("tile_size", 512)), int(p.get("overlap", 64)),
                int(p.get("temporal_size", 64)), int(p.get("temporal_overlap", 8)),
            )
            if decoded.ndim == 5:
                decoded = decoded.reshape(-1, *decoded.shape[-3:])
            images_k = decoded[..., :3].detach().cpu().clone().clamp_(0, 1)
            if images_k.ndim != 4 or images_k.shape[0] < 1:
                raise RuntimeError("第 %d 段 VAE 解码结果异常。" % (k + 1))

            # ---- 裁掉前缀上下文帧：只保留本段内容帧 [pre, pre+ln) ----
            total_k = int(images_k.shape[0])
            keep_from = min(pre, total_k - 1)
            keep_to = min(keep_from + ln, total_k)
            images_k = images_k[keep_from:keep_to].contiguous().clone()

            # ---- 音轨：仅「重新生成音频」或源音轨缺失时才解码 H3 生成音轨 ----
            audio_k = _decode_audio(audio_vae, out) if (keep_audio and not source_audio_ok) else None
            if audio_k and audio_k.get("waveform") is not None and (pre > 0 or keep_to < total_k):
                try:
                    wf = audio_k["waveform"]
                    sr = float(audio_k.get("sample_rate") or H3_FPS * 1000)
                    spb = sr / float(H3_FPS)
                    a0 = min(int(round(keep_from * spb)), int(wf.shape[-1]))
                    a1 = min(int(round((keep_from + (keep_to - keep_from)) * spb)), int(wf.shape[-1]))
                    if a1 > a0:
                        audio_k = dict(audio_k)
                        audio_k["waveform"] = wf[..., a0:a1]
                    else:
                        audio_k = None
                except Exception as exc:
                    print("[AICG3D-CSR] 第 %d 段音轨裁切失败，保留整段音轨：%s" % (k + 1, exc))

            # ---- 合并期接缝修复（旧版 sequence_seam 逻辑）----
            # skip 只由原视频相邻帧判定（hard_cut），生成帧差异不参与判断
            images_k = matcher.apply(images_k, k, skip=hard_cut)
            # 尾帧缓存：每段解码完都要存（下一段的衔接引导靠它），
            # 不能用本段 pre 作条件——第 1 段 pre=0 会把缓存卡成 None
            tail_len = max(pre, int(bundle.get("context_frames") or 0))
            if tail_len > 0:
                prev_tail = images_k[-min(tail_len, int(images_k.shape[0])):].detach().cpu().clone()

            images_list.append(images_k)
            if keep_audio:
                audio_list.append(audio_k)
            timer.step(3.0 + 82.0 * (k + 1) / n_seg, "第 %d/%d 段采样解码完成" % (k + 1, n_seg))

        # ---- 无损合并：画面按帧序拼接、音轨按采样点拼接 ----
        images = torch.cat(images_list, dim=0) if len(images_list) > 1 else images_list[0]
        audio = None
        if keep_audio and source_audio_ok:
            # 「保留源音轨」：源视频原声直通，按输出画面时长裁齐/补静音，音画严格对齐
            try:
                wf = source_audio["waveform"].detach().cpu()
                sr = float(source_audio.get("sample_rate") or 24000)
                need = int(round(int(images.shape[0]) / float(H3_FPS) * sr))
                cur = int(wf.shape[-1])
                if cur >= need:
                    wf = wf[..., :need].clone()
                else:
                    pad = torch.zeros(*wf.shape[:-1], need - cur, dtype=wf.dtype)
                    wf = torch.cat([wf, pad], dim=-1)
                audio = {"waveform": wf, "sample_rate": sr}
                print("[AICG3D-CSR] 音轨：源音轨直通（%.1f 秒，与画面严格对齐），H3 生成音轨未使用" % (need / sr))
            except Exception as exc:
                print("[AICG3D-CSR] 源音轨直通失败，回退生成音轨：%s" % exc)
        if audio is None and keep_audio:
            ws = [a["waveform"] for a in audio_list if a and a.get("waveform") is not None]
            if ws:
                audio = {"waveform": torch.cat(ws, dim=-1),
                         "sample_rate": audio_list[0].get("sample_rate")}
        timer.step(88, "全部 %d 段已合并（共 %d 帧）" % (n_seg, int(images.shape[0])))
        if n_seg > 1:
            print("[AICG3D-CSR] " + matcher.summary_line())

        # ---- 可选：RelayVSR 视频超分放大 ----
        if bool(p.get("rvsr_enable", False)):
            rvsr_name = str(p.get("rvsr_model") or "")
            if not rvsr_name or "未找到" in rvsr_name:
                raise RuntimeError("已开启 RelayVSR 放大，但没有选择模型文件。")
            # H3 模型与本链 VAE 已不再使用，先释放显存，再装 RelayVSR 主模型与 VAE
            comfy.model_management.unload_all_models()
            timer.step(90, "加载 RelayVSR 模型")
            rvsr_path = folder_paths.get_full_path_or_raise("diffusion_models", rvsr_name)
            vsr_model = comfy.sd.load_diffusion_model(rvsr_path)
            if vsr_model is None:
                raise RuntimeError("RelayVSR 模型加载失败：%s" % rvsr_name)
            tag = "x4" if "x4" in rvsr_name.lower() else "x2"
            vae_name = None
            vae_pick = str(p.get("rvsr_vae") or "")
            if vae_pick and not vae_pick.startswith("自动") and "未找到" not in vae_pick:
                # 手动指定的 VAE 文件
                vae_name = vae_pick
                if tag not in vae_name.lower():
                    print("[AICG3D-CSR] ⚠ 注意：手动选择的 VAE（%s）与 RelayVSR 模型倍率（%s）不一致，"
                          "请确认搭配（x2 模型配 x2 VAE，x4 模型配 x4 VAE）。" % (vae_name, tag))
            else:
                for n in folder_paths.get_filename_list("vae"):
                    low = str(n).lower()
                    if "relayvsr_flash_vae" in low and tag in low:
                        vae_name = n
                        break
            if vae_name is None:
                raise RuntimeError("找不到配套的 RelayVSR VAE（%s），请确认 models\\vae\\relayvsr 目录，"
                                   "或在「RelayVSR VAE」下拉里手动选择文件。" % tag)
            print("[AICG3D-CSR] RelayVSR VAE：%s" % vae_name)
            # RelayVSR Flash 解码器必须拿到 safetensors 的 __metadata__（内含 upscale_factor），
            # 否则 ComfyUI 0.46+ 会报 "without its upscale_factor metadata"。
            vsr_vae_path = folder_paths.get_full_path_or_raise("vae", vae_name)
            vsr_sd, vsr_md = comfy.utils.load_torch_file(vsr_vae_path, return_metadata=True)
            vsr_vae = comfy.sd.VAE(sd=vsr_sd, metadata=vsr_md)
            try:
                # 显式把 VAE 装进显存（解码时也会自动加载，这里提前加载并留下日志）
                comfy.model_management.load_models_gpu([vsr_vae.patcher], force_full_load=True)
                print("[AICG3D-CSR] RelayVSR VAE 已加载到显存。")
            except Exception as exc:
                print("[AICG3D-CSR] RelayVSR VAE 预加载跳过（解码时会自动加载）：%s" % exc)

            cond_out = RelayVSRConditioning.execute(model=vsr_model, images=images)
            vsr_positive, vsr_latent = cond_out.result[0], cond_out.result[1]
            vsr_guider = Guider_Basic(vsr_model)
            vsr_guider.set_conds(vsr_positive)
            vsr_sig = comfy.samplers.calculate_sigmas(
                vsr_model.get_model_object("model_sampling"), "simple", 1)
            vsr_noise = comfy.sample.prepare_noise(vsr_latent["samples"], seed)
            print("[AICG3D-CSR] RelayVSR 放大：%s ｜ %d 帧 ｜ 1 步 ｜ 细节 %.2f" % (
                tag.upper(), int(images.shape[0]), float(p.get("rvsr_detail", 1.0))))
            vsr_out = vsr_guider.sample(
                vsr_noise, vsr_latent["samples"],
                comfy.samplers.sampler_object("euler"), vsr_sig,
                disable_pbar=True, seed=seed,
            )
            # Guider 返回的是 latent torch.Tensor，而原生 VSRDecode 接收
            # ComfyUI LATENT 字典并读取 samples["samples"]。
            vsr_samples = vsr_out.get("samples") if isinstance(vsr_out, dict) else vsr_out
            ups = VSRDecode.execute(
                vae=vsr_vae, samples={"samples": vsr_samples}, images=images,
                detail=float(p.get("rvsr_detail", 1.0)),
            ).result[0]
            images = ups.detach().cpu().float().clamp_(0, 1)
            timer.step(97, "RelayVSR 放大完成（%s → %dx%d）" % (
                tag.upper(), int(images.shape[2]), int(images.shape[1])))

        fps = Fraction(H3_FPS, 1)
        video = InputImpl.VideoFromComponents(
            Types.VideoComponents(images=images, frame_rate=fps, audio=audio)
        )

        saved = ""
        if p.get("save_output", True):
            fmt = p["format"]
            codec = p["codec"]
            if fmt == "mov" and codec not in ("prores", "auto"):
                codec = "prores"
            if fmt == "webm" and codec == "h264":
                codec = "av1"
            if fmt in ("mp4", "mkv") and codec == "prores":
                fmt = "mov"
            w, h = int(images.shape[2]), int(images.shape[1])
            full_output_folder, filename, counter, _sub, _pre = folder_paths.get_save_image_path(
                p["filename_prefix"], folder_paths.get_output_directory(), w, h
            )
            ext = Types.VideoContainer.get_extension(fmt)
            file = "%s_%05d_.%s" % (filename, counter, ext)
            full_path = os.path.join(full_output_folder, file)
            kwargs = {
                "format": Types.VideoContainer(fmt),
                "codec": Types.VideoCodec(codec),
                "crf": int(p["crf"]),
            }
            try:
                video.save_to(full_path, preset=str(p.get("preset", "medium")), **kwargs)
            except TypeError:
                video.save_to(full_path, **kwargs)
            saved = full_path

        timer.done("已保存成片")
        print("[AICG3D-CSR] 成片：%s ｜ 总耗时 %s ｜ %d 段 / %d 帧 / %dx%d / %s 音轨%s" % (
            saved or "（未保存）", timer.fmt(time.perf_counter() - timer.t0),
            n_seg, int(images.shape[0]), int(images.shape[2]), int(images.shape[1]),
            "有" if audio else "无",
            " ｜ 已 RelayVSR 放大" if bool(p.get("rvsr_enable", False)) else ""))
        if bundle.get("notice"):
            print("[AICG3D-CSR] 注意：" + bundle["notice"])

        return io.NodeOutput(video, saved)
