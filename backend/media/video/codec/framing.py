# Copyright (c) 2026 Elink contributors
"""Incremental access-unit framing for Annex-B and length-delimited AV1."""

import struct
from collections.abc import Iterator

MAX_UNIT = 32 * 1024 * 1024
_START_CODE = b"\x00\x00\x01"
_START_CODE4 = b"\x00\x00\x00\x01"
_EMULATION_PREVENTION_BYTE = 0x03
_EMULATION_ZERO_RUN = 2
_H264_AUD = 9
_H264_IDR = 5
_H264_MIN_SLICE_SIZE = 2
_MAX_GOLOMB_PREFIX_BITS = 31
_HEVC_NAL_HEADER_SIZE = 2
_HEVC_LAST_VCL_TYPE = 31
_IVF_HEADER_SIZE = 32
_IVF_FRAME_HEADER_SIZE = 12


def unescape_nal(nal: bytes) -> bytes:
    """Remove emulation-prevention bytes from a NAL payload.

    Returns:
        The raw byte sequence payload for bit parsing.

    """
    out = bytearray()
    zeros = 0
    for byte in nal:
        if zeros >= _EMULATION_ZERO_RUN and byte == _EMULATION_PREVENTION_BYTE:
            zeros = 0
            continue
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def first_mb_in_slice(nal: bytes) -> int:
    """Read the first Exp-Golomb field in an H.264 slice.

    Returns:
        The first macroblock index, or -1 for a missing or oversized prefix.

    """
    if len(nal) < _H264_MIN_SLICE_SIZE:
        return -1
    if nal[1] & 0x80:
        return 0
    # At most 63 bits of RBSP, plus up to four emulation-prevention bytes.
    head = int.from_bytes(unescape_nal(nal[1:13])[:8].ljust(8, b"\x00"), "big")
    leading = 64 - head.bit_length()
    if leading > _MAX_GOLOMB_PREFIX_BITS:
        return -1
    code_num = head >> (63 - 2 * leading)
    return code_num - 1


class AnnexBParser:
    """Split incremental Annex-B input into NAL units."""

    def __init__(self) -> None:
        """Start with no pending Annex-B data."""
        self._buf = bytearray()
        self._start: int = -1
        self._cursor: int = 0

    @property
    def buffered_bytes(self) -> int:
        """Size of the current incomplete unit."""
        return len(self._buf)

    def push(self, chunk: bytes) -> list[bytes]:
        """Keep the last NAL until the next start code arrives.

        Returns:
            Complete NALs without start codes or trailing zero bytes.

        """
        buf = self._buf
        buf += chunk
        nals: list[bytes] = []
        cursor = self._cursor
        start = self._start
        while (index := buf.find(_START_CODE, cursor)) >= 0:
            if start >= 0:
                self._append_nal(nals, start, index)
            start = index
            cursor = index + len(_START_CODE)
        # Only a partial start code can straddle the next chunk boundary.
        self._cursor = max(cursor, len(buf) - len(_START_CODE) + 1)
        if start > 0:
            del buf[:start]
            self._cursor -= start
            start = 0
        self._start = start
        return nals

    def _append_nal(self, nals: list[bytes], start: int, end: int) -> None:
        begin = start + len(_START_CODE)
        while end > begin and self._buf[end - 1] == 0:
            end -= 1
        if end > begin:
            nals.append(bytes(memoryview(self._buf)[begin:end]))

    def flush(self) -> list[bytes]:
        """Finish the stream without requiring another start code.

        Returns:
            The last nonempty NAL, if present, in a list.

        """
        nals: list[bytes] = []
        if self._start >= 0:
            self._append_nal(nals, self._start, len(self._buf))
        self._buf.clear()
        self._start = -1
        self._cursor = 0
        return nals


class _AnnexBUnits:
    def __init__(self) -> None:
        """Start with no pending slices."""
        self._current = bytearray()
        self._has_vcl = False

    @property
    def buffered_bytes(self) -> int:
        """Size of the current incomplete unit."""
        return len(self._current)

    def _append(self, nal: bytes, *, boundary: bool, vcl: bool) -> list[bytes]:
        units = [self._take()] if boundary else []
        self._current.extend(_START_CODE4)
        self._current.extend(nal)
        self._has_vcl |= vcl
        return units

    def _take(self) -> bytes:
        data = bytes(self._current)
        self._current.clear()
        self._has_vcl = False
        return data


class AccessUnitSplitter(_AnnexBUnits):
    """Collect H.264 NALs into frames using access unit delimiters and slice starts."""

    def push(self, nal: bytes) -> list[bytes]:
        """Add an H.264 NAL to the current access unit.

        Returns:
            The previous access unit in a list if the NAL starts a new frame.

        """
        kind = nal[0] & 0x1F
        is_vcl = 1 <= kind <= _H264_IDR
        boundary = (kind == _H264_AUD and bool(self._current)) or (
            is_vcl and self._has_vcl and first_mb_in_slice(nal) == 0
        )
        return self._append(nal, boundary=boundary, vcl=is_vcl)

    def take(self) -> bytes | None:
        """Drain the pending access unit at EOF.

        Returns:
            The remaining Annex-B bytes, or None for an empty buffer.

        """
        return self._take() if self._current else None


class HevcSplitter(_AnnexBUnits):
    """Collect HEVC NALs into frames using the first-slice flag and prefix NALs."""

    def push(self, nal: bytes) -> list[bytes]:
        """Add a HEVC NAL to the current access unit.

        Returns:
            The previous frame in a list at a boundary, otherwise an empty list.

        Raises:
            ValueError: A NAL header is incomplete or a frame exceeds the size limit.

        """
        if len(nal) < _HEVC_NAL_HEADER_SIZE:
            message = "Truncated HEVC NAL"
            raise ValueError(message)
        kind = (nal[0] >> 1) & 63
        vcl = kind <= _HEVC_LAST_VCL_TYPE
        first = vcl and len(nal) > _HEVC_NAL_HEADER_SIZE and bool(nal[_HEVC_NAL_HEADER_SIZE] & 128)
        boundary = self._has_vcl and (first or kind in {32, 33, 34, 35, 39})
        result = self._append(nal, boundary=boundary, vcl=vcl)
        if len(self._current) > MAX_UNIT:
            message = "HEVC access unit too large"
            raise ValueError(message)
        return result

    def take(self) -> bytes | None:
        """Discard any trailing prefix without a picture at EOF.

        Returns:
            The pending HEVC frame, or None if no slices remain.

        """
        if self._has_vcl:
            return self._take()
        self._current.clear()
        return None


class VideoFramer:
    """Split FFmpeg stdout into encoded frames without depending on a codec adapter."""

    def __init__(self, codec: str) -> None:
        """Select the parser for the encoder output format."""
        self.codec = codec
        if codec == "av1":
            self.buffer = bytearray()
            self.header = False
        else:
            self.parser = AnnexBParser()
            self.splitter = HevcSplitter() if codec == "hevc" else AccessUnitSplitter()

    def push(self, chunk: bytes) -> list[bytes]:
        """Collect complete frames from a new chunk of encoded data.

        Returns:
            Encoded frames in stream order, excluding any incomplete tail.

        Raises:
            ValueError: A unit is oversized or a stream header is invalid.

        """
        if self.codec == "av1":
            return self._push_ivf(chunk)
        output: list[bytes] = []
        for nal in self.parser.push(chunk):
            output.extend(self.splitter.push(nal))
            if self.splitter.buffered_bytes > MAX_UNIT:
                message = "Access unit too large"
                raise ValueError(message)
        if self.parser.buffered_bytes > MAX_UNIT:
            message = "NAL too large"
            raise ValueError(message)
        return output

    def _push_ivf(self, chunk: bytes) -> list[bytes]:
        self.buffer += chunk
        if not self.header:
            if len(self.buffer) < _IVF_HEADER_SIZE:
                return []
            if not self.buffer.startswith(b"DKIF") or not self.buffer.startswith(b"AV01", 8):
                message = "Invalid AV1 IVF header"
                raise ValueError(message)
            if struct.unpack_from("<H", self.buffer, 6)[0] != _IVF_HEADER_SIZE:
                message = "Unsupported IVF header size"
                raise ValueError(message)
            del self.buffer[:_IVF_HEADER_SIZE]
            self.header = True
        output: list[bytes] = []
        while len(self.buffer) >= _IVF_FRAME_HEADER_SIZE:
            size: int = struct.unpack_from("<I", self.buffer)[0]
            if not 0 < size <= MAX_UNIT:
                message = "Invalid IVF frame size"
                raise ValueError(message)
            end = _IVF_FRAME_HEADER_SIZE + size
            if len(self.buffer) < end:
                break
            output.append(bytes(memoryview(self.buffer)[_IVF_FRAME_HEADER_SIZE:end]))
            del self.buffer[:end]
        return output

    def flush(self) -> list[bytes]:
        """Finish framing at EOF.

        Returns:
            Any remaining complete Annex-B frames.

        Raises:
            ValueError: The IVF stream ends with an incomplete header or frame.

        """
        if self.codec == "av1":
            if self.buffer:
                message = "Truncated IVF frame"
                raise ValueError(message)
            return []
        output: list[bytes] = []
        for nal in self.parser.flush():
            output.extend(self.splitter.push(nal))
        tail = self.splitter.take()
        if tail:
            output.append(tail)
        return output


def _obu_header_size(header: int) -> int:
    if header & 0x81 or not header & 2:
        message = "Invalid sized AV1 OBU"
        raise ValueError(message)
    return 2 if header & 4 else 1


def sized_av1_obus(data: bytes) -> Iterator[tuple[int, bytes, bytes]]:
    """Read length-delimited AV1 units.

    Yields:
        The type, payload and full encoded bytes of each OBU.

    Raises:
        ValueError: An OBU header, length or payload is invalid or incomplete.

    """
    offset = 0
    while offset < len(data):
        start = offset
        header = data[offset]
        offset += _obu_header_size(header)
        size = 0
        for shift in range(0, 56, 7):
            if offset >= len(data):
                message = "Truncated OBU length"
                raise ValueError(message)
            byte = data[offset]
            offset += 1
            size |= (byte & 127) << shift
            if not byte & 128:
                break
        else:
            message = "Invalid OBU length"
            raise ValueError(message)
        if size > MAX_UNIT or offset + size > len(data):
            message = "Truncated OBU payload"
            raise ValueError(message)
        yield (header >> 3) & 15, data[offset : offset + size], data[start : offset + size]
        offset += size


def av1_obus(data: bytes) -> Iterator[tuple[int, bytes]]:
    """Strip the framing bytes from sized AV1 units.

    Yields:
        The type and payload of each OBU.

    """
    for kind, body, _ in sized_av1_obus(data):
        yield kind, body


def av1_keyframe(data: bytes) -> bool:
    """Inspect the first AV1 frame header.

    Returns:
        Whether the stream identifies a keyframe, or False for malformed input.

    """
    reduced = False
    try:
        for kind, body in av1_obus(data):
            if kind == 1 and body:
                reduced = bool(body[0] & 8)
            if kind in {3, 6} and body:
                return reduced or (body[0] & 0xE0) == 0
    except ValueError:
        return False
    return False
