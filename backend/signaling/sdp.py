# Copyright (c) 2026 Elink contributors
"""解析和构造 WebRTC 媒体协商使用的 SDP.

会话和媒体段分别按原顺序保存属性，包括尚不认识的扩展。传输层只消费
结构化字段，不直接拼接或重写 SDP 文本。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from typing import TYPE_CHECKING, TypedDict, Unpack

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.nat.candidate import Candidate, NatError
from backend.security.dtls_srtp import DtlsSrtpParameters

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = get_logger(__name__)

CRLF = "\r\n"
_UNSPECIFIED_IPV4 = str(IPv4Address(0))
_ORIGIN_FIELDS = 6
_MIN_MEDIA_FIELDS = 4


class SdpError(ElinkError):
    """描述缺少必要的 SDP 字段或包含无法解析的结构."""

    code = ErrorCode.INVALID_ARGUMENT


@dataclass
class SdpOrigin:
    """描述会话发起者、版本及源地址的 o= 行."""

    username: str = "-"
    session_id: str = "0"
    session_version: str = "0"
    net_type: str = "IN"
    address_type: str = "IP4"
    address: str = _UNSPECIFIED_IPV4

    def to_line(self) -> str:
        """序列化源信息，不附加换行符.

        Returns:
            不含行尾分隔符的源信息行。

        """
        return (
            f"o={self.username} {self.session_id} {self.session_version} "
            f"{self.net_type} {self.address_type} {self.address}"
        )


@dataclass
class SdpMedia:
    """一个 ``m=`` 段及其属性."""

    kind: str
    port: int = 9
    protocol: str = "UDP/TLS/RTP/SAVPF"
    formats: list[str] = field(default_factory=list[str])
    attributes: list[str] = field(default_factory=list[str])

    # ---- 属性读取 ----
    def get(self, name: str) -> str | None:
        """读取第一个属性，标志属性返回空串，不存在时返回 None.

        Returns:
            首个值；标志属性为空串，缺失时为 None。

        """
        prefix = f"{name}:"
        for line in self.attributes:
            if line == name:
                return ""
            if line.startswith(prefix):
                return line[len(prefix) :]
        return None

    def _values(self, name: str) -> Iterator[str]:
        prefix = f"{name}:"
        for line in self.attributes:
            if line.startswith(prefix):
                yield line[len(prefix) :]

    def get_all(self, name: str) -> list[str]:
        """按出现顺序返回全部带冒号的同名属性值.

        Returns:
            值列表；缺失或只有标志属性时为空列表。

        """
        return list(self._values(name))

    def has(self, name: str) -> bool:
        """检查标志属性或带值属性是否存在.

        Returns:
            至少出现一次指定属性时为 True。

        """
        return self.get(name) is not None

    # ---- 结构化视图 ----
    @property
    def mid(self) -> str:
        """媒体段标识，未提供时沿用默认标识 0."""
        return self.get("mid") or "0"

    @property
    def direction(self) -> str:
        """读取收发方向，未声明时允许双向传输."""
        for candidate in ("sendrecv", "sendonly", "recvonly", "inactive"):
            if candidate in self.attributes:
                return candidate
        return "sendrecv"

    @property
    def ice_ufrag(self) -> str:
        """媒体段的 ICE 用户名片段，未提供时为空."""
        return self.get("ice-ufrag") or ""

    @property
    def ice_pwd(self) -> str:
        """媒体段的 ICE 密码，未提供时为空."""
        return self.get("ice-pwd") or ""

    @property
    def candidates(self) -> list[Candidate]:
        """按接收顺序返回可解析的 ICE 候选，忽略单条损坏的候选."""
        result: list[Candidate] = []
        for value in self._values("candidate"):
            try:
                result.append(Candidate.from_sdp(value))
            except NatError:
                logger.debug("忽略无法解析的媒体候选")
        return result

    def _payload_map(self, name: str) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for value in self._values(name):
            match value.split(maxsplit=1):
                case [payload_type, specification]:
                    mapping[payload_type] = specification
                case _:
                    continue
        return mapping

    @property
    def rtpmap(self) -> dict[str, str]:
        """按载荷类型索引 RTP 编码、时钟频率及可选声道数."""
        return self._payload_map("rtpmap")

    @property
    def fmtp(self) -> dict[str, str]:
        """按载荷类型索引编码格式参数，重复声明取最后一条."""
        return self._payload_map("fmtp")

    def codec_names(self) -> list[str]:
        """按声明顺序返回带载荷类型的编码名称.

        Returns:
            按声明顺序排列的编码名称，括号内为载荷类型编号。

        """
        return [f"{name.partition('/')[0]}({pt})" for pt, name in self.rtpmap.items()]

    # ---- 便捷写入 ----
    def set_attribute(self, name: str, value: str | None = None) -> None:
        """替换所有同名属性，值为 None 时写入标志属性."""
        self.remove_attribute(name)
        self.attributes.append(name if value is None else f"{name}:{value}")

    def remove_attribute(self, name: str) -> None:
        """删除全部同名的标志属性及带值属性."""
        prefix = f"{name}:"
        self.attributes = [
            line for line in self.attributes if line != name and not line.startswith(prefix)
        ]

    def add_candidate(self, candidate: Candidate) -> None:
        """在已有候选之后追加一个 ICE 候选."""
        self.attributes.append(f"candidate:{candidate.to_sdp()}")

    def to_lines(self) -> list[str]:
        """输出媒体段、占位连接地址及原序属性，不附加换行符.

        Returns:
            可直接追加到会话描述中的媒体行列表。

        """
        lines = [
            f"m={self.kind} {self.port} {self.protocol} {' '.join(self.formats)}",
            f"c=IN IP4 {_UNSPECIFIED_IPV4}",
        ]
        lines.extend(f"a={attribute}" for attribute in self.attributes)
        return lines


@dataclass
class SdpSession:
    """包含会话级属性和有序媒体段的 SDP 描述."""

    origin: SdpOrigin = field(default_factory=SdpOrigin)
    session_name: str = "-"
    attributes: list[str] = field(default_factory=list[str])
    media: list[SdpMedia] = field(default_factory=list[SdpMedia])

    # ---- 序列化 ----
    def to_string(self) -> str:
        """以 CRLF 分隔每一行，包括最后一行.

        Returns:
            末尾同样包含 CRLF 的完整 SDP 文本。

        """
        lines = [
            "v=0",
            self.origin.to_line(),
            f"s={self.session_name}",
            "t=0 0",
        ]
        lines.extend(f"a={attribute}" for attribute in self.attributes)
        for section in self.media:
            lines += section.to_lines()
        return CRLF.join(lines) + CRLF

    # ---- 解析 ----
    @classmethod
    def parse(cls, text: str) -> SdpSession:
        """解析版本 0 的 SDP，保留会话级和媒体级扩展属性.

        Returns:
            包含至少一个媒体段的会话描述。

        Raises:
            SdpError: 内容为空、结构无效、版本不支持或缺少必要字段。

        """
        session = cls()
        attributes = session.attributes
        saw_version = False
        for key, value in _sdp_fields(text):
            if key == "v":
                saw_version = True
            elif key == "o":
                session.origin = _parse_origin(value)
            elif key == "s":
                session.session_name = value
            elif key == "m":
                section = _parse_media(value)
                session.media.append(section)
                attributes = section.attributes
            elif key == "a":
                attributes.append(value)

        if not saw_version:
            reason = "缺少 v= 行，不是合法 SDP"
            raise SdpError(reason)
        if not session.media:
            reason = "SDP 里没有任何 m= 段"
            raise SdpError(reason)
        return session

    # ---- 查询 ----
    def media_of(self, kind: str) -> SdpMedia | None:
        """返回首个指定类型的媒体段，不存在时返回 None.

        Returns:
            匹配的第一个媒体段；没有匹配项时为 None。

        """
        for section in self.media:
            if section.kind == kind:
                return section
        return None

    @property
    def ice_credentials(self) -> tuple[str, str]:
        """取首个同时提供用户名片段和密码的媒体段，不跨段拼接."""
        for section in self.media:
            if (ufrag := section.ice_ufrag) and (password := section.ice_pwd):
                return ufrag, password
        return ("", "")

    def dtls_parameters(self) -> DtlsSrtpParameters | None:
        """从第一个声明指纹的媒体段读取 DTLS-SRTP 参数.

        Returns:
            同一媒体段的指纹、角色和 ICE 参数；没有指纹时返回 None。

        """
        for section in self.media:
            fingerprint = section.get("fingerprint")
            if not fingerprint:
                continue
            return DtlsSrtpParameters(
                fingerprint=fingerprint,
                setup=section.get("setup") or "actpass",
                ice_ufrag=section.ice_ufrag,
                ice_pwd=section.ice_pwd,
            )
        return None

    def describe(self) -> str:
        """生成不含 ICE 密码的媒体编码摘要.

        Returns:
            各媒体段的编码列表和 ICE 用户名片段。

        """
        parts = [
            f"{section.kind}:{','.join(section.codec_names()) or 'raw'}" for section in self.media
        ]
        ufrag, _pwd = self.ice_credentials
        return f"SDP[{'; '.join(parts)}] ice_ufrag={ufrag or '-'}"


def _sdp_fields(text: str) -> Iterator[tuple[str, str]]:
    if type(text) is not str or not text.strip():
        reason = "SDP 内容为空"
        raise SdpError(reason)
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line[1:2] != "=":
            reason = f"非法 SDP 行: {line!r}"
            raise SdpError(reason)
        key, value = line[0], line[2:]
        if key == "v" and value != "0":
            reason = f"不支持的 SDP 版本: {value}"
            raise SdpError(reason)
        yield key, value


def _parse_origin(value: str) -> SdpOrigin:
    parts = value.split()
    if len(parts) < _ORIGIN_FIELDS:
        reason = f"非法 o= 行: {value!r}"
        raise SdpError(reason)
    return SdpOrigin(
        username=parts[0],
        session_id=parts[1],
        session_version=parts[2],
        net_type=parts[3],
        address_type=parts[4],
        address=parts[5],
    )


def _parse_media(value: str) -> SdpMedia:
    parts = value.split()
    if len(parts) < _MIN_MEDIA_FIELDS:
        reason = f"非法 m= 行: {value!r}"
        raise SdpError(reason)
    try:
        port = int(parts[1]) if parts[1].isdigit() else 9
    except ValueError as exc:
        reason = "非法 SDP 媒体端口"
        raise SdpError(reason) from exc
    return SdpMedia(
        kind=parts[0],
        port=port,
        protocol=parts[2],
        formats=parts[3:],
    )


def _add_dtls(section: SdpMedia, dtls: DtlsSrtpParameters | None) -> None:
    if dtls is not None:
        section.attributes.extend(line.removeprefix("a=") for line in dtls.to_sdp_attributes())


class _OfferIce(TypedDict, total=False):
    ice_ufrag: str
    ice_pwd: str


def _check_ice_match(dtls: DtlsSrtpParameters, ice_ufrag: str, ice_pwd: str) -> None:
    if (ice_ufrag and ice_ufrag != dtls.ice_ufrag) or (ice_pwd and ice_pwd != dtls.ice_pwd):
        message = "不能为同一媒体段提供两组不同的 ICE 参数"
        raise SdpError(message)


def _offer_transport(
    dtls: DtlsSrtpParameters | None,
    *,
    ice_ufrag: str = "",
    ice_pwd: str = "",
) -> list[str]:
    attributes: list[str] = []
    if dtls is not None:
        attributes.extend(line.removeprefix("a=") for line in dtls.to_sdp_attributes())
        if dtls.ice_ufrag:
            _check_ice_match(dtls, ice_ufrag, ice_pwd)
            return attributes
    if any(char in value for value in (ice_ufrag, ice_pwd) for char in "\r\n"):
        message = "ICE 参数不能包含换行符"
        raise SdpError(message)
    attributes.extend((
        f"ice-ufrag:{ice_ufrag or secrets.token_urlsafe(6)}",
        f"ice-pwd:{ice_pwd or secrets.token_urlsafe(18)}",
    ))
    return attributes


def build_offer(
    *,
    video_codecs: dict[str, str] | None = None,
    audio_codecs: dict[str, str] | None = None,
    dtls: DtlsSrtpParameters | None = None,
    candidates: list[Candidate] | None = None,
    address: str = _UNSPECIFIED_IPV4,
    **ice: Unpack[_OfferIce],
) -> SdpSession:
    """构造包含视频和音频的初始提议，未指定 ICE 凭据时生成新值.

    传输参数校验发现 ICE 参数冲突或包含换行符时抛出 SdpError。

    Returns:
        两个媒体段共用 ICE 凭据的 BUNDLE 会话。

    """
    session = SdpSession(origin=SdpOrigin(address=address), attributes=["group:BUNDLE 0 1"])
    video_codecs = video_codecs or {"96": "H264/90000"}
    audio_codecs = audio_codecs or {"111": "opus/48000/2"}
    transport = _offer_transport(dtls, **ice)

    for mid, (kind, codecs) in enumerate((("video", video_codecs), ("audio", audio_codecs))):
        section = SdpMedia(
            kind=kind,
            formats=list(codecs),
            attributes=[
                f"mid:{mid}",
                "rtcp-mux",
                "rtcp-rsize",
                *transport,
                "ice-options:trickle",
            ],
        )
        for payload_type, spec in codecs.items():
            section.attributes.append(f"rtpmap:{payload_type} {spec}")
            if spec.lower().startswith("h264"):
                section.attributes.append(
                    f"fmtp:{payload_type} packetization-mode=1;profile-level-id=42e01f",
                )
        for candidate in candidates or ():
            section.add_candidate(candidate)
        session.media.append(section)

    return session


def build_answer(offer: SdpSession, *, dtls: DtlsSrtpParameters | None = None) -> SdpSession:
    """按提议的媒体段构造应答，不修改对端的属性或格式列表.

    Returns:
        保留媒体标识和载荷类型，并使用本端 DTLS 参数的会话。

    """
    answer = SdpSession(attributes=offer.attributes.copy())
    for section in offer.media:
        mirrored = SdpMedia(
            kind=section.kind,
            port=section.port,
            protocol=section.protocol,
            formats=section.formats.copy(),
            attributes=[f"mid:{section.mid}", "rtcp-mux"],
        )
        parameters = section.fmtp
        for payload_type, spec in section.rtpmap.items():
            mirrored.attributes.append(f"rtpmap:{payload_type} {spec}")
            if payload_type in parameters:
                mirrored.attributes.append(f"fmtp:{payload_type} {parameters[payload_type]}")
        _add_dtls(mirrored, dtls)
        answer.media.append(mirrored)
    return answer


def negotiate_codecs(offer: SdpSession, answer: SdpSession, kind: str = "video") -> list[str]:
    """比较两端首个指定类型媒体段的编码名称，忽略大小写.

    Returns:
        按名称排序、去重并转为大写的共同编码名；任一端缺少该媒体时为空。

    """
    offer_section = offer.media_of(kind)
    answer_section = answer.media_of(kind)
    if offer_section is None or answer_section is None:
        return []

    def names(section: SdpMedia) -> set[str]:
        return {spec.partition("/")[0].upper() for spec in section.rtpmap.values()}

    common = names(offer_section) & names(answer_section)
    return sorted(common)
