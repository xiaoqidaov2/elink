# Copyright (c) 2026 Elink contributors
"""Validate SDP identities and DTLS roles; aiortc owns SRTP keys and packet protection."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.errors.base import ElinkError, ErrorCode
from backend.security.tls import TlsError, parse_fingerprint

SRTP_SUITES = frozenset({
    "SRTP_AES128_CM_HMAC_SHA1_80",
    "SRTP_AES128_CM_HMAC_SHA1_32",
    "SRTP_AEAD_AES_128_GCM",
    "SRTP_AEAD_AES_256_GCM",
})
DTLS_ROLES = frozenset({"active", "passive", "actpass"})


class SrtpError(ElinkError):
    """Invalid identity, role or protection suite in a DTLS offer."""

    code = ErrorCode.PERMISSION


@dataclass
class DtlsSrtpParameters:
    """SDP 中与 DTLS-SRTP 相关的字段."""

    fingerprint: str
    setup: str = "actpass"
    suite: str = "SRTP_AES128_CM_HMAC_SHA1_80"
    ice_ufrag: str = ""
    ice_pwd: str = field(default="", repr=False)

    def validate(self) -> None:
        """Validate the advertised identity, role and optional ICE fields.

        Raises:
            SrtpError: An attribute is malformed or unsupported.

        """
        try:
            parse_fingerprint(self.fingerprint)
        except TlsError as exc:
            reason = "非法指纹"
            raise SrtpError(reason) from exc
        if self.setup not in DTLS_ROLES:
            reason = f"非法 setup 角色: {self.setup}"
            raise SrtpError(reason)
        if self.suite not in SRTP_SUITES:
            reason = f"不支持的 SRTP 套件: {self.suite}"
            raise SrtpError(reason)
        if bool(self.ice_ufrag) != bool(self.ice_pwd) or any(
            "\r" in text or "\n" in text
            for text in (self.fingerprint, self.ice_ufrag, self.ice_pwd)
        ):
            reason = "SDP 字段不完整或包含换行符"
            raise SrtpError(reason)

    def to_sdp_attributes(self) -> list[str]:
        """Return DTLS attributes without advertising an unrelated inline SDES key.

        Returns:
            Fingerprint and setup lines, followed by ICE credentials when present.

        """
        self.validate()
        attributes = [f"a=fingerprint:{self.fingerprint}", f"a=setup:{self.setup}"]
        if self.ice_ufrag:
            attributes.extend((f"a=ice-ufrag:{self.ice_ufrag}", f"a=ice-pwd:{self.ice_pwd}"))
        return attributes

    @property
    def opposite_role(self) -> str:
        """对端应答时应使用的 setup 角色."""
        return {"actpass": "active", "active": "passive", "passive": "active"}[self.setup]
