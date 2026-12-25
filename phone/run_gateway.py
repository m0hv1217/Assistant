# -*- coding: utf-8 -*-
"""手机网关入口：python phone/run_gateway.py"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from phone.config import DEFAULT_CONFIG_PATH, load_config  # noqa: E402
from phone.gateway import CODE_HINT, PhoneGateway  # noqa: E402


STRANGER_MODES = ("off", "notify", "speak")


def _apply_stranger_override(cfg, mode):
    """命令行 --stranger-mode 只覆盖本次进程内存里的 mode（不写回 phone.json）。"""
    if mode in STRANGER_MODES:
        cfg.stranger = dict(cfg.stranger or {})
        cfg.stranger["mode"] = mode
    return cfg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='目-MU 手机网关')
    parser.add_argument('--config', default=str(DEFAULT_CONFIG_PATH),
                        help='配置文件（默认 config/phone.json）')
    parser.add_argument('--data-dir', default='', help='数据目录（默认 data/phone）')
    parser.add_argument('--port', type=int, default=None, help='面板端口覆盖')
    parser.add_argument('--push-port', type=int, default=None, help='手机推送端口覆盖')
    parser.add_argument('--stranger-mode', choices=list(STRANGER_MODES), default=None,
                        metavar='{off,notify,speak}',
                        help='陌生人播报模式覆盖（默认按 config/phone.json；不写回配置）')
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.stranger_mode is not None:
        _apply_stranger_override(cfg, args.stranger_mode)
    if not cfg.enabled:
        print('[手机网关] 注意：config/phone.json 里 enabled=false；'
              '这次是手动启动，仍然会跑。')
    gateway = PhoneGateway(cfg, data_dir=args.data_dir or None,
                           listen_port=args.port, push_port=args.push_port)
    try:
        gateway.start()
    except RuntimeError as exc:
        print(f'[手机网关] 启动失败：{exc}')
        return 1
    print(f'手机网关已启动：http://{cfg.listen}:{gateway.panel_port}/'
          f'（等手机推送 0.0.0.0:{gateway.push_listen_port}）')
    print(f"[手机网关] 陌生人播报: {cfg.stranger.get('mode', 'off')}"
          f"{'（命令行覆盖，未写回配置）' if args.stranger_mode else ''}")
    if not cfg.auth_ready():
        print(f'[手机网关] {CODE_HINT}')
    print('[手机网关] 按 Ctrl+C 退出')
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print('\n[手机网关] 收到中断，正在退出...')
    finally:
        gateway.stop()
    print('[手机网关] 已停止')
    return 0


if __name__ == '__main__':
    sys.exit(main())
