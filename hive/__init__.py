# -*- coding: utf-8 -*-
"""HiveLink v0.3 Assistant 端底座。

导入本包时把随包携带的 cryptography 放到 sys.path 前面，避免依赖全局 pip。
"""
from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_VENDOR = _HERE / "_vendor"
if _VENDOR.is_dir():
    _vp = str(_VENDOR)
    if _vp not in sys.path:
        sys.path.insert(0, _vp)

PROTO = "hive/0.1"
STATEMENT_DOMAIN = b"hivelink-node-statement-v0\n"
PAIR_DOMAIN = b"hivelink-pair-confirm-v0\n"
SIGNATURE_ALG = "ecdsa-p256-sha256"

# 参与签名的 11 个字段（v0.3 §9.1 2026-12-17 勘误）
SIGNED_STATEMENT_FIELDS = (
    "origin_node_id",
    "boot_id",
    "counter",
    "name",
    "node_status",
    "key_version",
    "caps_schema_version",
    "caps_revision",
    "caps_digest",
    "issued_at",
    "expires_at",
)
OUTER_STATEMENT_FIELDS = ("identity_public_key", "signature_alg", "signature")

NODE_STATUSES = ("ready", "degraded", "restarting", "maintenance")
LINK_STATUSES = ("up", "suspect", "down", "unknown")
SESSION_STATUSES = ("active", "idle", "closed", "none")

DEFAULT_MAIN_PORT = 8940
DEFAULT_ADMIN_PORT = 8941
DEFAULT_DISCOVERY_PORT = 8931
STATEMENT_TTL_MS = 300_000
DISCOVERY_INTERVAL_S = 4.0
DISCOVERY_TTL_MS = 15_000
PAIR_WINDOW_TTL_S = 120
PAIR_LOCK_SECONDS = 60
PAIR_MAX_WRONG = 5