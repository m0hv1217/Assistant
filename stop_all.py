#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""stop_all.py —— 一键停掉家庭助手的所有进程。

只停“确实是我们自己起的”进程，判据 = 名字对得上 + 至少一条证据：
    工作目录在项目里 / 命令行带项目路径 / 用的是本项目的 python 虚拟环境 / 占着我们的端口
认不出来的进程一律跳过并打印出来，绝不误杀别的程序。

用法：
    python stop_all.py              真停
    python stop_all.py --dry-run    只看看会停谁

平时请双击「停止助手.bat」。
"""
from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 我们自己的端口：port -> 说明
PORTS = {
    8080: "本机大模型",
    8090: "启动器",
    8095: "控制器",
    8097: "QQ 桥接",
    8099: "手机网关",
    8100: "CV 视觉",
    8201: "ASR 识别",
    8930: "手机推送接收",
    8940: "蜂群主端口",
    8941: "蜂群管理页",
}

# 我们自己的脚本 / 程序：出现任意一个就算“候选”
SCRIPTS = (
    "run_launcher.py",
    "start_all.py",
    "run_controller.py",
    "run_cv_service.py",
    "run_stream_service.py",
    "llama-server.exe",
    "tts_worker.py",
    "gsv_worker.py",
    "api_worker.py",
    "larynx_worker.py",
    "assistant_bridge.py",
    "run_gateway.py",
    "run_hive.py",
    "preview_voice.py",
    "tts_test.py",
    "transcribe.py",
    "transcribe_qwen.py",
)

LABELS = {
    "run_launcher.py": "启动器",
    "start_all.py": "启动器内核",
    "run_controller.py": "控制器",
    "llama-server.exe": "本机大模型",
    "run_stream_service.py": "ASR 语音识别",
    "run_cv_service.py": "CV 视觉",
    "tts_worker.py": "TTS 播报",
    "gsv_worker.py": "TTS 播报（GPT-SoVITS）",
    "api_worker.py": "TTS 播报（DeepSeek API）",
    "larynx_worker.py": "TTS 播报（rustlarynx 实验）",
    "assistant_bridge.py": "QQ 桥接",
    "run_gateway.py": "手机网关",
    "run_hive.py": "蜂群 HiveLink",
    "preview_voice.py": "TTS 试听脚本",
    "tts_test.py": "TTS 测试脚本",
    "transcribe.py": "Whisper 识别脚本",
    "transcribe_qwen.py": "Qwen3 识别脚本",
}

# 停止顺序：先掐总开关，再掐下游
ORDER = (
    "run_launcher.py",
    "start_all.py",
    "run_controller.py",
    "llama-server.exe",
    "run_stream_service.py",
    "run_cv_service.py",
    "tts_worker.py",
    "gsv_worker.py",
    "api_worker.py",
    "larynx_worker.py",
    "assistant_bridge.py",
    "run_hive.py",
    "run_gateway.py",
)


def _norm(s: str) -> str:
    return (s or "").replace("/", "\\").lower()


ROOT_N = _norm(str(ROOT))


def _rank(script: str) -> int:
    try:
        return ORDER.index(script)
    except ValueError:
        return len(ORDER)


def _port_owners(psutil) -> dict:
    """{pid: [port, ...]} —— 谁在监听我们的端口。"""
    owners: dict = {}
    try:
        conns = psutil.net_connections(kind="inet")
    except Exception:
        return owners
    for c in conns:
        try:
            if (c.status == psutil.CONN_LISTEN and c.laddr
                    and c.laddr.port in PORTS and c.pid):
                owners.setdefault(c.pid, [])
                if c.laddr.port not in owners[c.pid]:
                    owners[c.pid].append(c.laddr.port)
        except Exception:
            continue
    return owners


def collect(psutil):
    """返回 (要停的列表, 不敢动的列表)。"""
    owners = _port_owners(psutil)
    targets = []
    skipped = []

    for pr in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            pid = pr.info["pid"]
            name = pr.info["name"] or ""
            cmd = pr.info["cmdline"] or []
        except Exception:
            continue

        cmd_n = _norm(" ".join(cmd))
        hit = None
        for s in SCRIPTS:
            sl = s.lower()
            if sl in _norm(name) or sl in cmd_n:
                hit = s
                break

        my_ports = sorted(owners.get(pid, []))
        if hit is None and not my_ports:
            continue

        # 证据：至少一条才敢动手
        why = []
        try:
            if _norm(pr.cwd()).startswith(ROOT_N):
                why.append("工作目录在项目里")
        except Exception:
            pass
        if ROOT_N in cmd_n:
            why.append("命令行带项目路径")
        exe = _norm(cmd[0] if cmd else name)
        if ("\\venv\\snn_env\\" in exe) or ("\\venv\\env-ai\\" in exe):
            why.append("用的是项目虚拟环境")
        if my_ports:
            why.append("占着端口 " + "/".join(str(p) for p in my_ports))

        if not why:
            skipped.append((pid, name, " ".join(cmd)[:80] or "-"))
            continue

        label = LABELS.get(hit or "", "")
        if not label:
            if my_ports:
                label = "占着%s端口的东西" % PORTS[my_ports[0]]
            else:
                label = hit or name

        targets.append({
            "pid": pid,
            "name": name,
            "label": label,
            "script": hit or "",
            "why": why,
            "ports": my_ports,
            "cmd": " ".join(cmd)[:100] or name,
        })

    targets.sort(key=lambda t: (_rank(t["script"]), t["label"], t["pid"]))
    return targets, skipped


def _group(targets):
    """把同一类进程归成一行显示：[(标签, [目标, ...]), ...]（保持停止顺序）"""
    out = []
    index = {}
    for t in targets:
        key = t["label"]
        if key not in index:
            index[key] = len(out)
            out.append((key, []))
        out[index[key]][1].append(t)
    return out


def _alive(psutil, pid: int) -> bool:
    try:
        pr = psutil.Process(pid)
        return pr.is_running() and pr.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def _kill_tree(pr) -> None:
    """先杀子进程再杀自己（不统计数量，失败就算了，后面会复核）。"""
    try:
        kids = pr.children(recursive=True)
    except Exception:
        kids = []
    for ch in kids:
        try:
            ch.kill()
            ch.wait(timeout=3)
        except Exception:
            continue
    try:
        pr.kill()
        pr.wait(timeout=3)
    except Exception:
        pass


def _port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def main() -> int:
    dry = ("--dry-run" in sys.argv) or ("-n" in sys.argv)

    print("=" * 60)
    print(" 家庭助手 · 一键停止" + ("   （预览模式，不动手）" if dry else ""))
    print("=" * 60)

    try:
        import psutil
    except Exception:
        print("[错误] 找不到 psutil，无法列出进程。")
        print("       请用本项目的 python 运行：")
        print('       "E:\\...\\venv\\snn_env\\Scripts\\python.exe" stop_all.py')
        return 0

    targets, skipped = collect(psutil)
    groups = _group(targets)

    if not targets:
        print("没有发现属于本项目的进程（本来就是干净的）。")
    else:
        print("发现 %d 个工作进程：" % len(targets))
        for label, items in groups:
            pids = " / ".join(str(t["pid"]) for t in items)
            print("  %-14s %d 个   pid %s" % (label, len(items), pids))
        print()

    if targets and not dry:
        print("正在停止...")
        stuck = []
        for label, items in groups:
            for t in items:
                if not _alive(psutil, t["pid"]):
                    continue
                try:
                    _kill_tree(psutil.Process(t["pid"]))
                except Exception:
                    pass
            # 复核一次，没死就再补一刀
            for t in items:
                if _alive(psutil, t["pid"]):
                    try:
                        _kill_tree(psutil.Process(t["pid"]))
                    except Exception:
                        pass
            left = [t for t in items if _alive(psutil, t["pid"])]
            seen = sum(1 for t in items if t["pid"] not in {x["pid"] for x in left})
            print("  %-14s %d / %d 已结束" % (label, seen, len(items)))
            stuck.extend(left)
        print()
        print("合计 %d / %d 个进程已结束。" % (len(targets) - len(stuck), len(targets)))
        if stuck:
            print("没停掉的（可能权限不足，或者在别的用户下运行）：")
            for t in stuck:
                print("  %-14s pid %-6d  %s" % (t["label"], t["pid"], t["cmd"]))
        print()

        # 给系统一点时间真正释放端口
        for _ in range(20):
            if all(_port_free(p) for p in PORTS):
                break
            time.sleep(0.25)

    # 端口体检
    print("-" * 60)
    print("端口检查：")
    busy = []
    for port in sorted(PORTS):
        free = _port_free(port)
        print("  %-5d %-5s %s" % (port, PORTS[port], "空闲" if free else "仍被占用"))
        if not free:
            busy.append(port)

    if skipped:
        print()
        print("-" * 60)
        print("下面这些名字看着像，但证据不足，我没动它们（你自己判断）：")
        for pid, name, cmd in skipped:
            print("  pid %-6d %s  %s" % (pid, name, cmd))

    print()
    if busy:
        print("[注意] 还有端口被占着：%s" % ", ".join(str(p) for p in busy))
        left = _port_owners(psutil)
        for pid, ports in sorted(left.items()):
            if any(p in busy for p in ports):
                print("       pid %d 占着 %s" % (pid, "/".join(str(x) for x in ports)))
        print("       是别的程序就手动关掉；是我们的就再运行一次本脚本。")
    else:
        print(f"[完成] {len(PORTS)} 个端口全部空闲，可以放心关窗口了。")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(0)
