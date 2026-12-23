# Copyright (c) 2026 Elink contributors
"""端到端加密（E2EE）.

与 DTLS-SRTP 的区别：DTLS-SRTP 只保护「链路」，中间服务器（SFU/中继）能看到
明文；E2EE 保护的是「内容」，只有两端能解。

实现走 AES-GCM（自带完整性校验，不需要额外的 HMAC）：

- nonce = 4 字节固定前缀 + 8 字节单调计数器，**绝不复用**（GCM 复用 nonce
  会直接泄露明文与密钥，这是硬性约束）；
- AAD 绑定流标识与序号，防止把 A 流的包重放到 B 流；
- 需要 ``cryptography`` 包；没有时明确报错，不做「假装加密」的降级。

密钥轮换：按 ``max_frames_per_key`` 或显式调用触发，保留最近两个旧版本，
供迟到包解密使用。
"""

from __future__ import annotations

import os
import struct
import time
from dataclasses import dataclass
from threading import RLock
from typing import TYPE_CHECKING, Self

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = get_logger(__name__)
_HEADER = struct.Struct("!HI")
_COUNTER_LIMIT = 1 << 32
_MAX_KEY_ID = (1 << 16) - 1
_PREFIX_SIZE = 4
_RECENT_KEYS = 2
_KEY_SIZES = frozenset({16, 24, 32})


def _load_backend() -> tuple[type[AESGCM], type[InvalidTag]] | None:
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        return None
    return AESGCM, InvalidTag


_BACKEND = _load_backend()


class E2eeError(ElinkError):
    """Frame encryption, authentication or key selection failed."""

    code = ErrorCode.PERMISSION


@dataclass
class EncryptedPayload:
    """加密后的载荷（可直接塞进 RTP / 控制消息）."""

    ciphertext: bytes
    key_id: int
    counter: int

    def pack(self) -> bytes:
        """Prefix the authenticated frame with its key and sequence number.

        Returns:
            The binary header followed by the authenticated ciphertext.

        """
        return _HEADER.pack(self.key_id, self.counter) + self.ciphertext

    @classmethod
    def unpack(cls, data: bytes) -> Self:
        """Decode the wire header without copying the prefix.

        Returns:
            An encrypted frame ready for authentication.

        Raises:
            E2eeError: The header is incomplete.

        """
        if len(data) < _HEADER.size:
            reason = "加密载荷长度不足"
            raise E2eeError(reason)
        key_id, counter = _HEADER.unpack_from(data)
        return cls(ciphertext=data[_HEADER.size :], key_id=key_id, counter=counter)


class FrameCipher:
    """单向的帧加解密（每个方向一个实例）."""

    def __init__(
        self,
        key: bytes,
        *,
        stream_id: int = 0,
        nonce_prefix: bytes = b"",
        max_frames_per_key: int = 1_000_000,
    ) -> None:
        """Bind a single stream to an authenticated encryption context.

        Raises:
            E2eeError: The backend, stream ID, key, nonce prefix or frame limit is invalid.

        """
        if _BACKEND is None:
            reason = "E2EE 需要 cryptography 包（pip install cryptography）"
            raise E2eeError(reason)
        if type(stream_id) is not int or not 0 <= stream_id < _COUNTER_LIMIT:
            reason = "流编号超出协议范围"
            raise E2eeError(reason)
        if type(max_frames_per_key) is not int or not 1 <= max_frames_per_key <= _COUNTER_LIMIT:
            reason = "密钥帧数限制超出协议范围"
            raise E2eeError(reason)
        if len(key) not in _KEY_SIZES:
            reason = f"非法密钥长度: {len(key)}"
            raise E2eeError(reason)
        self._prefix = nonce_prefix or bytes(_PREFIX_SIZE)
        if len(self._prefix) != _PREFIX_SIZE:
            reason = "nonce 前缀必须是 4 字节"
            raise E2eeError(reason)
        self._lock = RLock()
        self._factory, self._invalid_tag = _BACKEND
        self._aead = self._factory(key)
        self.key: bytes = key
        self.key_id = 0
        self.stream_id = stream_id
        self._counter = 0
        self._rotate_after = max_frames_per_key
        self._created_at = time.monotonic()
        self._recent_keys: dict[int, AESGCM] = {}

    @property
    def counter(self) -> int:
        """Number of frames reserved using the current key."""
        return self._counter

    def _aad(self, key_id: int, counter: int) -> bytes:
        return struct.pack("!IIIQ", self.stream_id, key_id, 0, counter)

    def encrypt(self, plaintext: bytes) -> EncryptedPayload:
        """Reserve a counter and the associated key together before encrypting.

        Returns:
            The sealed frame with the key ID and counter used for authentication.

        """
        with self._lock:
            if self._counter >= self._rotate_after:
                self.rotate()
            aead, key_id, counter = self._aead, self.key_id, self._counter
            self._counter += 1
        nonce = self._prefix + struct.pack("!Q", counter)
        ciphertext = aead.encrypt(nonce, plaintext, self._aad(key_id, counter))
        return EncryptedPayload(ciphertext=ciphertext, key_id=key_id, counter=counter)

    def decrypt(self, payload: EncryptedPayload) -> bytes:
        """Authenticate a current or recently rotated frame.

        Returns:
            The original frame contents.

        Raises:
            E2eeError: The header, key version or authentication tag is invalid.

        """
        if not 0 <= payload.counter < _COUNTER_LIMIT:
            reason = "帧编号超出协议范围"
            raise E2eeError(reason)
        with self._lock:
            aead = (
                self._aead
                if payload.key_id == self.key_id
                else self._recent_keys.get(payload.key_id)
            )
        if aead is None:
            reason = f"未知的密钥版本: {payload.key_id}"
            raise E2eeError(reason)
        nonce = self._prefix + struct.pack("!Q", payload.counter)
        try:
            return aead.decrypt(
                nonce,
                payload.ciphertext,
                self._aad(payload.key_id, payload.counter),
            )
        except self._invalid_tag as exc:
            reason = "E2EE 解密失败（密钥不匹配或数据被篡改）"
            raise E2eeError(reason) from exc

    def rotate(self, new_key: bytes | None = None) -> int:
        """Install the new context only after key validation succeeds.

        Returns:
            The new wire key ID.

        Raises:
            E2eeError: The requested key is invalid or already in use.

        """
        key = os.urandom(32) if new_key is None else new_key
        with self._lock:
            if len(key) not in _KEY_SIZES or key == self.key:
                reason = "新密钥长度无效或与当前密钥相同"
                raise E2eeError(reason)
            replacement = self._factory(key)
            self._recent_keys[self.key_id] = self._aead
            if len(self._recent_keys) > _RECENT_KEYS:
                del self._recent_keys[next(iter(self._recent_keys))]
            key_id = (self.key_id + 1) & _MAX_KEY_ID
            self.key, self._aead, self.key_id = key, replacement, key_id
            self._counter = 0
            self._created_at = time.monotonic()
        logger.info("E2EE 密钥轮换: id=%d", key_id)
        return key_id

    def stats(self) -> dict[str, float]:
        """Return counters for a single key version without exposing the key.

        Returns:
            The key ID, frame counter and age in seconds from one snapshot.

        """
        with self._lock:
            return {
                "key_id": float(self.key_id),
                "counter": float(self._counter),
                "age_s": time.monotonic() - self._created_at,
            }


def available() -> bool:
    """Report whether the optional authenticated encryption backend loaded.

    Returns:
        True if encrypted frames can be authenticated and decrypted.

    """
    return _BACKEND is not None
