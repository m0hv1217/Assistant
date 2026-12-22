# -*- coding: utf-8 -*-
"""HiveLink v0.3 测试向量生成（一次性脚本，仅生成文档附录 F 用的数据）。
规范化规则：RFC 8785（JCS）的受限子集——
  - 对象键按 UTF-16 码元排序（与 RFC 8785 一致）
  - 无多余空白：分隔符 "," 和 ":"
  - 字符串：UTF-8，已按 JSON 最小转义（RFC 8785 规定）
  - 数值只允许整数且 |n| <= 2^53-1（本协议签名载荷不含小数）
"""
import hashlib
import hmac
import io
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OPENSSL = r"C:\Program Files\Git\usr\bin\openssl.exe"


def utf16_key(s):
    return s.encode("utf-16-be")


def jcs_escape_string(s):
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == '\\':
            out.append('\\\\')
        elif ch == '\b':
            out.append('\\b')
        elif ch == '\f':
            out.append('\\f')
        elif ch == '\n':
            out.append('\\n')
        elif ch == '\r':
            out.append('\\r')
        elif ch == '\t':
            out.append('\\t')
        elif o < 0x20:
            out.append('\\u%04x' % o)
        else:
            out.append(ch)
    out.append('"')
    return ''.join(out)


def jcs(value):
    """返回规范化后的 UTF-8 字节串（本协议受限子集）。"""
    if value is None:
        return b'null'
    if value is True:
        return b'true'
    if value is False:
        return b'false'
    if isinstance(value, int):
        return str(value).encode('ascii')
    if isinstance(value, str):
        return jcs_escape_string(value).encode('utf-8')
    if isinstance(value, list):
        return b'[' + b','.join(jcs(v) for v in value) + b']'
    if isinstance(value, dict):
        keys = sorted(value.keys(), key=utf16_key)
        parts = []
        for k in keys:
            parts.append(jcs_escape_string(k).encode('utf-8') + b':' + jcs(value[k]))
        return b'{' + b','.join(parts) + b'}'
    raise TypeError('unsupported type in JCS subset: %r' % (type(value),))


def main():
    caps = {
        "caps_schema_version": 1,
        "caps_revision": 3,
        "services": {
            "vision.camera": {"state": "available", "resolutions": [[1920, 1080], [1280, 720]], "can_stream": True, "max_streams": 1},
            "vision.person.count": {"state": "available", "model": "yolov8n"},
            "vision.face.detect": {"state": "available", "model": "scrfd_500m"},
            "vision.face.recognize": {"state": "degraded", "reason": "人脸模型文件缺失", "dim": 512},
            "audio.mic": {"state": "available", "rate": 16000, "channels": 1, "max_seconds": 300},
            "audio.speaker.verify": {"state": "unavailable", "reason": "声纹模型未安装", "dim": 192},
            "ui.display": {"state": "available", "size": [1440, 3200], "notifications": True},
        },
        "limits": {"cpu_pct_max": 50},
    }
    caps_canon = jcs(caps)
    caps_digest = "sha256:" + hashlib.sha256(caps_canon).hexdigest()

    statement = {
        "origin_node_id": "6f1c2b8a-4e5d-4c1a-9b2e-7a3d5c8e9f01",
        "boot_id": "9b7e5d3c1a2f4e6d8c0b2a4f6e8d0c2b",
        "counter": 7,
        "name": "客厅的手机",
        "node_status": "ready",
        "caps_digest": caps_digest,
        "caps_schema_version": 1,
        "caps_revision": 3,
        "issued_at": 1797400000000,
        "expires_at": 1797400300000,
        "key_version": 1,
    }
    canon = jcs(statement)

    domain = b"hivelink-node-statement-v0\n"
    sig_input = domain + canon
    with io.open(os.path.join(HERE, "statement.json"), "wb") as f:
        f.write(json.dumps(statement, ensure_ascii=False, indent=2).encode("utf-8"))
    with io.open(os.path.join(HERE, "caps.json"), "wb") as f:
        f.write(json.dumps(caps, ensure_ascii=False, indent=2).encode("utf-8"))
    with io.open(os.path.join(HERE, "caps_canon.bin"), "wb") as f:
        f.write(caps_canon)
    with io.open(os.path.join(HERE, "statement_canon.bin"), "wb") as f:
        f.write(canon)
    with io.open(os.path.join(HERE, "sig_input.bin"), "wb") as f:
        f.write(sig_input)
    print("caps_digest=", caps_digest)
    print("caps_canon_len=", len(caps_canon))
    print("statement_canon_len=", len(canon))
    print("sig_input_sha256=", hashlib.sha256(sig_input).hexdigest())


if __name__ == "__main__":
    main()
