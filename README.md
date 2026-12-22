# Assistant · 家庭助手（脱敏公开备份）

本地运行的「家庭助手」工程：语音识别 / 视觉 / 大模型对话 / 语音播报 / 网页控制面板 / 手机接入（USB·无线蜂群）/ 扫码枪 / 手机提示屏 / DSH 桥插件等。默认离线可跑，也可切外部大模型 API。

> **这是脱敏后的代码备份**：原工程里的机器相关路径、密钥、设备身份与运行数据，在本仓库中都已替换成占位符或移除。直接用本仓库跑之前，需要按下面的说明改回你自己的路径与配置。

## 目录

| 路径 | 内容 |
|---|---|
| `start_all.py` / `stop_all.py` | 一键启动 / 停止所有服务 |
| `启动助手.bat` 等 `.bat` | Windows 双击启动脚本 |
| `Controller/` | 主控制器（对话链路、WebUI、SSE、状态） |
| `ASR/` | 语音识别（流式识别 / 离线识别 / 声纹 / 情绪） |
| `CV/` | 视觉（人脸识别、YOLO、活体、表情等） |
| `TTS/` | 语音播报（MOSS / GPT-SoVITS / 外部 API / 实验引擎） |
| `attach/` | 手机当麦克风/摄像头：USB 接入、无线蜂群接入、扫码枪 |
| `hive/` | 蜂群节点协议（HiveLink）实现：发现、配对、mTLS、媒体与提示屏 |
| `phone/` | 手机网关（事件接收 / 面板 / 白名单） |
| `launcher/` | 启动器网页面板与配置读写 |
| `virtualio/` | OBS 虚拟摄像头桥 |
| `bridge/` | AstrBot 桥插件（旧版） |
| `dsh-plugin-assistant/` | DeepSeek Harness 插件（把助手能力做成工具） |
| `config/` | 配置（示例值，路径/密钥已脱敏为占位符） |
| `docs/` | 设计文档、使用说明、开发日志 |

## 运行前提

- Windows 10/11，Python 3.10（原工程用虚拟环境），ffmpeg（部分功能）
- 依赖见 `ASR/ASRrequirements.txt`、`CV/CVrequirements.txt`（其它目录按需安装）
- 模型文件（语音识别 / 人脸 / 大模型 / 语音合成）**不在本仓库内**，需自行准备；把 `config/model_registry.json`、`config/tts_voices.json`、`config/launcher.json` 里的占位符改成你本机的真实路径。
- 本仓库不包含任何运行数据（数据库、录音录像、人脸与声纹库、日志、缓存）。

## 脱敏约定（本仓库内占位符含义）

| 占位符 | 原意 |
|---|---|
| `<ASSISTANT_ROOT>` / `<WORK_ROOT>` / `<SNN_ENV>` / `<ENV_AI>` | 项目根目录 / 工作区根 / 两套 Python 虚拟环境 |
| `<USERPROFILE>` / `<LLAMACPP>` / `<ASPRJ>` | 用户目录 / 大模型目录 / 另一个工程目录 |
| `<PYTHON_EXE>` / `<SYSTEM_PYTHON>` / `<ADB>` / `<ADB_DIR>` | 各类可执行文件路径 |
| `<PHONE_SERIAL>` / `<PHONE_MODEL>` / `<PHONE_BRAND>` / `<TABLET_MODEL>` / `<PHONE_IP>` / `<PC_IP>` / `<LAN_IP>` / `<HOTSPOT>` | 设备序列号、型号、品牌、局域网地址、热点名 |
| `<PC_NODE_ID>` / `<PHONE_NODE_ID>` / `<OTHER_NODE_ID>` / `<NODE_FP>` | 蜂群节点 ID 与证书指纹 |
| `<GPU>` | 显卡型号 |
| `<ADMIN>` / `<DISCORD_ID>` | 管理员名与账号 ID |

`config/launcher.json` 的 `api_key`、`config/phone.json` 的配对码已置空；`config/bridge.json` 的 token 为空；`config/phone.json` 的 `host` 为 `<LAN_IP>`。

## 致谢

工程中用到了不少优秀的开源项目（如 insightface、sherpa-onnx、llama.cpp、GPT-SoVITS、MOSS-TTS 等），以及 AstrBot 桥接插件 **`astrbot_plugin_dsh`**（作者 [CCYellowStar2](https://github.com/CCYellowStar2/astrbot_plugin_dsh)，MIT 许可）与 DSH 侧 **`dsh-astrbot-ingress`**。感谢原作者和贡献者们的出色工作；本仓库只是在自己使用与二次整合中做了适配。
