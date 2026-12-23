# Copyright (c) 2026 Elink contributors
"""Keyframe recovery for codec switches."""

from __future__ import annotations

from dataclasses import replace

from backend.media.packet import Packet, is_keyframe, split_annexb

from .framing import sized_av1_obus

_REQUIRED: dict[str, tuple[int, ...]] = {"h264": (7, 8), "hevc": (32, 33, 34), "av1": (1,)}
_HEVC_FIRST_BLA = 16
_HEVC_LAST_IDR = 20


def _is_annexb_restart(packet: Packet) -> bool:
    if packet.codec.value == "hevc":
        # CRA can depend on leading RASL pictures; resume on BLA/IDR only.
        return any(
            _HEVC_FIRST_BLA <= ((nal[0] >> 1) & 63) <= _HEVC_LAST_IDR
            for nal in split_annexb(packet.data)
        )
    return is_keyframe(packet.data, codec=packet.codec)


class RecoveryPoint:
    """Retain sequence parameters and resume only at independently decodable frames."""

    def __init__(self) -> None:
        """Start with no cached parameters."""
        self.codec: str | None = None
        self.parameters: dict[int, bytes] = {}

    def observe(self, packet: Packet) -> None:
        """Cache parameter sets for the current codec only."""
        codec = packet.codec.value
        if codec != self.codec:
            self.codec, self.parameters = codec, {}
        if codec == "av1":
            for kind, _, raw in sized_av1_obus(packet.data):
                if kind == 1:
                    self.parameters[kind] = raw
            return
        required = _REQUIRED.get(codec)
        if not required:
            return
        for nal in split_annexb(packet.data):
            kind = (nal[0] >> 1) & 63 if codec == "hevc" else nal[0] & 31
            if kind in required:
                self.parameters[kind] = b"\0\0\0\1" + nal

    def recover(self, packet: Packet) -> Packet | None:
        """Prepend the cached parameters of an independently decodable packet.

        Returns:
            A restart packet or None until all required parameters are known.

        """
        codec = packet.codec.value
        if self.codec != codec:
            return None
        required = _REQUIRED.get(codec)
        if not required or not all(kind in self.parameters for kind in required):
            return None
        if codec != "av1" and not _is_annexb_restart(packet):
            return None
        data = b"".join([*(self.parameters[kind] for kind in required), packet.data])
        # AV1 reduced-still-picture mode is signalled by the cached sequence header.
        if codec == "av1" and not is_keyframe(data, codec=packet.codec):
            return None
        return replace(packet, data=data, keyframe=True)
