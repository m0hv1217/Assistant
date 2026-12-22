# -*- coding: utf-8 -*-
"""能力表（HiveLink v0.3 §5.1 / 附录 B）。

caps_digest 对「不含 caps_digest 自身」的能力表对象做 JCS + SHA-256。
"""
from __future__ import annotations

import copy
import hashlib
from typing import Any, Dict, Tuple

from . import jcs


def compute_caps_digest(caps_obj: Dict[str, Any]) -> str:
    body = copy.deepcopy(caps_obj)
    body.pop("caps_digest", None)
    return "sha256:" + hashlib.sha256(jcs.dumps(body)).hexdigest()


def build_caps(revision: int = 1) -> Dict[str, Any]:
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError("caps_revision 必须是 >= 1 的整数")
    base: Dict[str, Any] = {
        "caps_schema_version": 1,
        "caps_revision": int(revision),
        "services": {
            "ui.display": {
                "state": "available",
                "surface": "loopback_admin",
                "loopback_only": True,
            },
        },
        "limits": {
            "max_table_hops": 2,
        },
    }
    base["caps_digest"] = compute_caps_digest(base)
    return base


def verify_caps_digest(caps_obj: Dict[str, Any]) -> bool:
    if not isinstance(caps_obj, dict):
        return False
    digest = caps_obj.get("caps_digest")
    if not isinstance(digest, str):
        return False
    return digest == compute_caps_digest(caps_obj)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate_remote_caps(caps_obj: Any, declared_revision: int, declared_digest: str,
                         declared_schema_version: int) -> Tuple[bool, Dict[str, bool]]:
    """对 GET /hive/v0/caps 取回体做四项绑定校验（§5.1）。

    ① 取回体重算 digest == 取回体自带 caps_digest；
    ② 取回 digest == 已接受签名声明里的 caps_digest；
    ③ 取回 caps_revision == 声明里的 caps_revision；
    ④ 取回 caps_schema_version == 声明里的 caps_schema_version。
    """
    checks: Dict[str, bool] = {
        "digest_self_consistent": False,
        "digest_matches_declaration": False,
        "revision_matches_declaration": False,
        "schema_matches_declaration": False,
    }
    if not isinstance(caps_obj, dict):
        return False, checks
    try:
        checks["digest_self_consistent"] = bool(verify_caps_digest(caps_obj))
    except Exception:
        checks["digest_self_consistent"] = False
    fetched_digest = caps_obj.get("caps_digest")
    fetched_revision = caps_obj.get("caps_revision")
    fetched_schema = caps_obj.get("caps_schema_version")
    checks["digest_matches_declaration"] = (
        isinstance(fetched_digest, str) and fetched_digest == declared_digest
    )
    checks["revision_matches_declaration"] = (
        _is_int(fetched_revision) and int(fetched_revision) == int(declared_revision)
    )
    checks["schema_matches_declaration"] = (
        _is_int(fetched_schema) and int(fetched_schema) == int(declared_schema_version)
    )
    return all(checks.values()), checks