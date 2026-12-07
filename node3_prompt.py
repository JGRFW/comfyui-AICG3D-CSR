"""节点③：提示词与参考绑定 + 全部生成设置（音频、采样器、调度器、步数、种子）+ 底部预览。

把 ①② 传下来的模型、参考视频帧、角色/物品图、场景图喂给原生 MiniMax H3
ReferenceToVideo（ref2va），生成正向条件与音视频 latent；可选再用 AddGuide 钉住首/尾帧。
节点底部会显示一张「参考绑定预览图」，用来确认替换关系真的对上了。
"""

import re

import torch
from comfy_api.latest import io, ui
from comfy_extras.nodes_minimax_h3 import (
    MiniMaxH3ReferenceToVideo,
    MiniMaxH3AddGuide,
)
import comfy.samplers

from .common import (
    H3_ONEWIRE,
    H3_FPS,
    CANVAS_MULTIPLE,
    fit_size,
    resize_frames,
    slice_audio,
    snap_multiple,
    snap_up_frames,
    human_note,
    build_montage,
    report_progress,
    StageTimer,
)

from .templates_csr import (
    PROMPT_STYLES,
    STYLE_FOR_MODE,
    style_for_mode,
    normalize_style,
    build_template,
    _pic,
)

SAMPLERS = list(comfy.samplers.KSampler.SAMPLERS)
SCHEDULERS = list(comfy.samplers.KSampler.SCHEDULERS)

MODES = ["换人+换场景", "只换人物(保留原场景)", "只换场景(保留原人物)", "只重绘风格与光线"]
GUIDES = ["不使用引导帧", "引导首帧(参考视频第0帧)", "引导尾帧(参考视频最后帧)"]
PROMPT_MODES = ["自动模板(不推荐)", "自定义提示词(推荐)"]
AUDIO_MODES = ["保留源音轨(推荐)", "重新生成音频", "静音"]

TOTAL_SLOTS = 9          # 与节点②的九宫格一致

# 「0-1=图像1」「0~1 图片1」「1.5-3：图像 2」都能认
TIME_SLOT_RE = re.compile(
    r"(?P<a>\d+(?:\.\d+)?)\s*(?:-|~|～|—|–|至|到)\s*(?P<b>\d+(?:\.\d+)?)"
    r"\s*(?:=|:|：|＝|->|→|>)?\s*"
    r"(?:图像|图片|图|Picture|picture|IMG|img)?\s*(?P<n>\d+)\s*$"
)

PIC_TAG_RE = re.compile(r"<Picture\s*(\d+)>")


def split_slot_lines(text):
    """把误写在提示词里的时间表行抽出来。返回 (抽出的行, 抽完之后剩下的文本)。

    用户的典型误用：把 `0-2=图像1` 写进「自定义提示词」或「补充提示词」，而真正生效的
    「按时间段换人」是空的 —— 结果是整片单段生成、两张人物图同时注入，模型只会挑一个换。
    """
    keep, moved = [], []
    for raw in str(text or "").split("\n"):
        probe = raw.strip().replace("秒", "").replace(" ", "").replace("\t", "")
        if probe and TIME_SLOT_RE.search(probe) and TIME_SLOT_RE.search(probe).group(0) == probe:
            moved.append(raw.strip())
        else:
            keep.append(raw)
    return moved, "\n".join(keep).strip()


def parse_time_slots(text, total_seconds, fps=H3_FPS):
    """把「0-1=图像1; 1-6=图像2」解析成帧区间 [(起始帧, 结束帧, 图像槽位), ...]（左闭右开）。

    规则：
    - 每个时间段写成 `开始-结束=图像N`，单位秒，小数可以带（0.6-1.4=图像1）；
    - 多个时间段用换行或分号隔开，按开始时间自动排序；
    - 视频开头/结尾没写到的部分，用最近的那一段自动补满；
    - 每段不足 H3 最小 5 帧（约 0.2 秒）时自动向后扩到 5 帧。
    """
    entries = []
    for raw in re.split(r"[\n\r;；]+", str(text or "")):
        line = raw.strip()
        if not line:
            continue
        probe = line.replace("秒", "").replace(" ", "").replace("\t", "")
        m = TIME_SLOT_RE.search(probe)
        if not m:
            raise RuntimeError(
                "「按时间段换人」第 %d 行看不懂：%s。正确写法如 0-1=图像1（每行一段，或用分号隔开）。" % (len(entries) + 1, line))
        a, b, idx = float(m.group("a")), float(m.group("b")), int(m.group("n"))
        if b <= a:
            raise RuntimeError("「按时间段换人」的 %s：结束时间必须大于开始时间。" % line)
        if not 1 <= idx <= TOTAL_SLOTS:
            raise RuntimeError("「按时间段换人」的 %s：图像编号必须 1~%d（对应节点②九宫格的图像 N）。" % (line, TOTAL_SLOTS))
        entries.append((a, b, idx))

    if not entries:
        return []

    total_frames = max(1, int(round(float(total_seconds) * fps)))
    entries.sort(key=lambda e: (e[0], e[1]))
    plan = []
    for a, b, idx in entries:
        f0 = max(0, min(total_frames - 1, int(round(a * fps))))
        f1 = max(f0 + 5, min(total_frames, int(round(b * fps))))
        plan.append([f0, f1, idx])
    plan[0][0] = 0
    plan[-1][1] = total_frames
    for i in range(1, len(plan)):
        if plan[i][0] > plan[i - 1][1]:
            plan[i - 1][1] = plan[i][0]        # 中间空档：上一段延续到下一段起点
        elif plan[i][0] < plan[i - 1][1]:
            plan[i][0] = plan[i - 1][1]        # 写重叠了：后一段让位，避免同一帧算两段
        if plan[i][1] - plan[i][0] < 5:
            plan[i][1] = min(total_frames, plan[i][0] + 5)
    out = [(f0, f1, idx) for f0, f1, idx in plan if f1 > f0]
    return out


def renumber_pictures(text, mapping):
    """按映射改写 <Picture i> 编号（时间段换人时，每段只有自己那张人物图）。"""
    def _sub(m):
        old = int(m.group(1))
        return "<Picture %d>" % int(mapping.get(old, old))
    return PIC_TAG_RE.sub(_sub, str(text or ""))


def clamp_pictures(text, n_bound):
    """把超出「本段实际绑定图数」的 <Picture i> 指回 <Picture 1>，避免 H3 报缺参考。"""
    def _sub(m):
        v = int(m.group(1))
        return "<Picture %d>" % (v if 1 <= v <= max(1, int(n_bound)) else 1)
    return PIC_TAG_RE.sub(_sub, str(text or ""))


# 提示词模板已拆到 templates_csr.py：三套格式按替换模式定制
# （AICG3D换人 / AICG3D换景 / AICG3D换人换景），build_template 由其提供。


class AICG3DPromptStage(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="AICG3DPromptStage",
            display_name="③ 提示词·参考绑定·生成设置",
            category="AICG3D-CSR/人物场景替换",
            description=(
                "组装 <Video 1>/<Picture i>/<Audio 1> 参考指令（H3 没有 negative，也没有 cfg），"
                "并在这里设置音频处理、参考图尺寸、采样步数、采样器、调度器与种子。"
                "节点底部显示参考绑定预览图，运行时会显示进度。"
            ),
            inputs=[
                H3_ONEWIRE.Input("bundle", display_name="任务数据包"),
                # 折叠开关放第一位：默认收起下面的高级项，节点不会长到看不见提示词。
                # 这是个只给前端用的开关（后端只用来记录状态），值是原生开关控件，随工作流保存。
                io.Boolean.Input("show_settings", default=False, display_name="生成设置",
                                 tooltip=("打开后展开「引导帧 / 音频处理 / 参考图尺寸 / 缩放 / 采样步数 / 采样器 / "
                                          "调度器 / 去噪强度 / 随机种子」这些高级项；关掉只折叠显示，值照常生效。")),
                io.Combo.Input("prompt_mode", options=PROMPT_MODES, default=PROMPT_MODES[1],
                               display_name="提示词方式",
                               tooltip=("自定义提示词(推荐)：直接用你自己写的原文，节点上只保留一个可缩放的提示词框，"
                                        "替换模式 / 提示词格式 / 补充提示词全部收起。"
                                        "自动模板(不推荐)：内置三套模板按替换模式自动生成英文成片描述，"
                                        "写法固定，改不动细节，实测容易换不干净，只作为没思路时的起点。")),
                io.Combo.Input("mode", options=MODES, default=MODES[0],
                               display_name="替换模式",
                               tooltip="自动模板下决定写哪一套：换人+换场景 / 只换人物 / 只换场景 / 只重绘。"
                                       "选好后「提示词格式」会自动对齐到同一模式对应的那一套。"),
                io.Combo.Input("prompt_style", options=PROMPT_STYLES, default=PROMPT_STYLES[0],
                               display_name="提示词格式",
                               tooltip=("三套都是本插件自研的六块结构，用陈述句描述「完成后的成片」，8 步 euler 即可从第 0 帧完成替换。\n"
                                        "AICG3D换人：只换人物，原场景 / 原光线 / 原构图全部保留。\n"
                                        "AICG3D换景：只换环境，人物身份、动作、运镜原样保留。\n"
                                        "AICG3D换人换景：人物与环境同时替换，环境段先行（实测只有这样场景才能全程钉住参考图）。\n"
                                        "与替换模式不一致时会自动纠正到匹配的那一套。")),
                io.String.Input("prompt", multiline=True, dynamic_prompts=True, display_name="自定义提示词", default=(
                    "Replace the person in <Video 1> with the character shown in <Picture 1>. "
                    "Keep the new character's face, hair and clothing identical to <Picture 1> in every frame, from the very first frame. "
                    "Move the whole scene into the environment of <Picture 2>. "
                    "Preserve the action, timing, camera movement and framing of <Video 1>. No flicker, no identity drift."
                ), tooltip=("提示词方式=自定义 时使用。标签编号要和参考顺序一致：先所有图片(<Picture i>)，再 <Video 1>"
                            "（它的声音是 <Audio 1>，写在 <Video 1> 前面）。")),
                io.String.Input("prompt_extra", multiline=True, dynamic_prompts=True, display_name="补充提示词", default="",
                                tooltip="追加到自动模板后面的补充说明（镜头语言、服装、情绪、触发词、禁止项等）。"),
                io.Combo.Input("guide_frame", options=GUIDES, default=GUIDES[0],
                               display_name="引导帧",
                               tooltip=("引导帧会把参考视频的某一帧原样钉进生成结果。只在「只重绘风格与光线」模式下"
                                        "有正面意义；所有替换类模式（换人+换场景 / 只换人物 / 只换场景）下它钉的是"
                                        "原画面——原人物或原环境——会直接锁死替换，插件会自动跳过并提示。")),
                io.Combo.Input("audio_mode", options=AUDIO_MODES, default=AUDIO_MODES[0],
                               display_name="音频处理",
                               tooltip=("保留源音轨：原视频的声音原声直通输出（音画严格对齐），同时作为 <Audio 1> 条件引导口型与台词时序；"
                                        "重新生成音频：不喂原声，让模型按新画面自己配音（时长可能与画面不齐）；静音：解码后丢弃音轨。")),
                io.Combo.Input("ref_image_size", options=["match", "max"], default="match",
                               display_name="参考图尺寸",
                               tooltip="match 把参考图缩到与生成画布相当的像素量（快）；max 用 2048 短边，身份还原更好但明显更慢。"),
                io.Boolean.Input("downscale_source", default=True, display_name="参考视频缩放到画布", advanced=True,
                                 tooltip="把参考视频帧等比缩到生成画布附近再编码（强烈建议开启，1080p 源会非常慢）。"),
                io.Combo.Input("upscale_method", options=["lanczos", "bislerp", "nearest-exact"], default="lanczos",
                               display_name="缩放算法", advanced=True),
                io.Int.Input("steps", default=8, min=1, max=200, display_name="采样步数",
                             tooltip="三套 AICG3D 格式都是 8 步 euler 即可从第 0 帧完成替换"
                                     "（同种子实测：124 帧 84 秒，比 16 步 er_sde 快一倍且场景更忠实）。"
                                     "只有换成自定义提示词时才可能需要 16 步以上。"),
                io.Combo.Input("sampler_name", options=SAMPLERS,
                               default="euler",
                               display_name="采样器",
                               tooltip="默认 euler：三套 AICG3D 格式在 8 步下实测最快且质量最好。"),
                io.Combo.Input("scheduler", options=SCHEDULERS,
                               default="beta" if "beta" in SCHEDULERS else "normal",
                               display_name="调度器",
                               tooltip="beta 对 H3 的少步数采样更友好；换成 normal 也能跑，只是低步数下更抖。"),
                io.Float.Input("denoise", default=1.0, min=0.0, max=1.0, step=0.05, display_name="去噪强度", advanced=True,
                               tooltip="1.0 = 从纯噪声重绘（替换最彻底）。0.6~0.8 会保留更多原片结构与画质。"),
                io.Int.Input("seed", default=2608102201, min=0, max=0xffffffffffffffff,
                             control_after_generate=True, display_name="随机种子",
                             tooltip="换人效果不理想时先换种子，再动 LoRA 强度。"),
                # 放在最后一位：老工作流存下来的 widgets_values 是「前 N 个控件」的值，
                # 新控件追加在末尾才不会把已有设置整体错位一格。
                io.String.Input("time_slots", multiline=True, dynamic_prompts=True, display_name="按时间段换人", default="",
                                tooltip=("想把视频里「前几秒换成图像1的人、后几秒换成图像2的人」就填这里，每行一段：\n"
                                         "0-1=图像1\n"
                                         "1-6=图像2\n"
                                         "（单位秒，图像编号对应节点②九宫格的「图像 N」。）\n"
                                         "填了之后：视频按这些时间点切成对应段，每段只注入它自己那一个人物图、单独采样，"
                                         "最后按时间顺序拼成一条成片——所以能真正按时间换人（实测 0-1 秒是图像1、"
                                         "1 秒之后是图像2）。留空 = 关闭，仍按整段一次替换。")),
            ],
            outputs=[H3_ONEWIRE.Output(display_name="任务数据包")],
        )

    @classmethod
    def execute(cls, bundle, **p) -> io.NodeOutput:
        if not isinstance(bundle, dict) or "length" not in bundle:
            raise RuntimeError("上游节点②没有把素材与画面尺寸传进来。")

        timer = StageTimer(total=3.0, label="③ 参考绑定")
        report_progress(0, 3)

        clip = bundle["clip"]
        vae = bundle["vae"]
        audio_vae = bundle.get("audio_vae")
        width = int(bundle["width"])
        height = int(bundle["height"])
        length = int(bundle["length"])
        audio_mode = p["audio_mode"]

        frames = bundle.get("frames")
        char_images = list(bundle.get("char_images") or [])
        scene_images = list(bundle.get("scene_images") or [])
        audio = bundle.get("audio")

        # ---- 提示词格式自动对齐（三套格式各自绑定一种替换模式）----
        _mode_str = str(p.get("mode") or "")
        _style_in = normalize_style(p.get("prompt_style"), _mode_str)
        _style_should = style_for_mode(_mode_str) if _mode_str != "只重绘风格与光线" else _style_in
        if _style_in != _style_should:
            print("[AICG3D-CSR] 提示词格式已自动对齐：%s → %s（格式与替换模式必须一致，否则要替换的内容"
                  "不会被写进提示词）。" % (_style_in, _style_should))
        _style_final = _style_should

        # ---- 模式 × LoRA 冲突检测 + 路线导航（多轮同种子实测结论，勿删）----
        try:
            _applied = list((bundle.get("log_model") or [None, []])[1] or [])
        except Exception:
            _applied = []
        _swap_lora_on = any("character_swap" in str(x).lower() for x in _applied)
        if _mode_str == "只换场景(保留原人物)":
            if _swap_lora_on:
                print("[AICG3D-CSR] ⚠ 冲突：当前是「只换场景(保留原人物)」，但节点①仍挂载 character_swap "
                      "人物替换 LoRA（%s）。该 LoRA 的训练目标就是替换人物，只要挂着就会重绘人物，"
                      "与模式下拉框无关——这就是只换场景时人物也被换掉的原因。请关闭该 LoRA，"
                      "或改用推荐链路。" % "、".join(str(x) for x in _applied if "character_swap" in str(x).lower()))
            print("[AICG3D-CSR] 路线建议（只换场景）：H3 单次生成难以稳定换景——源视频百余帧环境 token "
                  "压制单张场景图，画面内会时有时无（实测复现）。稳定做法：LoadVideo → 节点⑤场景合成器 + "
                  "场景图，人物保留原始像素、场景 100% 替换、无需采样。")
        elif _mode_str == "换人+换场景":
            if _swap_lora_on:
                print("[AICG3D-CSR] 注意：当前是「换人+换场景」，节点①仍挂着 character_swap 人物替换 LoRA。"
                      "该 LoRA 会把环境往源视频方向拉，与场景图指令打对台——AICG3D换人换景格式已验证能压住，"
                      "若场景仍偶发丢失，优先关掉这个 LoRA 再跑同种子对比。")
            print("[AICG3D-CSR] AICG3D换人换景格式：人物图与场景图同时注入参考，环境段先行、"
                  "按「描述成片」的思路写，不再降级为只换人物。")

        # ---- 分段计划：节点②的替换分段（无则整段一段）----
        seg_plan = list(bundle.get("segments") or [])
        seg_audios = list(bundle.get("seg_audios") or [])
        if not seg_plan:
            seg_plan = [(0, int(bundle.get("length") or (0 if frames is None else int(frames.shape[0]))), 0)]
            seg_audios = [audio] * len(seg_plan)

        # ---- 按时间段换人：把「0-1=图像1」解析成逐段计划，每段只绑自己那张人物图 ----
        # 换身份不能靠上一段尾帧做引导（那会把上一个人的脸钉进下一段），所以每段 pre 固定 0，
        # 边界完全按用户写的时间点硬切。
        char_slot_ids = list(bundle.get("char_slots") or [])
        if len(char_slot_ids) != len(char_images):
            char_slot_ids = list(range(1, len(char_images) + 1))
        slot_pos = {int(s): i for i, s in enumerate(char_slot_ids)}
        time_slots = []
        raw_slots = str(p.get("time_slots") or "").strip()
        prompt_text = str(p.get("prompt") or "")
        extra_text = str(p.get("prompt_extra") or "")
        if not raw_slots:
            # 兜底：时间表被误写进提示词时，自动搬进「按时间段换人」并把它从提示词里摘掉
            moved, cleaned = split_slot_lines(prompt_text)
            src_name = "自定义提示词"
            if not moved:
                moved, cleaned = split_slot_lines(extra_text)
                src_name = "补充提示词"
            if moved:
                raw_slots = "\n".join(moved)
                if src_name == "自定义提示词":
                    prompt_text = cleaned
                else:
                    extra_text = cleaned
                print("[AICG3D-CSR] ⚠ 「按时间段换人」是空的，但检测到「%s」里写着时间表 %s——"
                      "已自动搬过去按时间段生效。时间表只认「按时间段换人」这个框，"
                      "提示词请写替换指令本身。" % (src_name, " ｜ ".join(moved)))
        if raw_slots:
            if frames is None:
                print("[AICG3D-CSR] 「按时间段换人」已忽略：没有参考视频，没法按时间切段。")
            elif _mode_str == "只换场景(保留原人物)":
                print("[AICG3D-CSR] 「按时间段换人」已忽略：当前模式是「只换场景」，不替换人物。")
            else:
                time_slots = parse_time_slots(raw_slots, int(frames.shape[0]) / float(H3_FPS))
                missing = sorted({s for (_a, _b, s) in time_slots if s not in slot_pos})
                if missing:
                    raise RuntimeError(
                        "「按时间段换人」用到的 %s 在节点②里没有可用的<b>人物图</b>"
                        "（没上传，或那一格被设为场景图槽位）。可用的人物图槽位：%s。"
                        % ("、".join("图像%d" % s for s in missing),
                           "、".join("图像%d" % s for s in sorted(slot_pos)) or "无"))
                seg_plan = [(f0, f1 - f0, 0) for (f0, f1, _s) in time_slots]
                src_audio = bundle.get("audio_full") or audio
                seg_audios = [slice_audio(src_audio, H3_FPS * 1000,
                                          f0 / float(H3_FPS), f1 / float(H3_FPS))
                              for (f0, f1, _s) in time_slots]
                print("[AICG3D-CSR] 按时间段换人：%s ｜ 每段单独采样、自带人物图，边界按时间点直接切"
                      "（不做尾帧引导与接缝调色）" % " ｜ ".join(
                          "%.2f-%.2fs=图像%d" % (f0 / float(H3_FPS), f1 / float(H3_FPS), s)
                          for (f0, f1, s) in time_slots))
        n_seg = len(seg_plan)

        # ---- 参考视频按节点③的设置做最终画布缩放（逐段缩放，降低内存峰值）----
        method = p.get("upscale_method", "lanczos")
        tw, th = width, height
        if frames is not None and p.get("downscale_source", True):
            sw, sh = int(frames.shape[2]), int(frames.shape[1])
            tw, th = fit_size(sw, sh, width, height, max_up=1.0)
        elif frames is not None:
            tw, th = snap_multiple(int(frames.shape[2])), snap_multiple(int(frames.shape[1]))
        timer.step(1, "参考素材缩放参数就绪")

        # ---- 参考绑定：先图片（角色/物品 -> 场景），再该段的参考视频 ----
        def build_refs(char_positions, scene_positions):
            """组装一段的 ref_images；并返回这一段里人物图 / 场景图的 <Picture> 编号。"""
            refs, cpics, spics = {}, [], []
            n = 0
            for pos in char_positions:
                n += 1
                refs["ref_image_%d" % n] = char_images[pos]
                cpics.append(n)
            for pos in scene_positions:
                n += 1
                refs["ref_image_%d" % n] = scene_images[pos]
                spics.append(n)
            return refs, cpics, spics

        all_char_pos = list(range(len(char_images)))
        all_scene_pos = list(range(len(scene_images)))
        ref_images, char_pics, scene_pics = build_refs(all_char_pos, all_scene_pos)

        # 补充提示词只在自动模板下可见（自定义模式下前端会收起），所以自定义模式不再拼接，
        # 免得用户看不见的旧文字偷偷进提示词。
        prompt_extra = extra_text.strip() if p["prompt_mode"] != PROMPT_MODES[1] else ""
        keep_audio = (p["audio_mode"] == AUDIO_MODES[0] and audio_vae is not None and audio is not None)
        prompt_style = _style_final
        is_custom = p["prompt_mode"] == PROMPT_MODES[1]
        custom_text = prompt_text.strip()
        if is_custom and not custom_text:
            # 自定义提示词里只有时间表（已被搬走）或干脆空着：回落到该模式的内置模板，别让采样吃空气
            print("[AICG3D-CSR] 自定义提示词为空，本次改用「%s」的自动模板拼提示词。" % p["mode"])
            is_custom = False
        if is_custom:
            base_prompt = custom_text
        else:
            base_prompt = build_template(p["mode"], frames is not None, char_pics, scene_pics,
                                         "<Video 1>" if frames is not None else "",
                                         keep_audio=keep_audio, style=prompt_style)
        if prompt_extra:
            base_prompt = (base_prompt + " " + prompt_extra).strip()
        if not base_prompt:
            raise RuntimeError("提示词为空。")

        def seg_refs_and_prompt(k):
            """第 k 段的参考图与提示词。没有时间段表时所有段共用一套（原行为）。"""
            if not time_slots:
                return ref_images, base_prompt
            sidx = time_slots[k][2]
            pos = slot_pos[sidx]
            refs_k, cpics_k, spics_k = build_refs([pos], all_scene_pos)
            if not is_custom:
                txt = build_template(p["mode"], frames is not None, cpics_k, spics_k,
                                     "<Video 1>" if frames is not None else "",
                                     keep_audio=keep_audio, style=prompt_style)
                if prompt_extra:
                    txt = (txt + " " + prompt_extra).strip()
                return refs_k, txt
            # 自定义提示词：把全局 <Picture i> 重编号到本段
            #（本段主角=1，场景顺延；本段没注入的其他人物图也指回主角=1）
            mapping = {}
            base_n = len(char_images)
            for p_i in all_char_pos:
                mapping[p_i + 1] = 1
            for j in all_scene_pos:
                mapping[base_n + j + 1] = 1 + 1 + j
            txt = renumber_pictures(p["prompt"].strip(), mapping)
            fixed = clamp_pictures(txt, len(refs_k))
            if fixed != txt:
                print("[AICG3D-CSR] 第 %d 段提示词里的 <Picture i> 超出本段绑定的 %d 张图，"
                      "已指回 <Picture 1>（该段只注入 %s 一张人物图）。"
                      % (k + 1, len(refs_k), "图像%d" % sidx))
            return refs_k, fixed

        segments_data = []
        model_view_tiles = []      # 每段缩放补齐后的模型输入帧（预览用，只留 2 帧/段）
        for k, seg_item in enumerate(seg_plan):
            off, ln = int(seg_item[0]), int(seg_item[1])
            pre = int(seg_item[2]) if len(seg_item) > 2 else 0   # 上下文前缀帧数
            seg_audio = seg_audios[k] if k < len(seg_audios) else None
            ref_images_k, seg_prompt = seg_refs_and_prompt(k)
            seg_frames = None
            if frames is not None and ln > 0:
                # 参考窗口向前扩 pre 帧上下文（第 2 段起），再补齐到生成长度
                ext_start = max(0, off - pre)
                real = frames[ext_start:off + ln].contiguous()
                seg_frames = resize_frames(real, tw, th, method)
                model_frames = snap_up_frames(pre + ln)
                if int(seg_frames.shape[0]) < model_frames:
                    lack = model_frames - int(seg_frames.shape[0])
                    if time_slots and int(real.shape[0]) > 1:
                        # 时间段换人常出现 1 秒这种短段：补齐用循环接续源帧（画面继续动），
                        # 而不是冻结最后一帧——冻结帧会把动态往"定格"拉。
                        reps = (lack + int(real.shape[0]) - 1) // int(real.shape[0])
                        looped = real.repeat(reps, 1, 1, 1)[:lack].contiguous()
                        pad = resize_frames(looped, tw, th, method)
                    else:
                        pad = seg_frames[-1:].repeat(lack, 1, 1, 1)
                    seg_frames = torch.cat([seg_frames, pad], dim=0)
                # 模型输入预览：缩放+补齐后真正喂给 ReferenceToVideo 的画面
                model_view_tiles.append(("第 %d 段 · 源视频输入首帧 %dx%d" % (k + 1, tw, th), seg_frames[0]))
                model_view_tiles.append(("第 %d 段 · 源视频输入中帧" % (k + 1),
                                         seg_frames[min(int(model_frames // 2), int(seg_frames.shape[0]) - 1)]))
            else:
                model_frames = ln

            ref_videos = {}
            ref_video_audios = {}
            if seg_frames is not None:
                ref_videos["ref_video_1"] = seg_frames
                # ComfyUI 原生节点按序号配对：ref_video_1 的原声必须写成 ref_video_audio_1
                if seg_audio is not None and audio_mode == AUDIO_MODES[0] and audio_vae is not None:
                    ref_video_audios["ref_video_audio_1"] = seg_audio

            if not ref_images_k and not ref_videos:
                raise RuntimeError("没有任何参考素材：既没有参考视频也没有参考图。")

            if p["prompt_mode"] != PROMPT_MODES[1] and k > 0 and pre > 0 and seg_frames is not None:
                # 段间衔接指令：本段开头会被上一段尾帧的引导片段钉住（节点④注入）
                # 六段式下衔接句必须落在 detailed_description 段内，不能拼在整段尾部
                tail = ("This segment continues directly from the end of the previous segment: its first %d frames "
                        "are guide frames showing the approved environment, lighting, colour and character "
                        "positions already established there. Start exactly from these guide frames, continue the "
                        "action seamlessly, and keep the same environment, lighting, colour and character "
                        "positions for the whole segment." % pre)
                marker = "overall_soundscape:"
                if marker in seg_prompt:
                    seg_prompt = seg_prompt.replace(marker, tail + "\n" + marker, 1)
                else:
                    seg_prompt = seg_prompt + " " + tail

            out = MiniMaxH3ReferenceToVideo.execute(
                clip=clip,
                prompt=seg_prompt,
                width=width,
                height=height,
                length=model_frames,
                ref_image_size=p["ref_image_size"],
                vae=vae,
                audio_vae=audio_vae,
                ref_images=ref_images_k or None,
                ref_videos=ref_videos or None,
                ref_video_audios=ref_video_audios or None,
            )
            segments_data.append({
                "positive": out.result[0],
                "latent": out.result[1],
                "length": int(ln),
                "off": off,
                "prefix": int(pre),
                "model_frames": int(model_frames),
                "has_video": seg_frames is not None,
                "slot_cut": bool(time_slots),
                "slot_image": int(time_slots[k][2]) if time_slots else 0,
            })
            timer.step(1.0 + 1.0 * (k + 1) / n_seg, "参考编码 第 %d/%d 段完成" % (k + 1, n_seg))

        total_frames = sum(s["length"] for s in segments_data)
        audio_used = sum(1 for k, item in enumerate(seg_plan)
                         if (seg_audios[k] if k < len(seg_audios) else None) is not None)
        ref_video_count = 1 if (frames is not None and total_frames > 0) else 0

        guide_mode = p.get("guide_frame", GUIDES[0])
        guide_used = ""
        # 所有替换类模式下，引导帧钉的都是源视频原画面（原人物/原环境），
        # 与替换指令直接冲突：首帧钉死原画面、尾帧钉死原环境——一律自动跳过并提示。
        if guide_mode != GUIDES[0] and str(p.get("mode") or "") in (
                "换人+换场景", "只换人物(保留原场景)", "只换场景(保留原人物)"):
            print("[AICG3D-CSR] 已自动跳过「引导帧」（%s）：%s 模式下引导帧钉的是源视频原画面"
                  "（原人物/原环境），会把替换锁死——实测同种子复现。要锁定构图请用只重绘模式，"
                  "分段连续性由节点④的衔接机制负责。"
                  % (guide_mode, p.get("mode")))
            guide_mode = GUIDES[0]
        if guide_mode != GUIDES[0]:
            if n_seg > 1:
                print("[AICG3D-CSR] 分段替换模式下引导帧已自动跳过（引导帧钉的是原画面，会造成段间不连续）。")
            elif not segments_data[0]["has_video"]:
                raise RuntimeError("引导帧需要参考视频。")
            else:
                off, ln = int(seg_plan[0][0]), int(seg_plan[0][1])
                gimg = frames[off] if guide_mode == GUIDES[1] else frames[off + ln - 1]
                gimg = resize_frames(gimg.unsqueeze(0) if gimg.ndim == 3 else gimg, width, height, "lanczos")
                segments_data[0]["positive"] = MiniMaxH3AddGuide.execute(
                    segments_data[0]["positive"], segments_data[0]["latent"],
                    0 if guide_mode == GUIDES[1] else max(0, ln - 1),
                    vae=vae, audio_vae=audio_vae, image=gimg,
                ).result[0]
                guide_used = guide_mode
        timer.done("条件与音视频 latent 已生成（共 %d 段）" % n_seg)

        bundle = dict(bundle)
        bundle.update({
            "frames": frames,
            "segments_data": segments_data,
            "positive": segments_data[0]["positive"],
            "latent": segments_data[0]["latent"],
            "final_prompt": base_prompt,
            "prompt_style": prompt_style,
            "ref_counts": [len(ref_images), ref_video_count, audio_used],
            "guide_used": guide_used,
            "seg_count": n_seg,
            "keep_audio": audio_mode != AUDIO_MODES[2],
            "regen_audio": audio_mode == AUDIO_MODES[1],
            "steps": int(p["steps"]),
            "sampler_name": str(p["sampler_name"]),
            "scheduler": str(p["scheduler"]),
            "denoise": float(p["denoise"]),
            "seed": int(p["seed"]),
            "time_slots": list(time_slots),
        })

        print("[AICG3D-CSR] 参考：图片 %d 张 / 分段 %d 段 / 带原声段 %d ｜ 引导：%s" % (
            len(ref_images), n_seg, audio_used, guide_used or "无"))
        print("[AICG3D-CSR] 最终提示词：" + base_prompt)
        if bundle.get("notice"):
            print("[AICG3D-CSR] 提示：" + human_note([bundle["notice"]]))

        # ---- 底部预览：核对绑定关系（哪张图对应 <Picture i>）----
        preview = None
        try:
            tiles = []
            has_video = frames is not None and bool(segments_data) and segments_data[0]["has_video"]
            if has_video and int(frames.shape[0]) > 0:
                tiles.append(("参考视频 · 首帧", frames[seg_plan[0][0]]))
                if n_seg > 1:
                    tiles.append(("第 2 段起始（衔接处）", frames[seg_plan[1][0]]))
                tiles.append(("参考视频 · 尾帧", frames[seg_plan[-1][0] + seg_plan[-1][1] - 1]))
            for i, t in enumerate(char_images):
                tiles.append(("角色/物品 %d（=%s）" % (i + 1, _pic(i + 1)), t.reshape(t.shape[-3], t.shape[-2], 3)))
            base = len(char_images)
            for i, t in enumerate(scene_images):
                tiles.append(("场景 %d（=%s）" % (i + 1, _pic(base + i + 1)), t.reshape(t.shape[-3], t.shape[-2], 3)))
            for lbl, fr in model_view_tiles:
                tiles.append((lbl, fr))
            head = [
                "替换模式：%s ｜ %dx%d ｜ %d 帧 / %d 段 ｜ 步数 %d ｜ %s / %s ｜ 种子 %d" % (
                    p["mode"], width, height, total_frames, n_seg, bundle["steps"], bundle["sampler_name"],
                    bundle["scheduler"], bundle["seed"]),
                "参考图 %d 张 ｜ 带原声段 %d/%d ｜ 参考图尺寸：%s ｜ 引导帧：%s" % (
                    len(ref_images), audio_used, n_seg,
                    p["ref_image_size"], guide_used or "不用"),
            ]
            if time_slots:
                head.append("按时间段换人：%s（每段只注入它自己的人物图）" % " ｜ ".join(
                    "%.2f-%.2fs=图像%d" % (f0 / float(H3_FPS), f1 / float(H3_FPS), s)
                    for (f0, f1, s) in time_slots))
            note = ("上排=原始素材与 <Picture i> 的绑定关系；带「源视频输入」的格子是缩放补齐后模型真正看到的"
                    "源视频画面——这里显示原人物是正常的：替换发生在模型输出端（看节点④的成片），"
                    "节点③预览永远不显示替换结果。重点检查拉伸变形、黑边和补齐冻结帧。")
            preview = build_montage(tiles, cols=4, cell=208, header_lines=head, note=note)
        except Exception as exc:
            print("[AICG3D-CSR] 预览图生成失败（不影响生成）：%s" % exc)

        if preview is not None:
            return io.NodeOutput(bundle, ui=ui.PreviewImage(preview.unsqueeze(0), cls=cls))
        return io.NodeOutput(bundle)
