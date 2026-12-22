"""TLS identities and live transport verification. No per-peer pairing database."""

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
from PySide6.QtCore import QIODevice, QProcess, QSaveFile, QTimer, Signal
from PySide6.QtNetwork import QNetworkInterface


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


class DesktopIdentity:
    def __init__(self, root: Path):
        self.directory = root / "config" / "desktop-access"
        managed = os.environ.get("ELINK_TLS_DIR")
        self.managed = Path(managed) if managed is not None else None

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
            raise OSError("无法保存本机身份")
        if output.write(data) != len(data) or not output.commit():
            raise OSError("无法保存本机身份")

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


def same_owner(status: dict, local: str, remote: str) -> bool:
    """Match both socket ends to direct, active user nodes in the local daemon's map."""
    try:
        return _match_nodes(status, local, remote)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False


def _match_nodes(status: dict, local: str, remote: str) -> bool:
    if status.get("BackendState") != "Running" or status.get("TUN") is not True or local == remote:
        return False
    me = status["Self"]
    owner = me["UserID"]
    if type(owner) is not int or owner <= 0 or status["User"][str(owner)]["ID"] != owner:
        return False
    peers = [p for p in status["Peer"].values() if remote in p.get("TailscaleIPs", ())]
    if len(peers) != 1 or not me.get("ID") or not peers[0].get("ID") or peers[0]["ID"] == me["ID"]:
        return False
    for node, address in ((me, local), (peers[0], remote)):
        if (
            type(node.get("UserID")) is not int
            or node.get("UserID") != owner
            or not isinstance(node.get("TailscaleIPs"), list)
            or not isinstance(node.get("AllowedIPs"), list)
            or node.get("Online") is not True
            or node.get("InNetworkMap") is not True
            or node.get("Tags")
            or node.get("ShareeNode")
            or node.get("Expired")
            or address not in node["TailscaleIPs"]
            or address + "/32" not in node["AllowedIPs"]
        ):
            return False
        if node.get("KeyExpiry") and datetime.fromisoformat(node["KeyExpiry"]) <= datetime.now(
            timezone.utc
        ):
            return False
    return True


class OwnerCheck(QProcess):
    """One local daemon query per socket. Never pass peer-supplied text to the CLI."""

    checked = Signal(bool)

    def __init__(self, socket):
        super().__init__(socket)
        self.local = socket.localAddress().toString()
        self.remote = socket.peerAddress().toString()
        self.finished.connect(self._finished)
        self.errorOccurred.connect(lambda _: self._finish(False))
        self._done = False

    def verify(self) -> None:
        if not any(
            interface.humanReadableName().lower() in ("tailscale", "tailscale0")
            and any(entry.ip().toString() == self.local for entry in interface.addressEntries())
            for interface in QNetworkInterface.allInterfaces()
        ):
            self._finish(False)
            return
        cli = (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale/tailscale.exe"
            if sys.platform == "win32"
            else Path("/usr/bin/tailscale")
        )
        if not cli.is_file():
            self._finish(False)
            return
        self.start(str(cli), ["status", "--json"])
        QTimer.singleShot(4000, self, lambda: self._finish(False))

    def _finished(self, code, status):
        ok = False
        if code == 0 and status == QProcess.ExitStatus.NormalExit:
            try:
                ok = same_owner(
                    json.loads(bytes(self.readAllStandardOutput())), self.local, self.remote
                )
            except (ValueError, RecursionError):
                pass
        self._finish(ok)

    def _finish(self, ok: bool) -> None:
        if self._done:
            return
        self._done = True
        if self.state() != QProcess.ProcessState.NotRunning:
            self.kill()
        self.checked.emit(ok)
        self.deleteLater()


def _scopes(cert: x509.Certificate) -> set[str]:
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        return set(names.get_values_for_type(x509.UniformResourceIdentifier))
    except x509.ExtensionNotFound:
        return set()


class DesktopTLS:
    """Run mutual TLS over the existing non-blocking Qt socket, before v1 frames."""

    def __init__(self, store: DesktopIdentity, server: bool, target: str = ""):
        self.server = server
        self.target = target
        self.managed = store.managed is not None
        self.mode = ""
        context = SSL.Context(SSL.TLS_METHOD)
        context.set_min_proto_version(SSL.TLS1_3_VERSION)
        flags = SSL.VERIFY_PEER | SSL.VERIFY_FAIL_IF_NO_PEER_CERT
        if store.managed is not None:
            # Explicitly managed deployments never fall back to a network identity.
            directory = store.managed
            if not directory.is_absolute():
                raise ValueError("需要绝对路径")
            keyfile = directory / "key.pem"
            if sys.platform != "win32":
                info = keyfile.lstat()
                if keyfile.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise OSError("受管私钥文件权限不安全")
            context.load_verify_locations(str(directory / "ca.pem"))
            context.use_certificate_chain_file(str(directory / "cert.pem"))
            context.use_privatekey(
                serialization.load_pem_private_key(keyfile.read_bytes(), password=None)
            )
            context.set_verify(flags)
        else:
            key, cert = store.identity()
            context.use_certificate(cert)
            context.use_privatekey(key)
            # Self-signed certificates prove possession only. The socket owner must
            # also be verified independently before any session data is consumed.
            context.set_verify(
                flags, lambda _, leaf, error, depth, ok: depth == 0 and (ok or error == 18)
            )
        context.check_privatekey()
        self.conn = SSL.Connection(context, None)
        if server:
            self.conn.set_accept_state()
        else:
            self.conn.set_connect_state()
        self.established = False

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
            if not self.established:
                self.conn.do_handshake()
                if self.managed:
                    scopes = _scopes(self.conn.get_peer_certificate(as_cryptography=True))
                    if not self.server:
                        if not self.target or "urn:elink:host:" + self.target not in scopes:
                            raise ValueError("被控端身份与目标设备不匹配")
                        scopes = _scopes(self.conn.get_certificate(as_cryptography=True))
                    if "urn:elink:view" in scopes:
                        self.mode = "view"
                    elif "urn:elink:control" in scopes:
                        self.mode = "control"
                    else:
                        raise ValueError("主控端证书不含桌面访问权限")
                self.established = True
            while True:
                plain.extend(self.conn.recv(65536))
        except SSL.WantReadError:
            self.flush(socket)
        return plain

    def send(self, socket, data):
        self.conn.sendall(data)
        self.flush(socket)
