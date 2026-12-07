# 第三方组件说明（THIRD PARTY NOTICES）

本仓库的 Python 与 JavaScript 代码、提示词模板、README 文案均为本项目自行编写，
**不包含从其他 ComfyUI 插件复制的源代码**，也不附带任何模型权重、字体或素材文件。

运行时通过正常依赖关系调用、但不随本仓库分发的组件如下：

| 组件 | 用途 | 许可 | 是否随包分发 |
|---|---|---|---|
| ComfyUI | 宿主程序，提供节点框架与模型路径 | GPL-3.0 | 否（仅 import，不打包其代码） |
| PyTorch | 张量运算 | BSD-3-Clause | 否 |
| NumPy | 数值运算 | BSD-3-Clause | 否 |
| OpenCV (opencv-python) | 图像处理、GrabCut 精修 | Apache-2.0 | 否 |
| Pillow | 图片读写与预览拼图 | HPND | 否 |
| PyAV (av) | 读取参考视频元数据 | BSD-3-Clause | 否 |
| safetensors | 只读模型 header 检查 | Apache-2.0 | 否 |
| rembg / onnxruntime | 可选的第三方分割模型推理（默认关闭） | MIT / MIT | 否 |

## 关于可选分割模型

节点⑤ 的可选抠像项 `u2net_human_seg` / `isnet-anime` / `isnet-general-use` / `u2net`
由 `rembg` 在**首次使用时自行下载**，本仓库不缓存、不再分发这些权重。
这些权重的许可条款各自独立，商用前请自行核对上游项目页面。
节点⑤ 的默认项「背景减除」是本项目自行实现的离线算法，不下载任何权重。

## 关于用户自备的模型与 LoRA

插件只读取 `models/` 下的文件名，不打包、不改写、不再分发任何权重。
底模、文本编码器、VAE、LoRA 的授权状态由使用者自行确认，本项目不对其授权作任何声明。

## 商标

MiniMax、H3、Qwen、RelayVSR、u2net、IS-Net、ComfyUI 等名称仅用于说明兼容性，
其权利归各自所有者。本项目与上述任何公司或项目**没有隶属、合作或背书关系**。
