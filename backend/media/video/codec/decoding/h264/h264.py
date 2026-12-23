# Copyright (c) 2026 Elink contributors
"""Parse the dimensions in an H.264 sequence parameter set."""

from __future__ import annotations

from backend.logging.logger import get_logger
from backend.media.packet import split_annexb
from backend.media.video.codec.framing import unescape_nal

logger = get_logger(__name__)

#: 这些 profile 的 SPS 里多出 chroma_format_idc / scaling_list 等字段
_HIGH_PROFILE_IDS = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135})
_CHROMA_SUB = {0: (1, 1), 1: (2, 2), 2: (2, 1), 3: (1, 1)}
_SPS_NAL_TYPE = 7
_CHROMA_444 = 3
_SCALING_4X4_LISTS = 6
_MAX_GOLOMB_PREFIX = 32
_MAX_POC_OFFSETS = 255
_POC_FROM_FRAME_NUM = 2


class BitReader:
    """按位读取（SPS 是比特对齐的变长语法，不能用字节索引）."""

    def __init__(self, data: bytes) -> None:
        """Start at the first bit of the unescaped payload."""
        self._data = data
        self._bit = 0

    def u(self, count: int) -> int:
        """Read a fixed-width unsigned field, most significant bit first.

        Returns:
            The unsigned value of the next count bits.

        Raises:
            ValueError: The width is negative or the field is truncated.

        """
        if count < 0 or self._bit + count > len(self._data) * 8:
            reason = "码流提前结束或位宽无效"
            raise ValueError(reason)
        value = 0
        for _ in range(count):
            byte_index = self._bit >> 3
            bit = (self._data[byte_index] >> (7 - (self._bit & 7))) & 1
            value = (value << 1) | bit
            self._bit += 1
        return value

    def skip(self, count: int) -> None:
        """Advance past a field without decoding it.

        Raises:
            ValueError: The field would cross the payload boundary.

        """
        if count < 0 or self._bit + count > len(self._data) * 8:
            reason = "跳过字段超出码流范围"
            raise ValueError(reason)
        self._bit += count

    def ue(self) -> int:
        """Read an unsigned Exp-Golomb field.

        Returns:
            The decoded nonnegative integer.

        Raises:
            ValueError: The field is truncated or its prefix exceeds 32 zero bits.

        """
        leading = 0
        while self.u(1) == 0:
            leading += 1
            if leading > _MAX_GOLOMB_PREFIX:
                reason = "ue(v) 非法"
                raise ValueError(reason)
        return (1 << leading) - 1 + self.u(leading)

    def se(self) -> int:
        """Read a signed Exp-Golomb field.

        Returns:
            The signed value, with odd codes positive and even codes negative.

        """
        value = self.ue()
        magnitude = (value + 1) // 2
        return magnitude if value % 2 else -magnitude


def _skip_scaling_lists(reader: BitReader, chroma: int) -> None:
    for index in range(12 if chroma == _CHROMA_444 else 8):
        if not reader.u(1):
            continue
        scale = 8
        for _ in range(16 if index < _SCALING_4X4_LISTS else 64):
            scale = (scale + reader.se()) % 256
            if scale == 0:
                # The remainder of this list is implicit; there are no more deltas.
                break


def _chroma_subsampling(reader: BitReader) -> tuple[int, int]:
    profile = reader.u(8)
    reader.skip(16)  # constraint flags, reserved bits and level_idc
    reader.ue()  # seq_parameter_set_id
    if profile not in _HIGH_PROFILE_IDS:
        return _CHROMA_SUB[1]
    chroma = reader.ue()
    if chroma not in _CHROMA_SUB:
        reason = "非法色度格式"
        raise ValueError(reason)
    if chroma == _CHROMA_444:
        reader.skip(1)  # separate_colour_plane_flag; crop units remain 1 x 1
    reader.ue()  # bit_depth_luma_minus8
    reader.ue()  # bit_depth_chroma_minus8
    reader.skip(1)  # qpprime_y_zero_transform_bypass_flag
    if reader.u(1):
        _skip_scaling_lists(reader, chroma)
    return _CHROMA_SUB[chroma]


def _skip_picture_order(reader: BitReader) -> None:
    reader.ue()  # log2_max_frame_num_minus4
    poc_type = reader.ue()
    if poc_type == 0:
        reader.ue()  # log2_max_pic_order_cnt_lsb_minus4
    elif poc_type == 1:
        reader.skip(1)  # delta_pic_order_always_zero_flag
        reader.se()  # offset_for_non_ref_pic
        reader.se()  # offset_for_top_to_bottom_field
        count = reader.ue()
        if count > _MAX_POC_OFFSETS:
            reason = "图像顺序偏移数量超限"
            raise ValueError(reason)
        for _ in range(count):
            reader.se()
    elif poc_type != _POC_FROM_FRAME_NUM:
        reason = "非法图像顺序类型"
        raise ValueError(reason)


def _parse_sps_dimensions(nal: bytes) -> tuple[int, int]:
    reader = BitReader(unescape_nal(nal[1:]))
    sub_width, sub_height = _chroma_subsampling(reader)
    _skip_picture_order(reader)
    reader.ue()  # max_num_ref_frames
    reader.skip(1)  # gaps_in_frame_num_value_allowed_flag
    width = (reader.ue() + 1) * 16
    height = (reader.ue() + 1) * 16
    frame_mbs_only = reader.u(1)
    if not frame_mbs_only:
        reader.skip(1)  # mb_adaptive_frame_field_flag
    reader.skip(1)  # direct_8x8_inference_flag
    if reader.u(1):
        # Monochrome also has cropping, with one luma sample per unit.
        width -= (reader.ue() + reader.ue()) * sub_width
        height -= (reader.ue() + reader.ue()) * sub_height
    if width <= 0 or height <= 0:
        reason = "裁剪后画面尺寸无效"
        raise ValueError(reason)
    return width, height * (2 - frame_mbs_only)


def parse_sps_dimensions(annexb: bytes) -> tuple[int, int] | None:
    """从 Annex-B 数据中解析 SPS 宽高；没有 SPS 或解析失败返回 None.

    Returns:
        按色度采样和场模式裁剪后的尺寸；没有可用 SPS 时为 None。

    """
    for nal in split_annexb(annexb):
        if not nal or (nal[0] & 0x1F) != _SPS_NAL_TYPE:
            continue
        try:
            return _parse_sps_dimensions(nal)
        except ValueError:
            logger.debug("SPS 解析失败", exc_info=True)
            return None
    return None


def __getattr__(name: str):
    """Keep the historical software decoder import without an import cycle."""
    if name == "H264Decoder":
        from backend.media.video.codec.inprocess import InprocessDecoder

        return InprocessDecoder
    raise AttributeError(name)
