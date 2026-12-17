"""汇总桌面会话性能快照，不持有运行中的媒体对象。"""

from __future__ import annotations

import math
import platform
import sys
from datetime import datetime, timezone

from . import __version__
from .error_report import sanitize_report

_TIMINGS = (
    "capture_ms",
    "queue_ms",
    "encode_ms",
    "decode_feed_ms",
    "decode_output_ms",
    "decode_queue_ms",
    "decode_call_ms",
    "pixel_convert_ms",
    "display_prepare_ms",
    "render_ms",
)


def _stage_timings(extra: dict) -> dict:
    stages = {}
    for key in _TIMINGS:
        # 先复制采样队列，避免排序时读到下一帧。
        values = sorted(
            float(value)
            for value in list(extra.get(key, ()))
            if value >= 0 and math.isfinite(value)
        )
        if not values:
            continue
        summary = {
            "samples": len(values),
            "min_ms": round(values[0], 3),
            "max_ms": round(values[-1], 3),
        }
        for percent in (50, 95, 99):
            index = round((percent / 100.0) * (len(values) - 1))
            summary[f"p{percent}_ms"] = round(values[index], 3)
        stages[key.removesuffix("_ms")] = summary
    return stages


def build_report(
    *,
    mode: str | None,
    settings: dict | None,
    session: dict,
    extra: dict,
    audio: dict,
    control: dict,
) -> dict:
    return sanitize_report(
        {
            "app": "elink",
            "version": __version__,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "mode": mode or "idle",
            "environment": {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "frozen": bool(getattr(sys, "frozen", False)),
                "processor": platform.processor(),
            },
            "settings": settings,
            "session": session,
            "stages": _stage_timings(extra),
            "audio": audio,
            "control_channel": control,
            "limitations": [
                "stage timings cover pipeline encode/decode/render only, not network RTT",
                "samples come from the current or most recent session and are capped at 4096",
            ],
        }
    )
