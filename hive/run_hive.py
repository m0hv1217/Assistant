# -*- coding: utf-8 -*-
"""蜂群 HiveLink v0 Assistant 端进程入口。

用法：
  python hive/run_hive.py [--port 8940] [--admin-port 8941]
                           [--discovery-port 8931] [--pair-port 0]
                           [--data-dir DIR] [--name NAME]
"""
from __future__ import annotations

import argparse
import signal
import ssl
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hive import (  # noqa: E402
    DEFAULT_ADMIN_PORT,
    DEFAULT_DISCOVERY_PORT,
    DEFAULT_MAIN_PORT,
)
from hive.admin import start_admin_server  # noqa: E402
from hive.identity import display_fingerprint  # noqa: E402
from hive.server import HiveService  # noqa: E402


def _check_tls13() -> None:
    if not getattr(ssl, "HAS_TLSv1_3", False) or not hasattr(ssl.TLSVersion, "TLSv1_3"):
        raise RuntimeError("当前 Python/OpenSSL 不支持 TLS 1.3，拒绝启动 hive 服务")


def _log(msg: str) -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("utf-8", "replace").decode("ascii", "replace"), flush=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="HiveLink v0 Assistant 节点（独立进程，不改旧网关）")
    p.add_argument("--port", type=int, default=DEFAULT_MAIN_PORT, help="HTTPS mTLS 主端口（默认 8940）")
    p.add_argument("--admin-port", type=int, default=DEFAULT_ADMIN_PORT, help="回环管理页端口（默认 8941）")
    p.add_argument("--discovery-port", type=int, default=DEFAULT_DISCOVERY_PORT, help="UDP 发现端口（默认 8931）")
    p.add_argument("--pair-port", type=int, default=0, help="配对临时端口（默认 0=系统分配）")
    p.add_argument("--data-dir", default=None, help="数据目录（默认 data/hive，不可写时回退 hive_data/）")
    p.add_argument("--name", default=None, help="节点显示名（最多 32 字符）")
    p.add_argument("--caps-revision", type=int, default=1,
                   help="仅测试用：覆盖本机能力表 caps_revision（默认 1，必须 >= 1）")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.caps_revision < 1:
        print("[hive] 启动失败：--caps-revision 必须 >= 1", file=sys.stderr)
        return 2
    try:
        _check_tls13()
    except Exception as exc:
        print(f"[hive] 启动失败：{exc}", file=sys.stderr)
        return 2

    service = None
    admin_srv = None
    admin_th = None
    stop = threading.Event()

    def _on_signal(signum, frame):  # noqa: ARG001
        stop.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass

    try:
        service = HiveService(
            root=ROOT,
            data_dir=args.data_dir,
            name=args.name,
            port=args.port,
            admin_port=args.admin_port,
            discovery_port=args.discovery_port,
            pair_port=args.pair_port,
            log=_log,
            caps_revision=args.caps_revision,
        )
        service.start_network()
        admin_srv, admin_th, actual_admin = start_admin_server(service, args.admin_port)
        service.admin_port = actual_admin
        ident = service.identity
        _log(f"[hive] 数据目录: {service.data_dir}")
        _log(f"[hive] 节点 ID: {ident.node_id}")
        _log(f"[hive] 指纹: {display_fingerprint(ident.key_fingerprint)}  ({ident.key_fingerprint})")
        _log(f"[hive] 管理页: http://127.0.0.1:{actual_admin}/")
        _log(f"[hive] HTTPS 主端口: https://0.0.0.0:{service.port}/hive/v0/ (TLS 1.3 mTLS)")
        _log(f"[hive] UDP 发现端口: {args.discovery_port}")
        _log(f"[hive] 本机能力表 revision: {service.caps.get('caps_revision')}")
        _log("[hive] 按 Ctrl+C 停止")
    except Exception as exc:
        _log(f"[hive] 启动失败：{type(exc).__name__}: {exc}")
        if admin_srv is not None:
            try:
                admin_srv.shutdown()
                admin_srv.server_close()
            except Exception:
                pass
        if service is not None:
            try:
                service.stop_network()
            except Exception:
                pass
        return 1

    try:
        while not stop.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        if admin_srv is not None:
            try:
                admin_srv.shutdown()
            except Exception:
                pass
            try:
                admin_srv.server_close()
            except Exception:
                pass
        if admin_th is not None:
            try:
                admin_th.join(timeout=2.0)
            except Exception:
                pass
        if service is not None:
            try:
                service.stop_network()
            except Exception:
                pass
        _log("[hive] 已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())