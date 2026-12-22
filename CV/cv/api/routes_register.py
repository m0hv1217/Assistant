"""POST /register —— 注册一个人脸"""
from __future__ import annotations

import time

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from cv.api.deps import get_service, incr_request
from cv.schemas import RegisterResponse


router = APIRouter()


def _decode_image(data: bytes) -> np.ndarray:
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(status_code=400, detail="无法解码图片")
    return img


@router.post("/register", response_model=RegisterResponse,
             summary="注册一个人")
async def register(
    name: str = Form(..., description="姓名"),
    file: UploadFile = File(..., description="人脸图片"),
):
    """
    上传一张清晰的人脸图片，注册到人脸库。

    同名重复调用会**追加**样本（不覆盖），多角度注册能提高识别率。
    """
    svc = get_service()
    incr_request()
    t0 = time.time()

    name = name.strip()
    if not name:
        return RegisterResponse(ok=False, message="name 不能为空")

    try:
        data = await file.read()
        img = _decode_image(data)
    except HTTPException as e:
        return RegisterResponse(ok=False, message=str(e.detail))
    except Exception as e:
        return RegisterResponse(ok=False, message=f"读取失败: {e}")

    try:
        res = svc.register(name, img)
    except Exception as e:
        return RegisterResponse(ok=False, message=f"注册失败: {e}")

    elapsed = (time.time() - t0) * 1000

    if not res.get("ok"):
        return RegisterResponse(
            ok=False, name=name,
            message=res.get("message", "未知错误"),
            elapsed_ms=elapsed,
        )

    return RegisterResponse(
        ok=True,
        name=res["name"],
        gender=res["gender"],
        age=res["age"],
        num_samples=res["num_samples"],
        det_score=res.get("det_score", 0.0),
        elapsed_ms=elapsed,
        message="注册成功",
    )