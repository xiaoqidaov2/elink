"""Local permissions bound to a TLS identity, never a discovery address."""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from OpenSSL import SSL
from PySide6.QtCore import QIODevice, QSaveFile


def _protect(data: bytes, *, read=False) -> bytes:
    if sys.platform != "win32":
        return data

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    source = Blob(len(data), ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p))
    out = Blob()
    api = ctypes.windll.crypt32
    fn = api.CryptUnprotectData if read else api.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(out)):
        raise OSError("无法使用本机用户凭据")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))


class AccessStore:
    def __init__(self, root: Path):
        self.directory = root / "config" / "desktop-access"
        self.file = self.directory / "permissions"

    def _write(self, path, data):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if sys.platform != "win32":
            info = self.directory.lstat()
            if self.directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError("本机身份目录不是用户私有目录")
            # Keep the file private across the rename, including with a permissive umask.
            with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as output:
                temporary = Path(output.name)
                try:
                    output.write(data)
                    output.flush()
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
            return
        data = _protect(data)
        output = QSaveFile(str(path))
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError("无法保存本机访问配置")
        if output.write(data) != len(data) or not output.commit():
            raise OSError("无法保存本机访问配置")

    def identity(self):
        path = self.directory / "identity"
        if path.exists():
            if sys.platform != "win32" and any(
                p.is_symlink() or p.stat().st_uid != os.getuid() or p.stat().st_mode & 0o077
                for p in (self.directory, path)
            ):
                raise OSError("本机身份文件权限不安全")
            pem = _protect(path.read_bytes(), read=True)
            return (
                serialization.load_pem_private_key(pem, password=None),
                x509.load_pem_x509_certificate(pem),
            )
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Elink desktop")])
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=3650))
            .sign(key, hashes.SHA256())
        )
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self._write(path, pem + cert.public_bytes(serialization.Encoding.PEM))
        return key, cert

    def fingerprint(self) -> str:
        """Public identity for provisioning an isolated test pair or managed device."""
        _, cert = self.identity()
        return cert.fingerprint(hashes.SHA256()).hex()

    def _records(self):
        if not self.file.exists():
            return {"incoming": {}, "outgoing": {}}
        data = json.loads(_protect(self.file.read_bytes(), read=True))
        if not isinstance(data, dict) or not all(
            isinstance(data.get(k), dict) for k in ("incoming", "outgoing")
        ):
            raise ValueError("本机授权记录无效")
        return data

    def lookup(self, role, peer):
        return self._records()["incoming" if role == "host" else "outgoing"].get(peer)

    def verified_mode(self, role: str, peer: str, fingerprint: str) -> str:
        """Read the local grant for this direction. A handshake cannot create one."""
        side = "主控端" if role == "host" else "被控端"
        try:
            grant = self.lookup(role, peer)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{side}身份记录不可用") from exc
        if not isinstance(grant, dict) or grant.get("mode") not in ("view", "control"):
            raise ValueError(f"{side}身份未获授权")
        if not fingerprint or grant.get("fingerprint") != fingerprint:
            raise ValueError(f"{side}身份已变化，已停止连接")
        return grant["mode"]

    def remember(self, role: str, peer: str, fingerprint: str, control: bool) -> None:
        """Provision an owner-supplied peer pin, never called by session messages."""
        records = self._records()
        records["incoming" if role == "host" else "outgoing"][peer] = {
            "fingerprint": fingerprint,
            "mode": "control" if control else "view",
        }
        self._write(self.file, json.dumps(records).encode())

    def clear(self):
        self.file.unlink(missing_ok=True)


class DesktopTLS:
    """Run mutual TLS over the existing non-blocking Qt socket, before v1 frames."""

    def __init__(self, store, server):
        key, cert = store.identity()
        context = SSL.Context(SSL.TLS_METHOD)
        context.set_min_proto_version(SSL.TLS1_3_VERSION)
        context.use_certificate(cert)
        context.use_privatekey(key)
        context.check_privatekey()
        # The handshake proves key possession; both peers must also match a local pin.
        context.set_verify(
            SSL.VERIFY_PEER | SSL.VERIFY_FAIL_IF_NO_PEER_CERT,
            lambda _, leaf, error, depth, ok: depth == 0 and (ok or error == 18),
        )
        self.conn = SSL.Connection(context, None)
        if server:
            self.conn.set_accept_state()
        else:
            self.conn.set_connect_state()
        self.fingerprint = ""

    def flush(self, socket):
        while True:
            try:
                socket.write(self.conn.bio_read(65536))
            except SSL.WantReadError:
                return

    def receive(self, socket, data):
        if data:
            self.conn.bio_write(data)
        plain = bytearray()
        try:
            if not self.fingerprint:
                self.conn.do_handshake()
                cert = self.conn.get_peer_certificate(as_cryptography=True)
                self.fingerprint = cert.fingerprint(hashes.SHA256()).hex()
            while True:
                plain.extend(self.conn.recv(65536))
        except SSL.WantReadError:
            self.flush(socket)
        return plain

    def send(self, socket, data):
        self.conn.sendall(data)
        self.flush(socket)
