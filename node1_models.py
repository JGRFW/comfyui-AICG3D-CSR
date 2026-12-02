"""节点①：底模 + 文本编码器 + VAE + LoRA 组合。

H3 没有 negative / cfg（用 BasicGuider），所以这一层真正决定风格与替换能力的
就是「底模 + LoRA 组合」。默认组合针对 16GB 显存（int8 / awq 量化）。
"""

from comfy_api.latest import io
from nodes import UNETLoader, CLIPLoader, VAELoader, LoraLoaderModelOnly
from comfy_extras.nodes_minimax_h3 import MiniMaxH3SigmaShift

from .common import (
    H3_ONEWIRE,
    combo_options,
    pick,
    report_progress,
    resolve_h3_text_encoder,
    StageTimer,
)

# 每个 LoRA 槽位复用同一个 loader 实例，可以让权重在多次运行之间留在缓存里
_LORA_LOADERS = {}


def _lora_loader(slot):
    inst = _LORA_LOADERS.get(slot)
    if inst is None:
        inst = LoraLoaderModelOnly()
        _LORA_LOADERS[slot] = inst
    return inst


LORA_SLOTS = ("lora_1", "lora_2", "lora_3", "lora_4")

LORA_DEFAULT_STRENGTH = {"lora_1": 1.0, "lora_2": 1.0, "lora_3": 0.6, "lora_4": 1.0}

WEIGHT_DTYPES = ["default", "fp8_e4m3fn", "fp8_e4m3fn_scaled", "fp8_e5m2", "fp16_fast", "bf16", "fp32", "fp16"]


class AICG3DModelStage(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        loras = combo_options("loras", allow_none=True)
        return io.Schema(
            node_id="AICG3DModelStage",
            display_name="① 模型与 LoRA（单链）",
            category="AICG3D-CSR/人物场景替换",
            description=(
                "加载 MiniMax H3 底模、Qwen3-VL 文本编码器、视频/音频 VAE，"
                "并按顺序挂载最多 4 个 LoRA，最后套用 Sigma Shift。输出一个任务数据包。"
            ),
            inputs=[
                io.Combo.Input(
                    "base_model",
                    options=combo_options("diffusion_models"),
                    default=pick("base_model"),
                    display_name="H3 底模",
                    tooltip=(
                        "diffusion_models 中的 H3 底模都可自由选择，插件不做文件名白名单。"
                        "替换类任务建议优先 ref2va / Ref2VA-Hybrid 血统："
                        "Dasiwa V4 int8（文戏/对话/情绪）20.9GB 最稳；高动态动作可选 "
                        "Minimax-h3_Singularity_ref2va_v2_int8（34GB，需要更多显存/内存）。"
                    ),
                ),
                io.Combo.Input(
                    "weight_dtype",
                    options=WEIGHT_DTYPES,
                    default="default",
                    display_name="权重精度",
                    advanced=True,
                    tooltip="int8/fp8 量化的 checkpoint 请保持 default（默认），强行改精度会破坏量化权重。",
                ),
                io.Combo.Input(
                    "text_encoder",
                    options=combo_options("text_encoders"),
                    default=pick("text_encoder"),
                    display_name="文本编码器",
                    tooltip=(
                        "必须是带 50 层语言模型和 DeepStack 视觉结构的 H3 Qwen3-VL-32B 条件编码器，"
                        "推荐 qwen3vl_32b_minimax_h3_nvfp4_awq。普通 Qwen3-VL 8B 和 H3 视频 VAE "
                        "都不能用于这个输入；选错时节点会按模型结构自动回退。"
                    ),
                ),
                io.Combo.Input("clip_type", options=["minimax"], default="minimax",
                               display_name="编码器类型", advanced=True),
                io.Combo.Input(
                    "video_vae",
                    options=combo_options("vae"),
                    default=pick("video_vae"),
                    display_name="视频 VAE",
                    tooltip="H3 视频 VAE。这台机器上唯一完整可用的是 lynnreal light int8 convrot。",
                ),
                io.Combo.Input(
                    "audio_vae",
                    options=combo_options("vae"),
                    default=pick("audio_vae"),
                    display_name="音频 VAE",
                    tooltip="H3 音频 VAE（决定成片有没有声音、能不能沿用原片台词）。",
                ),
                io.Combo.Input("lora_1", options=loras, default=pick("lora_1"),
                               display_name="LoRA 1",
                               tooltip="步数蒸馏 LoRA（turbo_v4_step600）。和 Dasiwa REF2VA Hybrid 底模同族，可把步数压到 6~12。"),
                io.Float.Input("lora_1_strength", default=LORA_DEFAULT_STRENGTH["lora_1"], min=-10.0, max=10.0, step=0.05,
                               display_name="LoRA 1 强度"),
                io.Boolean.Input("lora_1_enabled", default=True, display_name="LoRA 1 启用",
                                 tooltip="临时停用这个 LoRA（配置保留，随时可再打开）。前端面板里用圆形开关控制。"),
                io.Combo.Input("lora_2", options=loras, default=pick("lora_2"),
                               display_name="LoRA 2（替换主 LoRA）",
                               tooltip="角色替换 LoRA（h3_character_swap v1.5，ref2va 血统训练）。换人/换头的主 LoRA。"),
                io.Float.Input("lora_2_strength", default=LORA_DEFAULT_STRENGTH["lora_2"], min=-10.0, max=10.0, step=0.05,
                               display_name="LoRA 2 强度"),
                io.Boolean.Input("lora_2_enabled", default=True, display_name="LoRA 2 启用",
                                 tooltip="临时停用这个 LoRA（配置保留，随时可再打开）。前端面板里用圆形开关控制。"),
                io.Combo.Input("lora_3", options=loras, default=pick("lora_3"),
                               display_name="LoRA 3（运动修复）",
                               tooltip="运动修复 LoRA（Motion_Repair）。强度别太高，0.4~0.7 之间，用来压制闪烁与肢体崩坏。"),
                io.Float.Input("lora_3_strength", default=LORA_DEFAULT_STRENGTH["lora_3"], min=-10.0, max=10.0, step=0.05,
                               display_name="LoRA 3 强度"),
                io.Boolean.Input("lora_3_enabled", default=True, display_name="LoRA 3 启用",
                                 tooltip="临时停用这个 LoRA（配置保留，随时可再打开）。前端面板里用圆形开关控制。"),
                io.Combo.Input("lora_4", options=loras, default="none",
                               display_name="LoRA 4（可选）",
                               tooltip="第四个槽位留给风格/场景类 LoRA（如 style_transfer_v1.0 全局风格迁移、场景美学、Alissonerdx v1.1）。"),
                io.Float.Input("lora_4_strength", default=LORA_DEFAULT_STRENGTH["lora_4"], min=-10.0, max=10.0, step=0.05,
                               display_name="LoRA 4 强度"),
                io.Boolean.Input("lora_4_enabled", default=True, display_name="LoRA 4 启用",
                                 tooltip="临时停用这个 LoRA（配置保留，随时可再打开）。前端面板里用圆形开关控制。"),
                io.Float.Input("sigma_shift_video", default=12.0, min=0.0, max=50.0, step=0.5,
                               display_name="视频 sigma 偏移",
                               tooltip="H3 官方示例常用 12.0。调低更“听话”但细节少，调高更细致但容易糊。"),
                io.Float.Input("sigma_shift_audio", default=3.0, min=0.0, max=50.0, step=0.5,
                               display_name="音频 sigma 偏移",
                               tooltip="H3 官方示例常用 3.0。"),
            ],
            outputs=[
                H3_ONEWIRE.Output(display_name="任务数据包"),
                io.Model.Output(display_name="加速模型接口"),
            ],
        )

    @classmethod
    def execute(cls, **kwargs) -> io.NodeOutput:
        p = kwargs
        timer = StageTimer(total=4.0, label="① 载入模型")
        report_progress(0, 4)

        model = UNETLoader().load_unet(p["base_model"], p["weight_dtype"])[0]
        timer.step(1, "底模已载入")
        text_encoder = resolve_h3_text_encoder(p["text_encoder"])
        clip = CLIPLoader().load_clip(text_encoder, p["clip_type"], "default")[0]
        timer.step(2, "文本编码器已载入")
        vae = VAELoader().load_vae(p["video_vae"])[0]
        audio_vae = None
        try:
            audio_vae = VAELoader().load_vae(p["audio_vae"])[0]
        except Exception as exc:  # 音频 VAE 缺失时仍可出画面（无声）
            print("[AICG3D-CSR] 音频 VAE 加载失败，将输出无声视频：%s" % exc)
        timer.step(3, "VAE 已载入")

        applied = []
        skipped = []
        for slot in LORA_SLOTS:
            name = p.get(slot, "none")
            strength = float(p.get("%s_strength" % slot, 0.0))
            enabled = p.get("%s_enabled" % slot, True)
            enabled = bool(enabled) if isinstance(enabled, bool) else str(enabled).lower() not in ("false", "0", "none")
            if not name or name == "none":
                continue
            if not enabled:
                skipped.append("%s（已停用）" % name)
                continue
            if strength == 0.0:
                skipped.append("%s（强度为 0）" % name)
                continue
            model = _lora_loader(slot).load_lora_model_only(model, name, strength)[0]
            applied.append("%s @%g" % (name, strength))

        model = MiniMaxH3SigmaShift.execute(model, float(p["sigma_shift_video"]), float(p["sigma_shift_audio"])).result[0]

        timer.done("LoRA 与 Sigma Shift 完成")
        msg = "[AICG3D-CSR] 底模 = %s ｜ LoRA = %s" % (p["base_model"], " + ".join(applied) if applied else "无")
        if skipped:
            msg += " ｜ 未挂载：%s" % "、".join(skipped)
        print(msg)

        bundle = {
            "model": model,
            "clip": clip,
            "vae": vae,
            "audio_vae": audio_vae,
            "text_encoder": text_encoder,
            "log_model": [p["base_model"], applied, [p["sigma_shift_video"], p["sigma_shift_audio"]]],
        }
        # 第二个输出：把打好 LoRA / SigmaShift 的模型单独暴露出去，
        # 方便在 ①→② 之间自由插拔「模型进→模型出」的第三方加速节点
        return io.NodeOutput(bundle, model)
