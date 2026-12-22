#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""第二层：系统级虚拟摄像头（OBS Virtual Camera）。"""
from __future__ import annotations

import atexit
import threading

from .obs_bridge import ObsBridge


class VirtualIO:
    """把 ObsBridge（OBS Virtual Camera）组合给 WebUI（只保留摄像头）。"""

    def __init__(self, attach_mgr=None, port: int = 8095):
        self.attach_mgr = attach_mgr
        self.port = int(port or 8095)
        self.obs = ObsBridge()
        self.obs.set_webui_port(self.port)
        self._atexit_registered = False
        self._atexit_lock = threading.Lock()
        self._register_atexit()

    def _register_atexit(self):
        with self._atexit_lock:
            if self._atexit_registered:
                return
            self._atexit_registered = True
        try:
            atexit.register(self._atexit_cleanup)
        except Exception:
            pass

    def _atexit_cleanup(self):
        try:
            self.stop_all()
        except Exception:
            pass

    def set_port(self, port: int):
        try:
            p = int(port or 0)
        except Exception:
            p = 0
        if p > 0:
            self.port = p
            try:
                self.obs.set_webui_port(p)
            except Exception:
                pass

    def _attach_state(self):
        if self.attach_mgr is None:
            return False, ""
        try:
            st = self.attach_mgr.status()
            if isinstance(st, dict) and st.get("connected"):
                return True, str(st.get("serial") or "")
        except Exception:
            pass
        return False, ""

    def status(self):
        connected, serial = self._attach_state()
        try:
            camera = self.obs.status()
        except Exception as e:
            camera = {
                "obs_installed": False, "obs_exe": "", "vcam_registered": False,
                "obs_running": False, "owned": False, "vcam_active": False,
                "error": f"读取虚拟摄像头状态失败：{type(e).__name__}",
            }
        return {
            "camera": camera,
            "attach": {"connected": bool(connected), "serial": serial},
        }

    def start_camera(self):
        if self.obs.is_running_or_starting():
            return {"ok": True}
        connected, _ = self._attach_state()
        if not connected:
            return {"ok": False, "error": "先在上面接入手机"}
        try:
            return self.obs.start()
        except Exception as e:
            return {"ok": False, "error": f"启动虚拟摄像头失败：{type(e).__name__}"}

    def stop_camera(self):
        try:
            self.obs.stop()
        except Exception:
            pass
        return {"ok": True}

    def stop_all(self):
        try:
            self.obs.stop()
        except Exception:
            pass


__all__ = ["ObsBridge", "VirtualIO"]