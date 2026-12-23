# Copyright (c) 2026 Elink contributors
"""TLS 上下文与证书指纹.

信令通道用 TLS（长连接、双向认证），媒体走 DTLS-SRTP（见 ``dtls_srtp.py``）。
两者共用这里的「证书指纹」概念：SDP 里交换的是证书 DER 的 SHA-256 指纹，
而不是证书链本身——指纹足够短、可以内联到 SDP，且能绑定到具体连接。
"""

from __future__ import annotations

import hashlib
import hmac
import ssl
from dataclasses import dataclass
from pathlib import Path

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger

logger = get_logger(__name__)


class TlsError(ElinkError):
    """TLS identity, certificate or protocol configuration is invalid."""

    code = ErrorCode.PERMISSION


@dataclass
class TlsConfig:
    """TLS 配置。服务端必须给证书与私钥；客户端可只信指定 CA."""

    cert_file: str | None = None
    key_file: str | None = None
    ca_file: str | None = None
    verify_peer: bool = True
    min_version: str = "TLSv1_2"

    def validate(self, *, as_server: bool) -> None:
        """Check certificate paths before constructing a TLS context."""
        if as_server:
            self.server_chain()
            return
        self._check_files()

    def server_chain(self) -> tuple[str, str]:
        """Require the two files used to authenticate the server.

        Returns:
            Certificate and private key paths.

        Raises:
            TlsError: Either path is missing.

        """
        if not self.cert_file or not self.key_file:
            message = "服务端 TLS 需要 cert_file 与 key_file"
            raise TlsError(message)
        self._check_files()
        return self.cert_file, self.key_file

    def _check_files(self) -> None:
        for path in (self.cert_file, self.key_file, self.ca_file):
            if path and not Path(path).is_file():
                message = f"证书文件不存在: {path}"
                raise TlsError(message)


def certificate_fingerprint(cert_der: bytes) -> str:
    """``sha-256 AB:CD:...`` 形式（SDP ``a=fingerprint`` 的格式）.

    Returns:
        指纹算法名和以冒号分隔的大写十六进制摘要。

    """
    return "sha-256 " + hashlib.sha256(cert_der).digest().hex(":").upper()


_DIGEST_SIZES = {"sha-256": 32, "sha-1": 20}


def _fingerprint(value: str) -> tuple[str, bytes]:
    algorithm, _, encoded = value.strip().partition(" ")
    algorithm = algorithm.lower()
    size = _DIGEST_SIZES.get(algorithm)
    if size is None:
        reason = "不支持的指纹格式"
        raise TlsError(reason)
    encoded = encoded.strip()
    try:
        digest = bytes.fromhex(encoded.replace(":", ""))
    except ValueError as exc:
        reason = "指纹不是合法十六进制"
        raise TlsError(reason) from exc
    expected = digest.hex(":") if ":" in encoded else digest.hex()
    if len(digest) != size or encoded.lower() != expected:
        reason = "证书指纹长度或分隔符无效"
        raise TlsError(reason)
    return algorithm, digest


def parse_fingerprint(value: str) -> bytes:
    """Return the full digest represented by a supported SDP fingerprint.

    Returns:
        Digest bytes without the SDP algorithm name or separators.

    """
    return _fingerprint(value)[1]


def verify_fingerprint(cert_der: bytes, expected: str) -> bool:
    """Compare the certificate against the digest in the peer's SDP.

    Returns:
        Whether the full digest matches the announced fingerprint.

    """
    algorithm, expected_bytes = _fingerprint(expected)
    if algorithm == "sha-256":
        actual = hashlib.sha256(cert_der).digest()
    else:
        # Legacy SDP fingerprint compatibility only, not for signatures.
        actual = hashlib.sha1(cert_der, usedforsecurity=False).digest()
    return hmac.compare_digest(actual, expected_bytes)


def create_server_context(config: TlsConfig) -> ssl.SSLContext:
    """Return a server context requiring the configured local identity.

    Returns:
        A server-side TLS context with the local certificate and key loaded.

    """
    cert, key = config.server_chain()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = _min_version(config.min_version)
    context.load_cert_chain(cert, key)
    if config.ca_file:
        context.load_verify_locations(config.ca_file)
        context.verify_mode = ssl.CERT_REQUIRED
    logger.info("TLS 服务端上下文就绪（%s）", config.min_version)
    return context


def create_client_context(config: TlsConfig) -> ssl.SSLContext:
    """Return a client context using the configured trust policy.

    Returns:
        A client-side TLS context configured for the selected trust source.

    """
    config.validate(as_server=False)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = _min_version(config.min_version)
    if config.ca_file:
        context.load_verify_locations(config.ca_file)
    elif config.verify_peer:
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    if config.cert_file and config.key_file:
        context.load_cert_chain(config.cert_file, config.key_file)
    if not config.verify_peer:
        # 只在开发/自签场景放行，且必须显式配置
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        logger.warning("TLS 客户端已关闭对端校验（仅限调试）")
    return context


def _min_version(name: str) -> ssl.TLSVersion:
    mapping = {
        "TLSv1_2": ssl.TLSVersion.TLSv1_2,
        "TLSv1_3": ssl.TLSVersion.TLSv1_3,
    }
    try:
        return mapping[name]
    except KeyError as exc:
        reason = f"不支持的 TLS 版本: {name}"
        raise TlsError(reason) from exc
