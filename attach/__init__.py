"""USB 手机接入（adb forward → 目-MU 2.10 的 8935 /attach/* 端点）"""
from .manager import AttachError, AttachManager

__version__ = "2026.12.20"
__all__ = ["AttachError", "AttachManager"]