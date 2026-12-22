# -*- coding: utf-8 -*-
"""RFC 8785 JCS 受限子集（HiveLink v0.3 §9.1）。

只允许：null / bool / 整数(|n| <= 2^53-1) / 字符串 / 数组 / 字符串键对象。
禁止浮点、NaN、Infinity、重复键、未配对代理项。
"""
from __future__ import annotations

import json
from typing import Any

MAX_SAFE_INTEGER = 9007199254740991


def _utf16_key(text: str) -> bytes:
    if not isinstance(text, str):
        raise TypeError("JCS object keys must be strings")
    try:
        return text.encode("utf-16-be")
    except UnicodeEncodeError as exc:
        raise ValueError("JCS strings must not contain unpaired surrogates") from exc


def _escape_string(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("JCS string value must be str")
    out = ['"']
    for ch in text:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError("JCS strings must not contain unpaired surrogates")
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20:
            out.append("\\u%04x" % code)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def dumps(value: Any) -> bytes:
    """返回 JCS 规范化 UTF-8 字节串。"""
    if value is None:
        return b"null"
    if value is True:
        return b"true"
    if value is False:
        return b"false"
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise ValueError("JCS integer out of safe range")
        return str(value).encode("ascii")
    if isinstance(value, str):
        return _escape_string(value).encode("utf-8")
    if isinstance(value, (list, tuple)):
        return b"[" + b",".join(dumps(v) for v in value) + b"]"
    if isinstance(value, dict):
        for k in value.keys():
            if not isinstance(k, str):
                raise TypeError("JCS object keys must be strings")
        keys = sorted(value.keys(), key=_utf16_key)
        parts = []
        for k in keys:
            parts.append(_escape_string(k).encode("utf-8") + b":" + dumps(value[k]))
        return b"{" + b",".join(parts) + b"}"
    raise TypeError("unsupported type in JCS subset: %r" % (type(value),))


def loads(data: Any) -> Any:
    """严格解析 JSON：重复键、浮点、NaN/Infinity 一律拒绝。"""
    if isinstance(data, (bytes, bytearray)):
        text = bytes(data).decode("utf-8")
    elif isinstance(data, str):
        text = data
    else:
        raise TypeError("loads expects str or bytes")

    def _pairs(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError("duplicate JSON key: %s" % k)
            obj[k] = v
        return obj

    def _bad_float(_text):
        raise ValueError("floating point is not allowed in JCS subset")

    def _bad_constant(_text):
        raise ValueError("NaN/Infinity is not allowed in JCS subset")

    return json.loads(
        text,
        object_pairs_hook=_pairs,
        parse_float=_bad_float,
        parse_constant=_bad_constant,
    )