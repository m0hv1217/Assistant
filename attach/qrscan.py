"""手机扫码枪解码（只读内存、不写盘）。

- 输入手机摄像头拍到的 JPEG 字节，用本机 OpenCV 解码二维码 / 常见一维条码；
- 只读内存：不写盘、不联网、不打印内容；
- 二维码上限约 134 字节（45 模块，version 7）：version 8（49 模块，≥135 字节 / 45 个汉字）
  时本机 cv2 的 QRCodeDetector / Multi / Aruco 都解不出（已知限制）；
- 条码为 EAN/UPC 等常见一维码（cv2.barcode.BarcodeDetector）。
"""
from __future__ import annotations

MAX_SIDE = 2000
BARCODE_SIDE = 480

_ERR_NO_DATA = "没有收到手机画面，请再扫一次"
_ERR_NO_CV = "电脑端缺少扫码组件（OpenCV），扫码暂时用不了"
_ERR_BAD_IMAGE = "这张照片读不出来（不是有效图片），请再扫一次"
_ERR_NOT_FOUND = "没识别到二维码或条形码：把码放正、离近一点、光线亮一点"

_cv2_cache = None
_cv2_failed = False
_np_cache = None
_np_failed = False


def _load_cv2():
    """延迟加载 cv2 并缓存；缺 OpenCV 只试一次，返回 None。"""
    global _cv2_cache, _cv2_failed
    if _cv2_cache is not None:
        return _cv2_cache
    if _cv2_failed:
        return None
    try:
        import cv2  # type: ignore
    except Exception:
        _cv2_failed = True
        return None
    _cv2_cache = cv2
    return cv2


def _load_numpy():
    """延迟加载 numpy 并缓存；失败只试一次，返回 None。"""
    global _np_cache, _np_failed
    if _np_cache is not None:
        return _np_cache
    if _np_failed:
        return None
    try:
        import numpy  # type: ignore
    except Exception:
        _np_failed = True
        return None
    _np_cache = numpy
    return numpy


def _first_text(values) -> str:
    """从解码器返回的文案序列里取第一个非空字符串（原样返回，不 strip 内容）。"""
    if values is None:
        return ""
    try:
        for v in values:
            if isinstance(v, str) and v.strip():
                return v
    except Exception:
        return ""
    return ""


def _decode_qr(cv2, arr):
    """按 QRCodeDetector → detectAndDecodeMulti → QRCodeDetectorAruco 依次尝试。"""
    try:
        res = cv2.QRCodeDetector().detectAndDecode(arr)
        text = _first_text((res[0],)) if res else ""
        if text:
            return text, "qrcode"
    except Exception:
        pass
    try:
        multi = cv2.QRCodeDetector().detectAndDecodeMulti(arr)
        if multi and multi[0]:
            infos = multi[1] if len(multi) > 1 else ()
            text = _first_text(infos)
            if text:
                return text, "qrcode"
    except Exception:
        pass
    try:
        if hasattr(cv2, "QRCodeDetectorAruco"):
            res = cv2.QRCodeDetectorAruco().detectAndDecode(arr)
            text = _first_text((res[0],)) if res else ""
            if text:
                return text, "qrcode_aruco"
    except Exception:
        pass
    return "", ""


def _barcode_once(det, arr) -> str:
    """调一次 detectAndDecodeWithType（4 元组，用下标取，不写死元组长度）。"""
    res = det.detectAndDecodeWithType(arr)
    if not res or not res[0]:
        return ""
    infos = res[1] if len(res) > 1 else ()
    return _first_text(infos)


def _decode_barcode(cv2, arr) -> str:
    """BarcodeDetector：先原图；失败且图宽 > 480 时整图缩到 480 宽再试一次。"""
    try:
        if not hasattr(cv2, "barcode"):
            return ""
        det = cv2.barcode.BarcodeDetector()
    except Exception:
        return ""
    try:
        text = _barcode_once(det, arr)
        if text:
            return text
    except Exception:
        pass
    try:
        if arr.shape[1] > BARCODE_SIDE:
            h, w = arr.shape[:2]
            nw = BARCODE_SIDE
            nh = max(1, int(round(h * float(nw) / float(w))))
            small = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_AREA)
            text = _barcode_once(det, small)
            if text:
                return text
    except Exception:
        pass
    return ""


def decode_image(jpeg_bytes) -> dict:
    """解一张手机拍到的 JPEG：成功 {ok,text,format,decoder}；失败 {ok:False,error}。"""
    if not isinstance(jpeg_bytes, (bytes, bytearray)) or len(jpeg_bytes) < 4:
        return {"ok": False, "error": _ERR_NO_DATA}
    cv2 = _load_cv2()
    if cv2 is None:
        return {"ok": False, "error": _ERR_NO_CV}
    np = _load_numpy()
    if np is None:
        return {"ok": False, "error": _ERR_NO_CV}
    try:
        buf = np.frombuffer(bytes(jpeg_bytes), np.uint8)
        arr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    except Exception:
        return {"ok": False, "error": _ERR_BAD_IMAGE}
    if arr is None or getattr(arr, "size", 0) == 0:
        return {"ok": False, "error": _ERR_BAD_IMAGE}
    try:
        h, w = arr.shape[:2]
        if max(h, w) > MAX_SIDE:
            scale = float(MAX_SIDE) / float(max(h, w))
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            arr = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_AREA)
    except Exception:
        pass
    text, decoder = _decode_qr(cv2, arr)
    if text:
        return {"ok": True, "text": text, "format": "qr", "decoder": decoder}
    btext = _decode_barcode(cv2, arr)
    if btext:
        return {"ok": True, "text": btext, "format": "barcode", "decoder": "barcode"}
    return {"ok": False, "error": _ERR_NOT_FOUND}