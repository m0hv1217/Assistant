"""POST /recognize —— 上传图片，返回人脸 + 人体识别结果"""
from __future__ import annotations

import time
from typing import Optional

import cv2
import numpy as np
from fastapi import APIRouter, File, HTTPException, UploadFile

from cv.api.deps import get_service
from cv.schemas import DetectResponse, FaceResultModel, PersonBoxModel


router = APIRouter()


def _decode_image(data: bytes) -> np.ndarray:
    """把上传的字节流解码为 BGR ndarray"""
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(status_code=400, detail="无法解码图片")
    return img


@router.post("/recognize", response_model=DetectResponse,
             summary="识别一张图片")
async def recognize(file: UploadFile = File(..., description="图片文件")):
    """
    上传一张图片，返回：
    - faces: 每张人脸的身份、性别、年龄、活体、相似度
    - persons: 每具人体的位置和置信度
    """
    svc = get_service()
    t0 = time.time()

    try:
        data = await file.read()
        img = _decode_image(data)
    except HTTPException:
        raise
    except Exception as e:
        return DetectResponse(ok=False, error=f"读取失败: {e}")

    try:
        result = svc.detect_all(img)
    except Exception as e:
        return DetectResponse(ok=False, error=f"检测失败: {e}")

    h, w = img.shape[:2]
    elapsed = (time.time() - t0) * 1000

    faces = [FaceResultModel(**f) for f in result["faces"]]
    persons = [PersonBoxModel(**p) for p in result["persons"]]

    return DetectResponse(
        ok=True,
        image_size=(w, h),
        faces=faces,
        persons=persons,
        elapsed_ms=elapsed,
    )