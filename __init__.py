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


# ---------------------------------------------------------------------------
# 参考视频的逐帧信息（帧率 / 总帧数 / 时长），供节点②的逐帧拖动预览使用。
# 前端只靠 <video> 拿不到真实帧率，所以这里直接用 PyAV 读一次元数据。
# ---------------------------------------------------------------------------
try:
    import os

    from aiohttp import web
    from server import PromptServer
    import folder_paths

    _VIDEO_SUFFIX = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".mpg", ".mpeg"}

    def _input_video_path(name):
        """把请求里的文件名解析成 input 目录下的真实视频路径。

        只接受 input 目录内的相对路径：拒绝 `[output]` 这类目录注解、拒绝
        `..` 与绝对路径、拒绝非视频后缀，最后再用 realpath 确认仍在 input
        目录内。这样这个只读接口不会变成任意目录的探测口。
        """
        raw = str(name or "").strip().replace("\\", "/")
        if not raw or raw == "none":
            return None, "没有参考视频"
        if "[" in raw or "]" in raw or ":" in raw or raw.startswith("/"):
            return None, "文件名不合法"
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            return None, "文件名不合法"
        if os.path.splitext(parts[-1])[1].lower() not in _VIDEO_SUFFIX:
            return None, "只支持视频文件"
        root = os.path.realpath(folder_paths.get_input_directory())
        path = os.path.realpath(os.path.join(root, *parts))
        if os.path.commonpath([root, path]) != root:
            return None, "文件名不合法"
        if not os.path.isfile(path):
            return None, "文件不存在"
        return path, ""

    @PromptServer.instance.routes.get("/aicg3d_csr/video_meta")
    async def _csr_video_meta(request):
        name = str(request.query.get("name", "") or "")
        path, reason = _input_video_path(name)
        if path is None:
            code = 404 if reason == "文件不存在" else 400
            return web.json_response({"ok": False, "error": reason}, status=code)
        try:
            import av

            with av.open(path) as container:
                stream = container.streams.video[0]
                fps = float(stream.average_rate or stream.guessed_rate or 24)
                duration = float(stream.duration * stream.time_base) if stream.duration else 0.0
                frames = int(stream.frames) if stream.frames else int(round(duration * fps))
                return web.json_response({
                    "ok": True,
                    "fps": fps,
                    "duration": duration,
                    "frames": max(1, frames),
                    "width": int(stream.codec_context.width),
                    "height": int(stream.codec_context.height),
                })
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)
except Exception as exc:  # pragma: no cover
    print("[comfyui-AICG3D-CSR] 视频信息接口注册失败（逐帧预览会退化为按时长估算）：", exc)

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
