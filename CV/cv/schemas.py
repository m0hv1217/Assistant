"""Pydantic 数据模型 —— 对外统一输出结构"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


# ============================================================
# 内部核心模型（被 FaceService 使用）
# ============================================================

class FaceResultModel(BaseModel):
    """单张人脸的识别结果"""
    bbox: tuple[int, int, int, int] = Field(
        ..., description="人脸框 (x1, y1, x2, y2)"
    )
    name: Optional[str] = Field(
        None, description="识别到的姓名；陌生人时为 None"
    )
    similarity: float = Field(
        0.0, description="与最相似样本的余弦相似度"
    )
    is_known: bool = Field(
        False, description="是否为人脸库中的已知人员"
    )
    gender: str = Field(
        "?", description="M / F / ?"
    )
    age: int = Field(
        0, description="估计年龄"
    )
    is_live: bool = Field(
        True, description="活体检测结果"
    )
    liveness_score: Optional[float] = Field(
        None, description="活体分数（无插件时为 None）"
    )
    det_score: float = Field(
        0.0, description="人脸检测置信度"
    )


class PersonBoxModel(BaseModel):
    """单个人体检测框（YOLO）"""
    bbox: tuple[int, int, int, int] = Field(
        ..., description="人体框 (x1, y1, x2, y2)"
    )
    confidence: float = Field(
        ..., description="检测置信度"
    )
    person_id: int = Field(
        0, description="同一帧内的编号（按面积从大到小）"
    )


# ============================================================
# API 请求 / 响应模型
# ============================================================

class DetectResponse(BaseModel):
    """POST /recognize 的响应"""
    ok: bool = True
    timestamp: str = Field(
        default_factory=lambda: datetime.now().isoformat(timespec="seconds")
    )
    image_size: Optional[tuple[int, int]] = Field(
        None, description="(width, height)"
    )
    faces: list[FaceResultModel] = Field(default_factory=list)
    persons: list[PersonBoxModel] = Field(default_factory=list)
    elapsed_ms: float = 0.0
    error: Optional[str] = None


class RegisterResponse(BaseModel):
    """POST /register 的响应"""
    ok: bool = True
    name: str = ""
    gender: str = "?"
    age: int = 0
    num_samples: int = Field(
        0, description="该人累计的向量样本数"
    )
    det_score: float = 0.0
    elapsed_ms: float = 0.0
    message: str = ""


class PersonRecord(BaseModel):
    """人脸库中一条人员记录"""
    id: int
    name: str
    gender: str = "?"
    age: int = 0
    created_at: str = ""
    num_samples: int = 0


class PersonListResponse(BaseModel):
    """GET /persons 的响应"""
    ok: bool = True
    count: int = 0
    persons: list[PersonRecord] = Field(default_factory=list)


class DeleteResponse(BaseModel):
    """DELETE /persons/{name} 和 POST /reload 的响应"""
    ok: bool
    name: str
    message: str = ""


class StatsResponse(BaseModel):
    """GET /stats 的响应"""
    ok: bool = True
    service: str = "CV"
    version: str = "0.4"
    registered_persons: int = 0
    total_vectors: int = 0
    yolo_enabled: bool = False
    face_model: str = ""
    uptime_sec: float = 0.0
    total_requests: int = 0
    total_faces_detected: int = 0


class HealthResponse(BaseModel):
    """GET /health 的响应"""
    ok: bool = True
    status: str = "healthy"