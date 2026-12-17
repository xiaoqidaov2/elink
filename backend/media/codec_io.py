"""音视频子进程共用的管道和输出队列操作。"""

import queue
from threading import Thread
from typing import BinaryIO, TypeVar

_T = TypeVar("_T")


def write_all(sink: BinaryIO, data: bytes) -> None:
    """无缓冲 stdin 可能短写，必须接着写完当前帧。"""
    view = memoryview(data)
    while view:
        written = sink.write(view)
        if not written:
            raise OSError("管道写入返回 0")
        view = view[written:]


def finish_input(stdin: BinaryIO | None, reader: Thread | None) -> None:
    try:
        if stdin is not None and not stdin.closed:
            stdin.close()
    except OSError:
        pass  # 子进程可能已经退出，仍需等待读取线程收集诊断和尾包。
    if reader is not None:
        reader.join(timeout=10)


def drain_packets(packets: queue.Queue[_T]) -> list[_T]:
    """非阻塞取出已有包，保留退出哨兵供具体编码器处理。"""
    output = []
    while True:
        try:
            output.append(packets.get_nowait())
        except queue.Empty:
            return output
