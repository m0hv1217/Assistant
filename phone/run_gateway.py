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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='目-MU 手机网关')
    parser.add_argument('--config', default=str(DEFAULT_CONFIG_PATH),
                        help='配置文件（默认 config/phone.json）')
    parser.add_argument('--data-dir', default='', help='数据目录（默认 data/phone）')
    parser.add_argument('--port', type=int, default=None, help='面板端口覆盖')
    parser.add_argument('--push-port', type=int, default=None, help='手机推送端口覆盖')
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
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
