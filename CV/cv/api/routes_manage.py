"""GET/DELETE /persons, POST /reload —— 人脸库管理"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from cv.api.deps import get_service, incr_request
from cv.schemas import (
    DeleteResponse, PersonListResponse, PersonRecord,
)


router = APIRouter()


# ============================================================
# GET /persons —— 列出所有已注册的人
# ============================================================

@router.get("/persons", response_model=PersonListResponse,
            summary="列出所有已注册的人")
def list_persons():
    """返回人脸库中所有人员（含性别、年龄、样本数）。

    注意：num_samples 是 .npy 里的向量数，一个同名多次注册会累加。
    """
    svc = get_service()
    incr_request()

    rows = svc.list_persons()
    records = [
        PersonRecord(
            id=r.id,
            name=r.name,
            gender=r.gender,
            age=r.age,
            created_at=r.created_at,
            num_samples=r.num_samples,
        )
        for r in rows
    ]
    return PersonListResponse(ok=True, count=len(records), persons=records)


# ============================================================
# DELETE /persons/{name} —— 删除某人
# ============================================================

@router.delete("/persons/{name}", response_model=DeleteResponse,
               summary="删除某人")
def delete_person(name: str):
    """按姓名删除。

    同时删除：
        - SQLite persons 表中的记录
        - data/embeddings/{hash}.npy 向量文件
        - 重建匹配矩阵

    返回 ok=False 时说明库里没有这个人（HTTP 仍是 200）。
    """
    svc = get_service()
    incr_request()

    # 防御性检查：路径参数理论上不会为空，但保留防止边界情况
    if not name.strip():
        raise HTTPException(status_code=400, detail="name 不能为空")

    ok = svc.delete(name)
    if ok:
        return DeleteResponse(ok=True, name=name, message="删除成功")
    return DeleteResponse(ok=False, name=name, message="未找到")


# ============================================================
# POST /reload —— 重新加载人脸库（不重启服务）
# ============================================================

@router.post("/reload", response_model=DeleteResponse,
             summary="重新加载人脸库（不重启服务）")
def reload_db():
    """从磁盘重新加载所有向量文件，重建匹配矩阵。

    用途：手动修改过 data/embeddings/*.npy 或 faces.db 后，
         不想重启整个 CV 服务时，调用此端点即可热重载。
    """
    svc = get_service()
    incr_request()

    try:
        svc.reload()
    except Exception as e:
        # reload 内部已有 try/except 容错，这里再包一层是为了
        # 万一向量文件损坏导致整体抛错，能返回一个明确的失败响应。
        return DeleteResponse(
            ok=False, name="*",
            message=f"重载失败: {type(e).__name__}: {e}",
        )

    return DeleteResponse(ok=True, name="*", message="人脸库已重载")