"""Pydantic 模型"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator


# ============================================================
# 语言代码
# ============================================================

SUPPORTED_LANGS = {"auto", "en", "zh", "ja", "ko", "yue"}
LANG_DESCRIPTION = "auto | en | zh | ja | ko | yue"


# ============================================================
# 请求 / 响应
# ============================================================

class StartRequest(BaseModel):
    source: str = Field("mic", description="mic | system")
    device_id: Optional[int] = Field(None, description="设备编号")
    phone_url: Optional[str] = Field(None, description="手机麦克风（USB 接入）的 PCM 流地址；source=phone 时由 webui 注入")
    # model 为 None 时，服务端用 config 里的默认模型
    model: Optional[str] = Field(
        None,
        description="模型名；不传则用服务端默认",
    )
    language: str = Field("auto", description=LANG_DESCRIPTION)

    @field_validator("language")
    @classmethod
    def check_language(cls, v: str) -> str:
        v = (v or "auto").lower().strip()
        if v not in SUPPORTED_LANGS:
            raise ValueError(
                f"不支持的语言: {v}，可选: {sorted(SUPPORTED_LANGS)}"
            )
        return v


class StartResponse(BaseModel):
    ok: bool = True
    session_id: str = ""
    model: str = ""
    source: str = ""
    language: str = ""
    message: str = ""


class StopResponse(BaseModel):
    ok: bool = True
    message: str = ""


class StatusResponse(BaseModel):
    running: bool = False
    session_id: str = ""
    model: str = ""
    source: str = ""
    language: str = ""
    seq: int = 0
    subscribers: int = 0


class HealthResponse(BaseModel):
    ok: bool = True
    status: str = "healthy"