# 第三方开源组件与许可（THIRD PARTY NOTICES）

本项目**自身代码**按 MIT 许可发布，见根目录 [`LICENSE`](LICENSE)。

开发与使用中用到的开源项目、模型或数据，版权归各自作者所有，适用各自的许可。下表是主要的几项（以各项目仓库的 LICENSE 原文为准）：

## 主要用到的开源项目

| 项目 | 用途 | 许可 |
|---|---|---|
| [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | 流式 / 离线语音识别、声纹、情绪 | Apache-2.0 |
| [deepinsight/insightface](https://github.com/deepinsight/insightface) | 人脸检测与特征提取 | 代码 MIT；官方预训练模型（buffalo_l / antelopev2）**仅限非商业研究用途** |
| [Ultralytics YOLO](https://github.com/ultralytics/ultralytics) | 目标检测 / 姿态 / 分割 | **AGPL-3.0**（分发时需遵守 AGPL 条款） |
| [ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp) | 本地大模型推理 | MIT |
| [RVC-Boss/GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS) | 语音合成引擎 | MIT |
| [OpenMOSS/MOSS-TTS](https://github.com/OpenMOSS/MOSS-TTS) | 语音合成引擎 | Apache-2.0 |
| [cosanlab/py-feat](https://github.com/cosanlab/py-feat) | 面部表情 / 情绪分析 | 代码 MIT；其引用的部分模型权重与数据有各自的（部分为非商业）条款，见该仓库 LICENSE |
| [AstrBot](https://github.com/AstrBotDevs/AstrBot) | 外部聊天网关（本仓库不含其代码） | AGPL-3.0 |
| [CCYellowStar2/astrbot_plugin_dsh](https://github.com/CCYellowStar2/astrbot_plugin_dsh) | AstrBot 的 DSH 桥接插件（文档中提及 / 配套使用，本仓库不含其代码） | MIT，© CCYellowStar2 |
| [CCYellowStar2/dsh-astrbot-ingress](https://github.com/CCYellowStar2/dsh-astrbot-ingress) | DSH 侧入站桥（文档中提及 / 配套使用，本仓库不含其代码） | MIT，© CCYellowStar2 |
| [DeepSeek Harness（DSH）](https://github.com/deepseek-ai/deepseek-harness) | 本仓库含配套的 `dsh-plugin-assistant` 插件 | 以 DSH 项目许可为准 |

## 其它常用依赖（按原始包使用，许可归各自作者）

OpenCV（Apache-2.0）、ONNX Runtime（MIT）、PyTorch（BSD-3-Clause）、NumPy（BSD-3-Clause）、FastAPI（MIT）、Uvicorn（BSD-3-Clause）、PyYAML（MIT）、Pillow（MIT-CMU）、sounddevice（MIT）、soundcard（BSD-3-Clause）、cryptography（Apache-2.0 OR BSD-3-Clause）、cffi（MIT）、pycparser（BSD-3-Clause）等。

完整依赖清单以 `ASR/ASRrequirements.txt`、`CV/CVrequirements.txt` 以及各处 import 为准。

## 声明

- 本仓库**不包含**任何模型权重、数据集或第三方二进制。
- 若你要再分发本项目或其修改版，请自行核对上述第三方许可（尤其 **AGPL-3.0** 与 InsightFace 权重条款）是否满足你的使用场景。
- 感谢所有开源作者与贡献者。特别感谢 **CCYellowStar2** 的 `astrbot_plugin_dsh` 与 `dsh-astrbot-ingress`，以及 AstrBot 社区。
