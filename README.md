<div align="center">

# 🏠 Assistant · 家庭助手

**本地优先的家庭 AI 助手 —— 把「看」「听」「说」「想」都装在自己的电脑上**

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey)](#-快速开始)

</div>

> ⚠️ **这是脱敏后的公开代码备份**：原工程里的本机路径、密钥、设备身份与运行数据，
> 在本仓库里都已替换为**占位符**或**已移除**。直接克隆下来不能原样运行，先按 [快速开始](#-快速开始)
> 和 [脱敏约定](#-脱敏约定) 改回你自己的路径与配置。

---

## ✨ 它能做什么

| 能力 | 一句话 |
|---|---|
| 🎙️ **语音识别（ASR）** | 流式 / 离线识别、声纹、情绪分析；麦克风或手机都能当输入 |
| 👁️ **视觉（CV）** | 人脸识别与活体检测、YOLO 检测 / 姿态 / 分割、表情情绪 |
| 💬 **对话（Controller）** | 上下文管理 + 本地大模型（llama.cpp）或外部 API；提示词外置、可热加载 |
| 🔊 **语音播报（TTS）** | MOSS / GPT-SoVITS / 外部 API / 实验引擎；音色由后端动态给出 |
| 🖥️ **网页控制面板** | 对话、状态、设置、扫码、提示屏、推流测试……都在一个页面里 |
| 📱 **手机接入（USB）** | 手机当电脑的麦克风 / 摄像头 / 扬声器（`/attach/*`） |
| 📡 **无线蜂群（HiveLink）** | 局域网节点发现、6 位码配对、mTLS 双向认证、跨设备能力 / 事件 / 媒体 |
| 📷 **扫码枪** | 手机或摄像头扫二维码 / 条形码，结果回到网页 |
| 🖼️ **手机提示屏** | 让手机全屏显示一条提示（1–200 字） |
| 🎥 **虚拟摄像头** | 把画面喂给 OBS / 会议软件（`virtualio/`） |
| 🧩 **插件** | AstrBot 桥插件、DeepSeek Harness（DSH）插件 |

---

## 🗺️ 架构一眼看懂

```text
 麦克风 / 摄像头 / 手机
        │
        ▼
 ┌──────────────┐        ┌──────────────┐
 │ ASR  :8201   │        │  CV  :8100   │   识别 / 视觉 / 情绪
 └──────┬───────┘        └──────┬───────┘
        └──────────┬────────────┘
                   ▼
          ┌─────────────────┐
          │ Controller :8095│ ◀──▶ 网页控制面板
          └───┬─────────┬───┘
              │         │
     LLM :8080 / 外部 API   TTS（MOSS · GPT-SoVITS · API · larynx）
              │
       记忆档案（人脸 / 声纹 / 对话）
```

---

## 📁 目录

| 路径 | 内容 |
|---|---|
| `start_all.py` / `stop_all.py` | 一键启动 / 停止所有服务 |
| `启动助手.bat` 等 `.bat` | Windows 双击启动脚本 |
| `Controller/` | 主控制器（对话链路、WebUI、SSE、状态） |
| `ASR/` | 语音识别（流式 / 离线 / 声纹 / 情绪） |
| `CV/` | 视觉（人脸识别、YOLO、活体、表情等） |
| `TTS/` | 语音播报（MOSS / GPT-SoVITS / 外部 API / 实验引擎） |
| `attach/` | 手机当麦克风 / 摄像头：USB 接入、无线蜂群接入、扫码枪 |
| `hive/` | 蜂群节点协议（HiveLink）：发现、配对、mTLS、媒体与提示屏 |
| `phone/` | 手机网关（事件接收 / 面板 / 白名单） |
| `launcher/` | 启动器网页面板与配置读写 |
| `virtualio/` | OBS 虚拟摄像头桥 |
| `bridge/` | AstrBot 桥插件（旧版） |
| `dsh-plugin-assistant/` | DeepSeek Harness 插件（把助手能力做成工具） |
| `config/` | 配置（示例值，路径 / 密钥已脱敏为占位符） |
| `docs/` | 设计文档、使用说明、开发日志 |
| `LICENSE` | 本项目 MIT 许可 |
| `THIRD_PARTY_NOTICES.md` | 用到的第三方项目及其许可 |

---

## 🚀 快速开始

> 本仓库已脱敏 —— 先按下面的约定把占位符换成你本机的路径、填好自己的密钥，再运行。

1. **环境**：Windows 10/11 · Python 3.10（各模块依赖见 `ASR/ASRrequirements.txt`、`CV/CVrequirements.txt`）
2. **配置**：把 `config/launcher.json`、`config/model_registry.json`、`config/tts_voices.json` 里的占位符改成你的真实路径；在 `config/launcher.json` 填 `llm.api_key`（或保持本地 llama.cpp 后端）
3. **模型**：自行准备并放到对应位置（**本仓库不含模型权重**）
4. **启动**：双击 `启动助手.bat`（或 `python start_all.py`）→ 打开 `http://127.0.0.1:8095/`
5. **停止**：`停止助手.bat` / `python stop_all.py`

---

## 🔒 脱敏约定（占位符含义）

| 占位符 | 原意 |
|---|---|
| `<ASSISTANT_ROOT>` / `<WORK_ROOT>` / `<SNN_ENV>` / `<ENV_AI>` | 项目根目录 / 工作区根 / 两套 Python 虚拟环境 |
| `<USERPROFILE>` / `<LLAMACPP>` / `<ASPRJ>` | 用户目录 / 大模型目录 / 另一个工程目录 |
| `<PYTHON_EXE>` / `<SYSTEM_PYTHON>` / `<ADB>` / `<ADB_DIR>` | 各类可执行文件路径 |
| `<PHONE_SERIAL>` / `<PHONE_MODEL>` / `<PHONE_BRAND>` / `<TABLET_MODEL>` / `<PHONE_IP>` / `<PC_IP>` / `<LAN_IP>` / `<HOTSPOT>` | 设备序列号、型号、品牌、局域网地址、热点名 |
| `<PC_NODE_ID>` / `<PHONE_NODE_ID>` / `<OTHER_NODE_ID>` / `<NODE_FP>` | 蜂群节点 ID 与证书指纹 |
| `<GPU>` | 显卡型号 |
| `<ADMIN>` / `<DISCORD_ID>` | 管理员名与账号 ID |

- `config/launcher.json` 的 `api_key`、`config/phone.json` 的配对码已置空；`config/bridge.json` 的 token 为空；`config/phone.json` 的 `host` 为 `<LAN_IP>`。
- 本仓库**不包含**运行数据（数据库、录音录像、人脸与声纹库、日志、缓存）与模型权重。

---

## 📄 许可与致谢

本项目自身代码按 **MIT License** 发布（见 [`LICENSE`](LICENSE)）。

用到的第三方开源项目各按自己的许可，详见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)，摘要如下：

| 项目 | 用途 | 许可 |
|---|---|---|
| [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | 语音识别 / 声纹 / 情绪 | Apache-2.0 |
| [deepinsight/insightface](https://github.com/deepinsight/insightface) | 人脸识别（预训练权重**仅限非商业研究**） | 代码 MIT |
| [Ultralytics YOLO](https://github.com/ultralytics/ultralytics) | 目标检测 / 姿态 | **AGPL-3.0** |
| [ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp) | 本地大模型推理 | MIT |
| [RVC-Boss/GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS) | 语音合成 | MIT |
| [OpenMOSS/MOSS-TTS](https://github.com/OpenMOSS/MOSS-TTS) | 语音合成 | Apache-2.0 |
| [cosanlab/py-feat](https://github.com/cosanlab/py-feat) | 表情情绪分析 | MIT（部分模型/数据另有条款） |
| [AstrBot](https://github.com/AstrBotDevs/AstrBot) | 外部聊天网关（未包含其代码） | AGPL-3.0 |
| [astrbot_plugin_dsh](https://github.com/CCYellowStar2/astrbot_plugin_dsh) / [dsh-astrbot-ingress](https://github.com/CCYellowStar2/dsh-astrbot-ingress) | AstrBot ↔ DSH 桥（配套使用，未包含其代码） | MIT · © CCYellowStar2 |

**特别感谢** [CCYellowStar2](https://github.com/CCYellowStar2/astrbot_plugin_dsh) 开发的 `astrbot_plugin_dsh` 与 `dsh-astrbot-ingress` —— 让手机聊天直接指挥电脑上的 DSH 干活，做得非常完整；也感谢 sherpa-onnx、InsightFace、llama.cpp、GPT-SoVITS、MOSS-TTS、py-feat 等所有开源项目的作者与贡献者。

> ⚠️ 再分发时请自行核对上面这些第三方许可（尤其 **AGPL-3.0** 与 InsightFace 权重条款）。
