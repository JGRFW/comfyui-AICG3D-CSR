"""comfyui-AICG3D-CSR
MiniMax H3 人物 / 场景替换：严格 4 节点、一条线串起来的单链工作流。

    ① 模型与 LoRA  ->  ② 素材载入  ->  ③ 提示词·参考绑定·生成设置  ->  ④ 采样合成输出

中间用自定义类型 H3_ONEWIRE 传递数据包，所以画布上只有 4 个节点、3 条连线。
web/ 里的前端扩展负责：参考图缩略图预览、参考图槽位增删、节点上的进度条与剩余时间。
"""

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "./web"

_LOAD_ERRORS = []


def _register():
    from .node1_models import AICG3DModelStage
    from .node2_media import AICG3DMediaStage
    from .node3_prompt import AICG3DPromptStage
    from .node4_synth import AICG3DSynthStage
    from .node5_composite import AICG3DCompositeStage

    pairs = [
        ("AICG3DModelStage", AICG3DModelStage, "① 模型与 LoRA（单链）"),
        ("AICG3DMediaStage", AICG3DMediaStage, "② 素材载入（参考视频 + 参考图）"),
        ("AICG3DPromptStage", AICG3DPromptStage, "③ 提示词·参考绑定·生成设置"),
        ("AICG3DSynthStage", AICG3DSynthStage, "④ 采样合成与输出"),
        ("AICG3DCompositeStage", AICG3DCompositeStage, "⑤ 场景合成器（抠像换景·可选）"),
    ]
    for key, cls, disp in pairs:
        NODE_CLASS_MAPPINGS[key] = cls
        NODE_DISPLAY_NAME_MAPPINGS[key] = disp


try:
    _register()
except Exception as exc:  # pragma: no cover
    import traceback

    _LOAD_ERRORS.append(exc)
    print("[comfyui-AICG3D-CSR] 节点加载失败：", exc)
    print(traceback.format_exc())

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
