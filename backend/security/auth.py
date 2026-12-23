# Copyright (c) 2026 Elink contributors
"""认证：一次性令牌 + 会话密钥派生.

设计取舍：

- 令牌用 HMAC-SHA256 签名而不是 JWT 库——只需要「谁、什么时候过期、有没有
  被改过」，自己实现反而更可控（无外部依赖、无算法混淆风险）；
- 校验用 ``hmac.compare_digest``，避免时序侧信道；
- 会话密钥用 HKDF 从握手材料派生，且**每个会话一份**，不复用长期密钥。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeGuard

from backend.errors.base import ElinkError, ErrorCode

if TYPE_CHECKING:
    from collections.abc import Mapping


class AuthError(ElinkError):
    """认证材料缺失、无效或已过期."""

    code = ErrorCode.PERMISSION


def _timestamp(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        reason = "令牌时间字段类型错误"
        raise AuthError(reason)
    stamp = float(value)
    if not math.isfinite(stamp):
        reason = "令牌时间字段无效"
        raise AuthError(reason)
    return stamp


def _sequence(value: object) -> TypeGuard[list[object] | tuple[object, ...]]:
    return isinstance(value, (list, tuple))


def _role_list(value: object) -> TypeGuard[list[str] | tuple[str, ...]]:
    return _sequence(value) and all(isinstance(role, str) for role in value)


def _claim_fields(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


@dataclass(frozen=True)
class TokenClaims:
    """经签名的身份、有效期和可选房间范围."""

    subject: str
    expires_at: float
    issued_at: float
    session_id: str = ""
    roles: tuple[str, ...] = ()

    @property
    def expired(self) -> bool:
        """令牌是否已到期."""
        return time.time() >= self.expires_at

    def to_dict(self) -> dict[str, object]:
        """转换为签名载荷，保留原字段顺序.

        Returns:
            使用协议字段名的声明字典，角色表示为列表。

        """
        return {
            "sub": self.subject,
            "exp": self.expires_at,
            "iat": self.issued_at,
            "sid": self.session_id,
            "roles": list(self.roles),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> TokenClaims:
        """校验已验签的身份、房间、角色及时间字段.

        Returns:
            保留原时间戳且角色不可变的身份声明。

        Raises:
            AuthError: 声明的身份或角色字段无效。

        """
        subject = data.get("sub")
        session_id = data.get("sid", "")
        roles = data.get("roles", ())
        if not isinstance(subject, str) or not isinstance(session_id, str) or not _role_list(roles):
            reason = "令牌身份字段无效"
            raise AuthError(reason)
        return cls(
            subject=subject,
            expires_at=_timestamp(data.get("exp")),
            issued_at=_timestamp(data.get("iat")),
            session_id=session_id,
            roles=tuple(roles),
        )


class TokenSigner:
    """HMAC-SHA256 令牌签发与校验."""

    def __init__(self, secret: bytes | str, ttl_s: float = 3600) -> None:
        """设置签名密钥和默认有效期（秒）.

        Raises:
            AuthError: 密钥为空。

        """
        self._secret = secret.encode("utf-8") if isinstance(secret, str) else secret
        if not self._secret:
            reason = "认证密钥不能为空"
            raise AuthError(reason)
        self.ttl_s = ttl_s

    def issue(
        self,
        subject: str,
        *,
        session_id: str = "",
        roles: tuple[str, ...] = (),
    ) -> str:
        """签发可选限定房间的令牌.

        Returns:
            由句点分隔的载荷和签名。

        """
        now = time.time()
        claims = TokenClaims(
            subject=subject,
            issued_at=now,
            expires_at=now + self.ttl_s,
            session_id=session_id,
            roles=roles,
        )
        payload = _b64encode(json.dumps(claims.to_dict(), separators=(",", ":")).encode())
        signature = self._sign(payload)
        return f"{payload}.{signature}"

    def verify(self, token: str) -> TokenClaims:
        """先验签，再读取声明并检查有效期.

        Returns:
            签名匹配且未过期的声明。

        Raises:
            AuthError: 令牌格式、签名、声明或有效期无效。

        """
        payload, _, signature = token.partition(".")
        if not payload or not signature or not token.isascii():
            reason = "令牌格式错误"
            raise AuthError(reason)
        if not hmac.compare_digest(self._sign(payload), signature):
            reason = "令牌签名不匹配"
            raise AuthError(reason)

        try:
            data: object = json.loads(_b64decode(payload))
            if not _claim_fields(data):
                reason = "令牌载荷必须是对象"
                raise AuthError(reason)
            claims = TokenClaims.from_dict(data)
        except (ValueError, OverflowError, RecursionError) as exc:
            reason = "令牌载荷无法解析"
            raise AuthError(reason) from exc
        if claims.expired:
            reason = "令牌已过期"
            raise AuthError(reason, detail=f"exp={claims.expires_at:.0f}")
        return claims

    def _sign(self, payload: str) -> str:
        digest = hmac.new(self._secret, payload.encode(), hashlib.sha256).digest()
        return _b64encode(digest)


class SessionKeyDeriver:
    """从握手材料派生会话密钥（HKDF-SHA256）."""

    def __init__(self, shared_secret: bytes) -> None:
        """保留握手双方协商的共享材料."""
        self._secret = shared_secret

    def derive(self, session_id: str, length: int = 32, salt: bytes = b"") -> bytes:
        """将会话标识绑定到派生结果.

        Returns:
            绑定本次会话的指定长度字节串。

        """
        info = f"elink-session:{session_id}".encode()
        salt = salt or bytes(32)
        prk = hmac.new(salt, self._secret, hashlib.sha256).digest()
        output = b""
        block = b""
        counter = 1
        while len(output) < length:
            block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
            output += block
            counter += 1
        return output[:length]


class Authenticator:
    """信令与控制通道共用的令牌校验入口."""

    def __init__(self, signer: TokenSigner, *, allow_anonymous: bool = False) -> None:
        """默认拒绝匿名身份."""
        self.signer = signer
        self.allow_anonymous = allow_anonymous

    def authenticate(self, token: str | None) -> TokenClaims:
        """依据当前策略校验身份.

        Returns:
            校验通过的身份，或策略明确允许的临时匿名身份。

        Raises:
            AuthError: 禁止匿名访问且未提供令牌。

        """
        if not token:
            if self.allow_anonymous:
                return TokenClaims(
                    subject="anonymous",
                    issued_at=time.time(),
                    expires_at=time.time() + 60,
                )
            reason = "缺少认证令牌"
            raise AuthError(reason)
        return self.signer.verify(token)


def generate_secret(length: int = 32) -> bytes:
    """为新部署生成随机密钥材料.

    Returns:
        指定长度的随机字节串。

    """
    return os.urandom(length)


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)
