"""仅用于由采集器独占、无需冲刷输出的子进程。"""

import subprocess


def stop_capture_process(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass  # 进程可能已在两次信号之间退出，仍需回收。
        proc.wait(timeout=3)
