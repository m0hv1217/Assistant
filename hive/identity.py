# -*- coding: utf-8 -*-
"""节点身份、P-256 自签证书、SPKI 指纹、签名与验签工具。"""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from . import PAIR_DOMAIN, PROTO, SIGNATURE_ALG, STATEMENT_DOMAIN
from . import jcs
from .store import atomic_write_bytes, atomic_write_json, chmod_private
from .wire import now_ms

UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
KEY_STORAGE = "software_file"


class IdentityError(Exception):
    pass


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(text: str) -> bytes:
    if not isinstance(text, str):
        raise ValueError("base64 value must be str")
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise ValueError("invalid base64") from exc


def validate_uuid4(value: Any) -> bool:
    if not isinstance(value, str) or not UUID4_RE.match(value):
        return False
    try:
        return uuid.UUID(value).version == 4
    except Exception:
        return False


def is_hex32(value: Any) -> bool:
    return isinstance(value, str) and bool(HEX32_RE.fullmatch(value.lower()))


def spki_der_from_public_key(public_key: ec.EllipticCurvePublicKey) -> bytes:
    return public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def spki_der_from_private_key(private_key: ec.EllipticCurvePrivateKey) -> bytes:
    return spki_der_from_public_key(private_key.public_key())


def fingerprint_from_spki_der(spki_der: bytes) -> str:
    return "sha256:" + hashlib.sha256(spki_der).hexdigest()


def parse_public_key_b64(text: str) -> Tuple[ec.EllipticCurvePublicKey, bytes, str]:
    der = b64d(text)
    key = serialization.load_der_public_key(der)
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("identity_public_key 不是 EC P-256 公钥")
    # 重新编码，避免非规范 DER 输入。
    canon = spki_der_from_public_key(key)
    return key, canon, fingerprint_from_spki_der(canon)


def fingerprint_from_cert_der(cert_der: bytes) -> str:
    cert = x509.load_der_x509_certificate(cert_der)
    pub = cert.public_key()
    if not isinstance(pub, ec.EllipticCurvePublicKey) or not isinstance(pub.curve, ec.SECP256R1):
        raise ValueError("证书公钥不是 EC P-256")
    return fingerprint_from_spki_der(spki_der_from_public_key(pub))


def cert_pem_from_der(cert_der: bytes) -> str:
    cert = x509.load_der_x509_certificate(cert_der)
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def load_cert_pem(pem: str) -> x509.Certificate:
    if not isinstance(pem, str) or "BEGIN CERTIFICATE" not in pem:
        raise ValueError("无效的 PEM 证书")
    return x509.load_pem_x509_certificate(pem.encode("ascii"))


def display_fingerprint(fingerprint: str) -> str:
    """界面显示：取 sha256: 后的前 16 位 hex，4 位一组大写。"""
    if not isinstance(fingerprint, str):
        return ""
    body = fingerprint[7:] if fingerprint.startswith("sha256:") else fingerprint
    head = body[:16].upper()
    return "-".join(head[i:i + 4] for i in range(0, len(head), 4))


def sign_bytes(private_key: ec.EllipticCurvePrivateKey, data: bytes) -> bytes:
    return private_key.sign(data, ec.ECDSA(hashes.SHA256()))


def verify_bytes(public_key: ec.EllipticCurvePublicKey, signature_der: bytes, data: bytes) -> bool:
    try:
        public_key.verify(signature_der, data, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def sign_domain_payload(private_key: ec.EllipticCurvePrivateKey, domain: bytes, payload: bytes) -> str:
    return b64e(sign_bytes(private_key, domain + payload))


def verify_domain_payload_b64(public_key: ec.EllipticCurvePublicKey, domain: bytes,
                              payload: bytes, signature_b64: str) -> bool:
    try:
        sig = b64d(signature_b64)
    except ValueError:
        return False
    return verify_bytes(public_key, sig, domain + payload)


def sign_statement_fields(private_key: ec.EllipticCurvePrivateKey, fields: Dict[str, Any]) -> str:
    canon = jcs.dumps(fields)
    return sign_domain_payload(private_key, STATEMENT_DOMAIN, canon)


def verify_statement_fields_b64(public_key: ec.EllipticCurvePublicKey, fields: Dict[str, Any],
                                signature_b64: str) -> bool:
    try:
        canon = jcs.dumps(fields)
    except Exception:
        return False
    return verify_domain_payload_b64(public_key, STATEMENT_DOMAIN, canon, signature_b64)


def build_self_signed_certificate(private_key: ec.EllipticCurvePrivateKey,
                                  node_id: str) -> x509.Certificate:
    now = datetime.now(timezone.utc)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_id)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=365 * 20) + timedelta(minutes=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
    )
    return builder.sign(private_key, hashes.SHA256())


class Identity:
    """进程内身份对象。repr/public_dict 永不包含私钥。"""

    def __init__(self, data_dir: Path, node_id: str, boot_id: str, name: str,
                 key_version: int, created_at: int, private_key: ec.EllipticCurvePrivateKey,
                 certificate: x509.Certificate):
        self.data_dir = Path(data_dir)
        self.node_id = node_id
        self.boot_id = boot_id
        self.proto = PROTO
        self.name = name
        self.key_version = int(key_version)
        self.created_at = int(created_at)
        self.key_storage = KEY_STORAGE
        self._private_key = private_key
        self._certificate = certificate
        self.identity_public_key = b64e(spki_der_from_private_key(private_key))
        self.key_fingerprint = fingerprint_from_spki_der(b64d(self.identity_public_key))
        self.cert_path = self.data_dir / "identity_cert.pem"
        self.key_path = self.data_dir / "identity_key.pem"
        self.json_path = self.data_dir / "identity.json"

    def __repr__(self) -> str:
        return f"Identity(node_id={self.node_id!r}, name={self.name!r}, fp={display_fingerprint(self.key_fingerprint)})"

    @property
    def private_key(self) -> ec.EllipticCurvePrivateKey:
        return self._private_key

    @property
    def public_key(self) -> ec.EllipticCurvePublicKey:
        return self._private_key.public_key()

    @property
    def certificate(self) -> x509.Certificate:
        return self._certificate

    @property
    def cert_pem(self) -> str:
        return self._certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")

    @property
    def cert_der(self) -> bytes:
        return self._certificate.public_bytes(serialization.Encoding.DER)

    def public_dict(self, include_boot_id: bool = True) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "node_id": self.node_id,
            "proto": self.proto,
            "name": self.name,
            "key_version": self.key_version,
            "created_at": self.created_at,
            "identity_public_key": self.identity_public_key,
            "key_fingerprint": self.key_fingerprint,
            "key_storage": self.key_storage,
        }
        if include_boot_id:
            out["boot_id"] = self.boot_id
        return out

    def persistent_dict(self) -> Dict[str, Any]:
        return self.public_dict(include_boot_id=False)


def _write_key_file(path: Path, private_key: ec.EllipticCurvePrivateKey) -> None:
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    atomic_write_bytes(path, pem, mode=0o600)
    # POSIX 生效；Windows 只会落只读位，没有真正的 0600 权限效果。
    try:
        os.chmod(str(path), 0o600)
    except OSError:
        pass


def _load_key_file(path: Path) -> ec.EllipticCurvePrivateKey:
    data = path.read_bytes()
    key = serialization.load_pem_private_key(data, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise IdentityError("identity_key.pem 不是 EC P-256 私钥")
    return key


def _cert_matches_identity(cert: x509.Certificate, node_id: str, fingerprint: str) -> bool:
    try:
        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(cn) != 1 or cn[0].value != node_id:
            return False
        pub = cert.public_key()
        if not isinstance(pub, ec.EllipticCurvePublicKey) or not isinstance(pub.curve, ec.SECP256R1):
            return False
        return fingerprint_from_spki_der(spki_der_from_public_key(pub)) == fingerprint
    except Exception:
        return False


def load_or_create_identity(data_dir: Path, name_override: Optional[str] = None,
                            log: Optional[Any] = None) -> Identity:
    """加载已有身份或首次生成。boot_id 每进程新生成，不写入持久身份文件。"""
    def _log(msg: str) -> None:
        if log:
            log(msg)

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    boot_id = secrets.token_hex(16)
    json_path = data_dir / "identity.json"
    key_path = data_dir / "identity_key.pem"
    cert_path = data_dir / "identity_cert.pem"

    private_key: Optional[ec.EllipticCurvePrivateKey] = None
    node_id: Optional[str] = None
    created_at: int = now_ms()
    key_version = 1
    name = "电脑助手"

    loaded = False
    if json_path.exists() and key_path.exists():
        try:
            meta = json_load_identity(json_path)
            nid = meta.get("node_id")
            if not validate_uuid4(nid):
                raise IdentityError("node_id 不是标准 UUIDv4")
            key = _load_key_file(key_path)
            fp = fingerprint_from_spki_der(spki_der_from_private_key(key))
            if meta.get("key_fingerprint") != fp or meta.get("identity_public_key") != b64e(spki_der_from_private_key(key)):
                raise IdentityError("identity.json 与私钥公钥不匹配")
            private_key = key
            node_id = nid
            created_at = int(meta.get("created_at") or now_ms())
            key_version = int(meta.get("key_version") or 1)
            name = str(meta.get("name") or "电脑助手")
            loaded = True
        except Exception as exc:
            _log(f"[hive] 身份文件不完整或损坏（{type(exc).__name__}），按新身份重建。")

    if not loaded:
        private_key = ec.generate_private_key(ec.SECP256R1())
        node_id = str(uuid.uuid4())
        created_at = now_ms()
        key_version = 1
        name = "电脑助手"
        _write_key_file(key_path, private_key)
    else:
        chmod_private(key_path, 0o600)

    assert private_key is not None and node_id is not None
    fingerprint = fingerprint_from_spki_der(spki_der_from_private_key(private_key))

    cert: Optional[x509.Certificate] = None
    if cert_path.exists():
        try:
            cand = x509.load_pem_x509_certificate(cert_path.read_bytes())
            if _cert_matches_identity(cand, node_id, fingerprint):
                cert = cand
        except Exception:
            cert = None
    if cert is None:
        cert = build_self_signed_certificate(private_key, node_id)
        atomic_write_bytes(cert_path, cert.public_bytes(serialization.Encoding.PEM))

    if name_override is not None:
        cleaned = str(name_override).strip()
        if cleaned:
            name = cleaned[:32]
    name = (name or "电脑助手")[:32]

    identity = Identity(
        data_dir=data_dir,
        node_id=node_id,
        boot_id=boot_id,
        name=name,
        key_version=key_version,
        created_at=created_at,
        private_key=private_key,
        certificate=cert,
    )
    # 磁盘文件只保留长期身份字段；boot_id 留在内存与运行时响应/广播。
    atomic_write_json(json_path, identity.persistent_dict())
    return identity


def json_load_identity(path: Path) -> Dict[str, Any]:
    import json
    obj = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise IdentityError("identity.json 不是对象")
    return obj


def reissue_certificate(identity: Identity) -> x509.Certificate:
    """用同一把身份密钥重签证书；SPKI 指纹不变。"""
    cert = build_self_signed_certificate(identity.private_key, identity.node_id)
    atomic_write_bytes(identity.cert_path, cert.public_bytes(serialization.Encoding.PEM))
    identity._certificate = cert
    return cert


def verify_key_fingerprint_consistency(identity_public_key: str, key_fingerprint: Any) -> Tuple[ec.EllipticCurvePublicKey, str]:
    """校验 key_fingerprint 与 identity_public_key 自洽；返回 (公钥, 实算指纹)。"""
    pub, _der, fp = parse_public_key_b64(identity_public_key)
    if key_fingerprint is not None:
        if not isinstance(key_fingerprint, str) or key_fingerprint != fp:
            raise ValueError("key_fingerprint 与 identity_public_key 不自洽")
    return pub, fp