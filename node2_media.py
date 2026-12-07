"""节点②：素材载入 —— 参考视频 + 九宫格参考图（图像 1~图像 9）。

界面全部由 web/aicg3d_csr.js 渲染：点击格子直接上传、点叉删除、按钮增减格子；
图像与参考视频的路径下拉框全部隐藏，仅作为数据载体保留（值由前端写入）。
图像槽位默认展开 3 格（九宫格布局）；「场景图槽位」指定哪一格算场景参考
（默认 图像3），后端仍按「角色/物品在前、场景在后」的顺序绑定 <Picture i>，
节点③的自动模板与绑定预览逻辑不变。
"""

import re
from fractions import Fraction

import torch
import folder_paths
from comfy_api.latest import io, InputImpl
from comfy_api.latest._input_impl.video_types import conformed_frame_indices

from .common import (
    H3_ONEWIRE,
    H3_FPS,
    CANVAS_MULTIPLE,
    TRAINED_MIN_FRAMES,
    TRAINED_MAX_FRAMES,
    input_files,
    load_rgb_image,
    resize_frames,
    slice_audio,
    snap_multiple,
    frame_advice,
    human_note,
)

# 载入阶段的安全上限：源帧最长边超过它就等比缩小（省内存，画质基本无损）
SOURCE_MAX_SIDE = 1024

TOTAL_SLOTS = 9            # 图像 1~图像 9，九宫格
DEFAULT_OPEN = 3           # 默认展开 3 格
SCENE_SLOT_DEFAULT = "图像3"
SCENE_SLOT_OPTIONS = ["无"] + ["图像%d" % i for i in range(1, TOTAL_SLOTS + 1)]

# 分辨率预设与高宽比：预设按「横屏取高、竖屏取宽」换算，再对齐 32 倍数
RESOLUTION_OPTIONS = ["360p", "480p", "540p", "576p", "720p", "1080p", "自定义"]
ASPECT_OPTIONS = ["1:1", "4:5", "5:4", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "9:21", "21:9"]


def parse_ratio(text):
    """'16:9' -> 16/9；解析失败回退 16:9。"""
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*[:：]\s*(\d+(?:\.\d+)?)\s*$", str(text or ""))
    if not m:
        return 16.0 / 9.0
    denom = float(m.group(2))
    if denom <= 0:
        return 16.0 / 9.0
    return float(m.group(1)) / denom


def parse_resolution(text):
    """'720p' -> 720；解析失败回退 480。"""
    m = re.search(r"(\d+)", str(text or ""))
    return int(m.group(1)) if m else 480


def size_from_resolution(resolution, aspect_ratio):
    """按预设分辨率与高宽比换算宽高（横屏取高、竖屏取宽），并对齐 32 倍数。"""
    res = parse_resolution(resolution)
    ratio = parse_ratio(aspect_ratio)
    if ratio >= 1.0:
        h = float(res)
        w = res * ratio
    else:
        w = float(res)
        h = res / ratio
    return snap_multiple(w), snap_multiple(h)


def frame_rate_fraction(value, fallback=H3_FPS):
    """把视频帧率转成精确分数；无效值回退到 H3 输出帧率。"""
    try:
        rate = value if isinstance(value, Fraction) else Fraction(str(value))
    except (TypeError, ValueError, ZeroDivisionError):
        rate = Fraction(fallback, 1)
    if rate <= 0:
        rate = Fraction(fallback, 1)
    return rate


class AICG3DMediaStage(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        videos = input_files(("video",), allow_none=True)
        images = input_files(("image",), allow_none=True)

        image_inputs = []
        for i in range(1, TOTAL_SLOTS + 1):
            tip = "参考图 %d：角色、物品、道具、场景图都可以放，点击九宫格上传、点叉删除。" % i
            if i == 3:
                tip += "默认作为场景参考（可在「场景图槽位」里修改）。"
            image_inputs.append(
                io.Combo.Input("image_%d" % i, options=images,
                               display_name="图像 %d" % i, tooltip=tip)
            )

        return io.Schema(
            node_id="AICG3DMediaStage",
            display_name="② 素材载入（参考视频 + 参考图）",
            category="AICG3D-CSR/人物场景替换",
            description=(
                "只负责素材：被替换的参考视频与图像 1~9 的九宫格参考图"
                "（界面点击上传、点叉删除、按钮增减格子），以及裁切起点、替换时长、画面宽高。"
                "「场景图槽位」指定哪一格作为场景参考；路径下拉框已隐藏，仅作为数据载体。"
            ),
            inputs=[
                H3_ONEWIRE.Input("bundle", display_name="任务数据包"),
                io.Model.Input(
                    "accel_model",
                    optional=True,
                    display_name="加速/替换模型（可选）",
                    tooltip=(
                        "在节点①和本节点之间插任意「模型进→模型出」的第三方加速/量化/注意力优化节点："
                        "节点①「加速模型接口」→ 加速节点 → 接到这里。接了就用加速后的模型；"
                        "不接（或删掉加速节点）则自动回落到数据包里的原模型，随时增删都不影响运行。"
                    ),
                ),
                io.Combo.Input(
                    "source_video",
                    options=videos,
                    display_name="参考视频（原片）",
                    tooltip=(
                        "要被替换的视频。界面上点击视频区直接上传、点叉删除；该下拉框已隐藏，仅作为数据载体。"
                        "它只作为条件（动作/运镜/台词时序），不会再走一次去噪重绘。选“无”则纯靠参考图生成新视频。"
                    ),
                ),
                io.Float.Input("trim_start_seconds", default=0.0, min=0.0, max=3600.0, step=0.1,
                               display_name="裁切起点（秒）",
                               tooltip="从参考视频的第几秒开始取。"),
                io.Float.Input("duration_seconds", default=5.2, min=0.2, max=90.0, step=0.1,
                               display_name="替换时长（秒）",
                               tooltip=("替换的时间长度，最终成片按设定的秒数精确裁齐。"
                                        "参考视频会先统一到 H3 的 24fps 时间轴，模型内部生成长度"
                                        "再自动向上补齐到合法帧数（17k+5）。训练区间约 5.2~15 秒；"
                                        "配合「替换分段数」可以做长视频。")),
                io.Int.Input("split_count", default=1, min=1, max=20, step=1,
                             display_name="替换分段数",
                             tooltip=("把替换时长切分成 N 段，逐段替换后无缝合并成一个成片。"
                                      "1 = 不切分。**只给 15 秒以上的长视频用**：15 秒内（362 帧）请直接单段生成。"
                                      "每段必须 ≥124 帧（5.2 秒，训练下限），分段数超出会自动下调："
                                      "30 秒填 3~5，60 秒填 6~10；分段太碎会出现段间人物漂回、画面拼凑感。")),
                io.Int.Input("context_frames", default=22, min=0, max=39, step=1,
                             display_name="分段衔接帧（上下文）",
                             tooltip=("多段替换时，每段参考视频向前多取的上下文帧数，并把上一段"
                                      "生成结果的尾帧经 AddGuide 钉进本段开头——保证段间背景、"
                                      "人物位置、曝光连续，不漂移。22 = 一个完整引导片段"
                                      "(H3 引导片段合法长度为 5/22/39)；0 = 关闭衔接（各段完全独立，"
                                      "段间可能背景/曝光不一致）。会略微增加每段生成长度与耗时。")),
                io.Combo.Input(
                    "resolution",
                    options=RESOLUTION_OPTIONS,
                    default="自定义",
                    display_name="分辨率",
                    tooltip=(
                        "预设档位按像素高度（横屏）或宽度（竖屏）取值：360p / 480p / 540p / 576p / 720p / 1080p，"
                        "配合「高宽比」自动算出宽高并 32 倍数对齐；选“自定义”则使用下面的宽/高。"
                        "16GB 显存建议 360p~540p；1080p 非常吃显存，务必保持分块解码。"
                    ),
                ),
                io.Combo.Input(
                    "aspect_ratio",
                    options=ASPECT_OPTIONS,
                    default="16:9",
                    display_name="高宽比",
                    tooltip=(
                        "画面比例：1:1 / 4:5 / 5:4 / 2:3 / 3:2 / 3:4 / 4:3 / 9:16 / 16:9 / 9:21 / 21:9。"
                        "与「分辨率」预设配合自动算出最终宽高；「分辨率」选“自定义”时此项不生效。"
                    ),
                ),
                io.Int.Input("width", default=736, min=64, max=2048, step=CANVAS_MULTIPLE,
                             display_name="宽度（自定义时生效）",
                             tooltip="「分辨率 = 自定义」时的生成宽度，必须是 32 的倍数。常用 736x416 / 960x544。"),
                io.Int.Input("height", default=416, min=64, max=2048, step=CANVAS_MULTIPLE,
                             display_name="高度（自定义时生效）",
                             tooltip="「分辨率 = 自定义」时的生成高度，必须是 32 的倍数。16GB 显存建议不超过 960x544。"),
                io.Combo.Input(
                    "scene_slot",
                    options=SCENE_SLOT_OPTIONS,
                    default=SCENE_SLOT_DEFAULT,
                    display_name="场景图槽位",
                    advanced=True,
                    tooltip=(
                        "指定哪一格图像作为场景参考（自动模板会把它绑定为场景，节点③预览图里显示为场景图）。"
                        "默认 图像3（九宫格里橙色标注）；只换人、不换场景时选“无”，此时所有格子都算角色/物品图。"
                    ),
                ),
            ] + image_inputs,
            outputs=[H3_ONEWIRE.Output(display_name="任务数据包")],
        )

    @classmethod
    def execute(cls, bundle, accel_model=None, **p) -> io.NodeOutput:
        if not isinstance(bundle, dict) or "model" not in bundle:
            raise RuntimeError("上游节点①没有把模型数据包传进来。")

        # ---- 第三方加速节点接入：接了就用加速后的模型，没接用数据包原模型 ----
        if accel_model is not None:
            bundle = dict(bundle)
            bundle["model"] = accel_model
            print("[AICG3D-CSR] 已接入外部加速/替换模型（本链路将使用它采样）。")

        # ---- 画布尺寸：「分辨率预设 + 高宽比」自动换算，或“自定义”用宽/高 ----
        if str(p.get("resolution") or "自定义") != "自定义":
            width, height = size_from_resolution(p.get("resolution"), p.get("aspect_ratio"))
        else:
            width = snap_multiple(int(p["width"]))
            height = snap_multiple(int(p["height"]))

        # ---- 场景图槽位：指定哪一格算场景（默认 图像3；“无”则全部算角色/物品）----
        scene_idx = None
        m = re.search(r"(\d+)", str(p.get("scene_slot") or "无"))
        if m:
            scene_idx = min(TOTAL_SLOTS, max(1, int(m.group(1))))

        char_images, scene_images = [], []
        char_names, scene_names = [], []
        char_slots, scene_slots = [], []
        for i in range(1, TOTAL_SLOTS + 1):
            name = p.get("image_%d" % i, "none")
            if not name or name == "none":
                continue
            img = load_rgb_image(name)
            if scene_idx == i:
                scene_images.append(img)
                scene_names.append(name)
                scene_slots.append(i)
            else:
                char_images.append(img)
                char_names.append(name)
                char_slots.append(i)

        src = p.get("source_video", "none")
        frames = None
        audio = None
        audio_full = None
        seg_plan = []       # [(源帧偏移, 该段替换帧数, 上下文前缀帧数)]，各段首尾无缝衔接
        seg_audios = []     # 每段的音轨（AUDIO dict 或 None）；带前缀的段窗口向前扩
        advice = ""
        ctx = max(0, min(39, int(p.get("context_frames") or 0)))

        if src and src != "none":
            path = folder_paths.get_annotated_filepath(src)
            comp = InputImpl.VideoFromFile(path).get_components()
            source_fps = frame_rate_fraction(comp.frame_rate)
            target_fps = Fraction(H3_FPS, 1)
            start = float(p["trim_start_seconds"])
            duration_seconds = max(0.0, float(p["duration_seconds"]))
            desired_frames = max(1, int(round(duration_seconds * H3_FPS)))
            source_count = int(comp.images.shape[0])
            a0 = min(source_count, max(0, int(round(start * float(source_fps)))))
            source_avail = max(0, source_count - a0)
            source_take = min(
                source_avail,
                max(1, int(round(duration_seconds * float(source_fps)))),
            )
            if source_take < 5:
                raise RuntimeError("参考视频可用帧数太少（<5 帧），请检查裁切起点与时长。")

            # 先按源视频时间裁切，再只用一次统一的 24fps 时间轴。
            # 不能拿源帧数直接分段：30fps 的 6 秒有 180 帧，若直接按 24fps
            # 封装就会变成 7.5 秒。这里复用 ComfyUI 的 conformed_frame_indices，
            # 30/60/29.97fps 的 6 秒都会稳定得到 144 帧。
            source_frames = comp.images[a0:a0 + source_take]
            conform_indices = conformed_frame_indices(source_take, source_fps, target_fps)
            frames = source_frames[conform_indices]
            total_timeline = int(frames.shape[0])
            if total_timeline < 5:
                raise RuntimeError("参考视频归一化到 24fps 后可用帧数太少（<5 帧）。")
            timeline_seconds = total_timeline / float(H3_FPS)

            # ---- 分段规划：在 24fps 时间轴上精确切分，各段无缝覆盖整个时长 ----
            n_seg = max(1, min(20, int(p.get("split_count") or 1)))
            seg_note = ""
            if n_seg > 1:
                # 质量防线：每段不得低于训练下限 124 帧，否则 ref2va 的身份一致性
                # 会明显下降（衔接帧一结束就容易漂回原人物）——自动减少分段数
                max_by_len = max(1, total_timeline // TRAINED_MIN_FRAMES)
                if n_seg > max_by_len:
                    seg_note = ("质量保护：每段不足 %d 帧时身份一致性明显下降（易漂回原人物），"
                                "分段数已从 %d 自动调整为 %d；%d 帧以内建议直接单段生成。"
                                % (TRAINED_MIN_FRAMES, n_seg, max_by_len, TRAINED_MAX_FRAMES))
                    n_seg = max_by_len
            if n_seg <= 1:
                use = total_timeline
                seg_plan = [(0, use, 0)]
                length = use
                audio = slice_audio(comp.audio, H3_FPS * 1000, start, start + use / H3_FPS)
                seg_audios = [audio]
            else:
                # 各段按精确帧数切分、首尾无缝覆盖全段，最后一段吃掉全部剩余帧，
                # 不再snap向下对齐——结尾不会留下没替换的零头
                base = max(1, total_timeline // n_seg)
                off = 0
                for i in range(n_seg):
                    ln = (total_timeline - off) if i == n_seg - 1 else base
                    seg_plan.append((off, ln, min(ctx, off) if i > 0 else 0))
                    off += ln
                for (o, ln, pre) in seg_plan:
                    # 音轨条件窗口与参考视频窗口一致：从 off-pre 到 off+ln
                    seg_audios.append(slice_audio(
                        comp.audio, H3_FPS * 1000,
                        start + (o - pre) / H3_FPS, start + (o + ln) / H3_FPS))
                length = seg_plan[0][1]      # 单段典型长度（bundle 兼容字段）
                audio = seg_audios[0]
                seg_sec = base / H3_FPS
                seg_note = ("分段替换：%d 段 ｜ 每段约 %.1f 秒（首段 %d 帧）" % (len(seg_plan), seg_sec, base))
                if ctx > 0:
                    seg_note += " ｜ 段间衔接 %d 帧（上下文+尾帧引导）" % ctx
                if base < TRAINED_MIN_FRAMES:
                    seg_note += "，低于训练常用区间（124 帧/5.2 秒），每段质量可能下降，建议减少分段数"
                elif base > TRAINED_MAX_FRAMES:
                    seg_note += "，超出训练常用区间（362 帧/15 秒），建议增加分段数"
            advice = human_note([seg_note])

            # 整段源音轨（与输出时间线对齐）：供节点④「保留源音轨」原声直通。
            # 分段时 bundle["audio"] 只是第一段（做条件用），直通必须用整段，否则前段有声后段静音。
            audio_full = slice_audio(comp.audio, H3_FPS * 1000,
                                     start, start + timeline_seconds)
            if int(frames.shape[0]) < 5:
                raise RuntimeError("参考视频可用帧数太少（<5 帧），请检查裁切起点与时长。")
            if source_fps != target_fps:
                rate_note = ("帧率归一：源 %.3f fps → 输出 %d fps；%.3f 秒 = %d 帧。"
                             % (float(source_fps), H3_FPS, timeline_seconds, total_timeline))
                advice = human_note([rate_note, advice])
            if total_timeline < desired_frames:
                advice = human_note([
                    advice,
                    ("源视频或裁切范围不足：目标 %d 帧，实际只有 %d 帧（%.3f 秒）。"
                     % (desired_frames, total_timeline, timeline_seconds)),
                ])

            # 只做省内存的等比缩小，最后的画布缩放交给节点③
            sh, sw = int(frames.shape[1]), int(frames.shape[2])
            if max(sh, sw) > SOURCE_MAX_SIDE:
                scale = SOURCE_MAX_SIDE / float(max(sh, sw))
                frames = resize_frames(
                    frames,
                    max(CANVAS_MULTIPLE, int(sw * scale) // CANVAS_MULTIPLE * CANVAS_MULTIPLE),
                    max(CANVAS_MULTIPLE, int(sh * scale) // CANVAS_MULTIPLE * CANVAS_MULTIPLE),
                    "lanczos",
                )
            frames = frames.contiguous().to(torch.float32).clamp_(0, 1)
        else:
            length = max(5, int(round(float(p["duration_seconds"]) * H3_FPS)))
            seg_plan = [(0, length, 0)]
            seg_audios = [None]
            if not char_images and not scene_images:
                raise RuntimeError("没有参考视频时，至少要上传一张图像（九宫格里点格子），否则无法替换。")

        if not char_images and not scene_images:
            raise RuntimeError("请至少上传一张参考图（九宫格里的图像 1~9）。")

        advice2 = frame_advice(length) if len(seg_plan) <= 1 else ""

        bundle = dict(bundle)
        bundle.update({
            "frames": frames,
            "char_images": char_images,
            "scene_images": scene_images,
            "char_names": char_names,
            "scene_names": scene_names,
            "char_slots": char_slots,
            "scene_slots": scene_slots,
            "audio": audio,
            "audio_full": audio_full,
            "segments": seg_plan,
            "seg_audios": seg_audios,
            "context_frames": ctx,
            "width": width,
            "height": height,
            "length": length,
            "notice": human_note([advice, advice2]),
        })

        print("[AICG3D-CSR] 素材：参考视频 %d 帧 + 图像 %d 张（角色/物品 %d + 场景 %d，场景槽位=%s）｜ 分段 %d 段 ｜ %dx%d" % (
            0 if frames is None else int(frames.shape[0]),
            len(char_images) + len(scene_images), len(char_images), len(scene_images),
            ("图像%d" % scene_idx) if scene_idx else "无",
            len(seg_plan), width, height))
        if bundle["notice"]:
            print("[AICG3D-CSR] 提示：" + bundle["notice"])

        return io.NodeOutput(bundle)
