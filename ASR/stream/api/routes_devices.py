"""GET /devices —— 列出可用的音频输入设备"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel


router = APIRouter()


class DeviceInfo(BaseModel):
    id: int
    name: str
    type: str                # "mic" | "loopback"
    channels: int = 0
    sample_rate: int = 0
    hostapi: str = ""
    is_default: bool = False


class DevicesResponse(BaseModel):
    ok: bool = True
    mics: list[DeviceInfo] = []
    loopbacks: list[DeviceInfo] = []


def _list_mics() -> list[DeviceInfo]:
    try:
        import sounddevice as sd
    except ImportError:
        return []

    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return []

    try:
        default = sd.default.device
        default_mic = default[0] if isinstance(default, (list, tuple)) else default
    except Exception:
        default_mic = None

    # 配置里指定的默认麦克风（按名字解析）也标成默认，前端下拉框会自动选中
    try:
        from .deps import resolve_default_mic, MIC_NAME_HINT, get_session
        sess = get_session()
        preferred = getattr(sess, "device_id", None) if sess is not None else None
        if preferred is None:
            preferred = resolve_default_mic(MIC_NAME_HINT)
    except Exception:
        preferred = None

    out = []
    for i, d in enumerate(devices):
        if d.get("max_input_channels", 0) > 0:
            api_name = ""
            try:
                api_name = hostapis[d["hostapi"]]["name"]
            except Exception:
                pass
            out.append(DeviceInfo(
                id=i,
                name=d["name"],
                type="mic",
                channels=d["max_input_channels"],
                sample_rate=int(d.get("default_samplerate", 0)),
                hostapi=api_name,
                is_default=(i == preferred) or (i == default_mic),
            ))
    return out


def _list_loopbacks() -> list[DeviceInfo]:
    try:
        import soundcard as sc
    except ImportError:
        return []

    # soundcard 有时会因 COM 未初始化报错，整体兜底
    try:
        # 2026-12-04：FastAPI 的线程池线程里 COM 默认没初始化，soundcard 枚举
        # 扬声器会抛 RuntimeError 0x800401f0（日志里每次刷那一行）。在这里按线程
        # 初始化一次，不影响别的东西。
        try:
            import pythoncom
            pythoncom.CoInitialize()
        except Exception:
            pass

        default_name = None
        try:
            default_name = sc.default_speaker().name
        except Exception:
            pass

        out = []
        for i, s in enumerate(sc.all_speakers()):
            out.append(DeviceInfo(
                id=i,
                name=s.name,
                type="loopback",
                is_default=(s.name == default_name),
            ))
        return out
    except Exception as e:
        # COM 或设备枚举失败，返回空列表（前端会显示"无可用设备"）
        print(f"[Devices] 枚举 loopback 失败: {type(e).__name__}: {e}")
        return []

@router.get("/devices", response_model=DevicesResponse,
            summary="列出可用音频设备")
def list_devices():
    return DevicesResponse(
        ok=True,
        mics=_list_mics(),
        loopbacks=_list_loopbacks(),
    )