# Copyright (c) 2026 Elink contributors
"""NVIDIA NVENC 硬件编码（``-c:v h264_nvenc``）.

可用性必须在运行时探测：驱动缺失或显卡不支持时 ffmpeg 会在打开阶段失败，
由注册表回退到 ``libx264``。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class H264NvencEncoder(FfmpegEncoderBase):
    """用 NVENC 编码低延迟 H.264，按目标码率和帧率限定缓冲区."""

    name = "h264_nvenc"
    codec = CodecId.H264.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (
        ("-preset", "p1"),
        ("-tune", "ull"),
        ("-rc", "cbr"),
        ("-rc-lookahead", "0"),
        ("-zerolatency", "1"),
    )

    def video_args(self) -> list[str]:
        """为 NVENC 追加约两帧目标码量的缓冲区，最小为 300000 位.

        Returns:
            带有 -bufsize 的视频参数；未指定帧率时按每秒 30 帧计算。

        """
        fps = self.stream.framerate or 30
        buffer_bits = max(300_000, round(2 * self.config.bitrate_kbps * 1000 / fps))
        args = super().video_args()
        args.extend(("-bufsize", str(buffer_bits)))
        return args
