# `Assistant/TTS/DSH_TTS_GUIDE.md`

这份文件放在 `<ASSISTANT_ROOT>\TTS\DSH_TTS_GUIDE.md`，面向 DSH（LLM 助手），说明如何在 `snn_env` 环境里**安全地查看和调用** `env-ai` 环境中的 TTS 项目。

```markdown
# DSH → TTS 调用指南

> 面向：**DSH（LLM 助手）**
> 场景：你在 `snn_env` 环境工作，需要调用 `env-ai` 环境里的 TTS 项目。
> 本文档是**操作手册**，不是项目介绍。项目介绍看同目录的 `README.md`。

---

## 0. 一句话定位

| 项 | 位置 |
|---|---|
| **你的工作环境** | `snn_env`（`<SNN_ENV>\`） |
| **你的工作目录** | `...\snn_env\project\Assistant\` |
| **TTS 项目根** | `...\env-ai\project\TTS\` |
| **TTS 的 Python** | `...\env-ai\Scripts\python.exe` |

**你在 snn_env，TTS 在 env-ai，两个环境互不兼容。**

---

## 1. 硬约束（先读这一节，违反了会炸）

### ⚠️ 绝对不能做的事

| ❌ 禁止 | 原因 |
|---|---|
| `sys.path.insert(0, "...env-ai...")` 后 `import moss_tts_nano` | snn_env 的 `numpy 1.23.5` 会和 env-ai 的 `torch 2.8.0` 冲突，直接崩 |
| 在 snn_env 里 `pip install` 任何 TTS 依赖 | 会连锁破坏 CV / ASR / Controller 的版本约束 |
| 试图从 snn_env 的 Python 进程加载 env-ai 的 `.pth` / `.bin` 模型 | 同样的依赖冲突 |
| 用 snn_env 的 Python 跑 env-ai 的脚本 | 脚本里 `import torch` 会拿到 snn_env 的 torch 2.6，和 2.8 编译的权重不兼容 |

### ✅ 安全的事

| ✅ 允许 | 原因 |
|---|---|
| **读** env-ai 目录里的文件（`Path.read_text()` / `os.listdir`） | 纯 IO，不涉及 import |
| **通过 subprocess** 调用 env-ai 的 Python 跑脚本 | 进程隔离，依赖不会串 |
| **通过 HTTP** 调 TTS 服务（未来） | 网络边界，环境完全隔离 |
| 复制 env-ai 生成的 wav 文件到 snn_env 用 | 二进制文件本身与环境无关 |

---

## 2. 查看 TTS 项目文件

### 目录清单（直接读即可）

```
<ENV_AI>\project\TTS\
├── README.md                          ← TTS 项目的 README
├── DSH_TTS_GUIDE.md                   ← 本文件（你正在看）
│
├── moss_nano_100m\                    ← 主模型（235 MB）
│   ├── config.json
│   ├── modeling_moss_tts_nano.py
│   ├── pytorch_model.bin
│   └── ...
├── moss_audio_tok_nano\               ← Audio tokenizer（88 MB）
│
├── MOSS-TTS-Nano\                     ← 官方源码
│   ├── moss_tts_nano_runtime.py       ← 核心 API（NanoTTSService）
│   ├── assets\audio\                  ← 内置参考音频
│   │   ├── zh_1.wav                   ← 中文男声（默认）
│   │   ├── zh_3.wav / zh_4.wav / zh_6.wav
│   │   ├── en_2.wav / en_3.wav / en_4.wav
│   │   └── jp_2.wav
│   └── ...
│
├── test_moss_tts.py                   ← 测试脚本（含 --check / --language / --all-langs）
├── test_kokoro.py                     ← Kokoro 测试（未测通）
├── test_qwen_tts.py                   ← Qwen3-TTS 测试（未测通）
│
├── segment_text.py                    ← 混合语言分段器（snn_env 可读，纯函数）
└── test_outputs\moss_tts\             ← 已生成的测试音频（wav）
```

### 查看示例（在 snn_env 里安全执行）

```python
from pathlib import Path

TTS_ROOT = Path(r"<ENV_AI>\project\TTS")

# 列目录
for p in TTS_ROOT.iterdir():
    print(p.name, "DIR" if p.is_dir() else f"{p.stat().st_size} B")

# 读源码（如果想知道 API 长啥样）
runtime_code = (TTS_ROOT / "MOSS-TTS-Nano" / "moss_tts_nano_runtime.py").read_text(encoding="utf-8")
print(runtime_code[:2000])

# 读模型 config
config = (TTS_ROOT / "moss_nano_100m" / "config.json").read_text(encoding="utf-8")
print(config)
```

---

## 3. 调用 TTS（三种方式，按推荐排序）

### 方式 A：HTTP 服务（**推荐**，待实现）

TTS 会起一个 FastAPI 服务（端口 `8301`），Controller 用 `requests` 调。

```python
import requests

r = requests.post(
    "http://127.0.0.1:8301/synthesize",
    json={
        "text": "你好，欢迎使用家庭助手。",
        "language": "zh",
        "ref_audio": r"E:\...\env-ai\project\TTS\MOSS-TTS-Nano\assets\audio\zh_1.wav",
        "max_new_frames": 375,
    },
    timeout=120,
)
data = r.json()
wav_path = data["audio_path"]     # env-ai 目录下的 wav 绝对路径
sample_rate = data["sample_rate"] # 48000
```

**优点**：进程隔离、启动一次长期服务、响应快
**状态**：⚠️ **未实现**，需要先写 `run_tts_service.py`

---

### 方式 B：subprocess 命令行（**现在就能用**）

直接调 env-ai 的 Python 跑脚本，无需额外基础设施。

```python
import subprocess
from pathlib import Path

ENV_AI_PY = r"<ENV_AI>\Scripts\python.exe"
TTS_ROOT = r"<ENV_AI>\project\TTS"

result = subprocess.run(
    [
        ENV_AI_PY,
        "test_moss_tts.py",
        "--language", "zh",
        "--text", "你好，欢迎使用家庭助手。",
    ],
    cwd=TTS_ROOT,
    capture_output=True,
    text=True,
    encoding="utf-8",
    timeout=120,
)

if result.returncode != 0:
    print("STDOUT:", result.stdout)
    print("STDERR:", result.stderr)
    raise RuntimeError("TTS 合成失败")

# 从 stdout 里找 "已保存: xxx.wav" 那一行
for line in result.stdout.splitlines():
    if "已保存:" in line:
        wav_path = line.split("已保存:")[1].strip()
        print("生成:", wav_path)
        break
```

**优点**：零基础设施、立即可用
**缺点**：**每次合成要等 ~15s 模型加载**（MOSS 每次都要重新从磁盘加载模型）

**改进方案**：写一个 `tts_cli.py`（见下方方式 C）

---

### 方式 C：专用 CLI 脚本（**建议实现**）

在 `env-ai\project\TTS\` 里新增 `tts_cli.py`，接受 stdin/文件输入，输出 wav 路径。**常驻进程不存在**，但每次启动环境加载可以并行。

或者更彻底：**写成常驻服务**（这其实就是方式 A 的 FastAPI）。

**现在不建议**——除非每日调用超过 10 次，否则方式 B 够用。

---

## 4. TTS 模型能力速查

| 项 | 值 |
|---|---|
| **模型** | MOSS-TTS-Nano-100M |
| **支持语言** | 21 种（zh, en, ar, fr, de, hi, it, pt, ru, ja, ko, nl, pl, cs, da, sv, el, tr, hu, fa, he） |
| **语音克隆** | ✅ 需要 3-10 秒参考音频 |
| **输出采样率** | **48000 Hz**（立体声） |
| **CPU RTF** | **2.37**（1 秒音频约需 2.37 秒计算） |
| **流式** | ✅ 支持，但 CPU 上首包延迟 ~3s，**不建议实时用** |
| **显存** | 0（纯 CPU） |
| **许可证** | Apache 2.0 |

### 典型耗时（CPU）

| 文本长度 | 音频时长 | 计算耗时 |
|---|---|---|
| 一句话（15 字） | 5-7 秒 | 10-20 秒 |
| 两句话（30 字） | 10-14 秒 | 20-35 秒 |

**建议给 TTS 预留 30 秒超时**。

---

## 5. 文件路径速查表

| 用途 | 路径 |
|---|---|
| **主模型** | `...\env-ai\project\TTS\moss_nano_100m\` |
| **Audio tokenizer** | `...\env-ai\project\TTS\moss_audio_tok_nano\` |
| **官方源码** | `...\env-ai\project\TTS\MOSS-TTS-Nano\` |
| **核心 API** | `...\env-ai\project\TTS\MOSS-TTS-Nano\moss_tts_nano_runtime.py`（类：`NanoTTSService`） |
| **默认中文参考音** | `...\env-ai\project\TTS\MOSS-TTS-Nano\assets\audio\zh_1.wav` |
| **英文参考音** | `...\env-ai\project\TTS\MOSS-TTS-Nano\assets\audio\en_2.wav` |
| **日文参考音** | `...\env-ai\project\TTS\MOSS-TTS-Nano\assets\audio\jp_2.wav` |
| **测试脚本** | `...\env-ai\project\TTS\test_moss_tts.py` |
| **已生成测试音频** | `...\env-ai\project\TTS\test_outputs\moss_tts\` |
| **TTS Python** | `...\env-ai\Scripts\python.exe` |

---

## 6. 验证 TTS 可用性（在 snn_env 里安全执行）

### 6.1 快速检查（10 秒内返回）

```python
import subprocess

result = subprocess.run(
    [r"E:\...\env-ai\Scripts\python.exe", "test_moss_tts.py", "--check"],
    cwd=r"E:\...\env-ai\project\TTS",
    capture_output=True,
    text=True,
    encoding="utf-8",
    timeout=30,
)
print("OK" if "[OK] 环境检查通过" in result.stdout else "FAIL")
```

**期望**：`OK`

### 6.2 完整合成测试（20 秒内返回）

```python
import subprocess

result = subprocess.run(
    [
        r"E:\...\env-ai\Scripts\python.exe",
        "test_moss_tts.py",
        "--language", "zh",
        "--text", "测试。",
    ],
    cwd=r"E:\...\env-ai\project\TTS",
    capture_output=True,
    text=True,
    encoding="utf-8",
    timeout=60,
)

# 成功标志
print("成功" if "合成完成" in result.stdout else "失败")
```

---

## 7. 返回值约定（方式 A 实现后）

```json
{
    "ok": true,
    "audio_path": "E:\\...\\env-ai\\project\\TTS\\test_outputs\\moss_tts\\synth_zh_xxx.wav",
    "sample_rate": 48000,
    "duration_sec": 6.72,
    "elapsed_sec": 15.94,
    "language": "zh",
    "reference_audio": "zh_1.wav"
}
```

失败时：

```json
{
    "ok": false,
    "error": "具体错误信息"
}
```

---

## 8. 常见错误对照

| 现象 | 原因 | 处理 |
|---|---|---|
| `Unrecognized model` | `snapshots/` 目录空（符号链接失败） | 用 `--local-dir` 重下模型 |
| `DLL load failed: onnxruntime_pybind11_state` | env-ai 里的 onnxruntime 是 cp313 二进制 | 在 env-ai 里 `pip install "onnxruntime<1.22"` |
| `No module named 'moss_tts_nano'` | 官方包没装 | 在 env-ai 里 `cd MOSS-TTS-Nano && pip install -e . --no-deps` |
| `Numpy is not available` / `numpy 版本冲突` | 你在 snn_env 里 `import` 了 env-ai 的东西 | **改用 subprocess** |
| 生成音频是静音 / 噪声 | 参考音频损坏或太短 | 换 `zh_3.wav` / `zh_6.wav` 重试 |
| `CUDA out of memory`（除非用 GPU） | 显存不足 | 用 CPU（`--device cpu`，默认） |
| 超时 | 长文本合成慢 | 加 `timeout=120`；或切短文本 |

---

## 9. 你现在（DSH）该做什么

### 场景 1：想听 TTS 效果

```python
import subprocess

subprocess.run(
    [
        r"<ENV_AI>\Scripts\python.exe",
        "test_moss_tts.py",
        "--language", "zh",
        "--text", "你好，我是家庭助手。",
    ],
    cwd=r"<ENV_AI>\project\TTS",
    timeout=60,
)
# 然后播放 test_outputs/moss_tts/ 里最新的 wav
```

### 场景 2：在 Controller 代码里集成

**暂时用方式 B（subprocess）**，等到 `run_tts_service.py` 写好后再切方式 A。

Controller 侧建议封装：

```python
# Controller/output/tts_subprocess.py
import subprocess
from pathlib import Path

ENV_AI_PY = r"<ENV_AI>\Scripts\python.exe"
TTS_ROOT = r"<ENV_AI>\project\TTS"

def synthesize(text: str, language: str = "zh", timeout: float = 120) -> Path | None:
    """调 env-ai 的 TTS，返回 wav 路径。失败返回 None。"""
    try:
        r = subprocess.run(
            [ENV_AI_PY, "test_moss_tts.py",
             "--language", language, "--text", text],
            cwd=TTS_ROOT, capture_output=True, text=True,
            encoding="utf-8", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        print(f"[TTS] 超时 ({timeout}s)")
        return None

    if r.returncode != 0:
        print(f"[TTS] 失败: {r.stderr[:300]}")
        return None

    for line in r.stdout.splitlines():
        if "已保存:" in line:
            return Path(line.split("已保存:")[1].strip())
    return None
```

### 场景 3：实现 `run_tts_service.py`（未来）

如果决定走方式 A，就在 `env-ai\project\TTS\` 里写一个 FastAPI 服务：

```python
# env-ai/project/TTS/run_tts_service.py（骨架，未实现）
from fastapi import FastAPI
from moss_tts_nano_runtime import NanoTTSService

app = FastAPI()
_service = None  # 全局单例，懒加载

@app.post("/synthesize")
def synthesize(req: dict):
    global _service
    if _service is None:
        _service = NanoTTSService(...)
    result = _service.synthesize(...)
    return {"ok": True, "audio_path": result["audio_path"], ...}
```

用 `env-ai\Scripts\python.exe run_tts_service.py` 启动。

---

## 10. 关联文档

| 文档 | 位置 | 内容 |
|---|---|---|
| **TTS 项目 README** | `...\Assistant\TTS\README.md` | 模型对比、部署步骤、已知坑 |
| **本指南** | `...\Assistant\TTS\DSH_TTS_GUIDE.md` | 你正在看 |
| **MOSS 官方文档** | `...\env-ai\project\TTS\MOSS-TTS-Nano\README.md` | 官方说明 |
| **测试脚本** | `...\env-ai\project\TTS\test_moss_tts.py` | 完整可运行代码 |

---

*最后更新：2026-10-21*
*维护者：DSH*
```

---

## 说明

**这份文档的定位**：

| 特点 | 为什么这样做 |
|---|---|
| **面向 LLM（DSH）**，不是人 | 语言更直白，全是"你该做什么" |
| **硬约束放最前面** | 环境隔离是最容易踩的坑，必须先说 |
| **三种调用方式排序** | 方式 B 现在可用，方式 A 未来推荐 |
| **每个操作都有可执行代码** | DSH 拿来即用，不用自己摸索 |
| **错误对照表** | 遇到报错时能快速定位 |
| **Controller 封装示例** | 直接给出 `tts_subprocess.py` 骨架 |

**和 `README.md` 的分工**：

- `README.md` = 项目介绍（面向开发者 / 未来接手的人）
- `DSH_TTS_GUIDE.md` = 操作手册（面向 AI 助手，怎么调）

**下一步建议**：

1. **先放这份文档**，DSH 就能通过 subprocess 调用 TTS
2. **等 Controller 需要 TTS 时**，按第 9 节场景 2 封装 `Controller/output/tts_subprocess.py`
3. **调用频率上来后**（每天 >10 次），再写 `run_tts_service.py` 切方式 A
