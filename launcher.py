"""
launcher.py —— 双击 start.bat 就会跑这个。

干三件事：
1. 检查 cookie 和依赖
2. 把 service.py 甩到后台独立运行（关掉当前窗口也不影响）
3. 告诉你现在是什么状态

之后你什么都不用做。到点它自己抢，抢到会响。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:  # noqa: BLE001
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
LOG = os.path.join(HERE, "service.log")
TARGET = "15:00:00"


def pause(msg: str = "\n按回车退出…", seconds: float = 8.0) -> None:
    """没有 stdin 的时候别崩。input() 在无终端环境会抛 EOFError 把窗口带走。"""
    try:
        input(msg)
    except Exception:  # noqa: BLE001
        print(f"（{seconds:.0f} 秒后自动关闭窗口）", flush=True)
        time.sleep(seconds)


def mutex_held() -> bool:
    """Windows 命名互斥量。service.py 活着的时候它就在，进程一死系统自动释放。"""
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenMutexW.restype = wintypes.HANDLE
        k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        h = k32.OpenMutexW(0x00100000, False, "Local\\TC_Seckill_38")
        if h:
            k32.CloseHandle(h)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def already_running() -> tuple[bool, str]:
    """
    判断是否真的在跑。

    早先只看日志文件的 mtime，结果被上一次留下的旧日志骗了。
    现在必须同时满足：最后一行不像是结束语，而且 30 秒内还在更新。
    倒计时每 0.4 秒写一行，30 秒没动基本就是死了。
    """
    if mutex_held():
        return True, "互斥量还在（进程活着）"

    if not os.path.isfile(LOG):
        return False, "没有日志文件"

    age = time.time() - os.path.getmtime(LOG)
    try:
        with open(LOG, "r", encoding="utf-8", errors="replace") as f:
            lines = [l.strip() for l in f if l.strip()]
    except Exception as e:  # noqa: BLE001
        return False, f"日志读不了（{type(e).__name__}）"

    if not lines:
        return False, "日志是空的"

    last = lines[-1]
    for kw in ("抢到了", "没抢到", "结束", "Traceback", "错误", "失败"):
        if kw in last:
            return False, f"上次已结束（日志末尾：{last[:24]}）"

    if age > 30:
        return False, f"日志已 {age:.0f} 秒没更新"

    return True, f"日志 {age:.1f} 秒前还在更新"


def main() -> int:
    print("=" * 56)
    print("  腾讯云 38 元秒杀 · 一键启动")
    print("=" * 56)

    if not os.path.isfile(os.path.join(HERE, "cookie.txt")):
        print("\n[x] 没有 cookie.txt")
        print("    先跑： python setup.py")
        pause()
        return 2

    try:
        import aiohttp  # noqa: F401
    except ImportError:
        print("\n[x] 缺 aiohttp，先装：")
        print(f'    "{PY}" -m pip install aiohttp')
        pause()
        return 2

    running, why = already_running()
    if running:
        print(f"\n[!] 看起来已经在跑了：{why}")
        print("    要重开就先关掉旧的（任务管理器结束 python.exe），再双击一次。")
        pause()
        return 3

    print(f"\n  （上次状态：{why}，可以启动）")

    # 清空旧日志，方便看这一次
    try:
        open(LOG, "w", encoding="utf-8").close()
    except Exception:  # noqa: BLE001
        pass

    print("\n启动 service.py（后台独立运行）…")
    logf = open(LOG, "ab")
    proc = subprocess.Popen(
        [PY, "-u", os.path.join(HERE, "service.py")],
        cwd=HERE,
        stdout=logf,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )
    time.sleep(4)

    if proc.poll() is not None:
        print(f"\n[x] 启动失败，退出码 {proc.returncode}。日志：")
        try:
            print(open(LOG, encoding="utf-8", errors="replace").read()[-1500:])
        except Exception:  # noqa: BLE001
            pass
        pause()
        return 4

    print(f"  ✓ 进程 PID {proc.pid} 已在后台")
    print(f"\n  目标场次  {TARGET}")
    print(f"  日志      service.log")
    print(f"\n  关掉这个窗口不影响。到点它自己抢，抢到会响六声。")
    print(f"  想看进度就打开 service.log。")
    print("\n" + "=" * 56)
    print("  现在你可以去干别的了。")
    print("=" * 56)
    time.sleep(3)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
