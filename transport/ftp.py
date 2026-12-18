"""Destino: FTP e FTPS (explícito ou implícito), usando ftplib (biblioteca padrão).

Segurança:
- FTPS valida o certificado do servidor por padrão (verify_cert=True).
  Desligar a validação (certificado autoassinado) gera aviso no log.
- No FTPS os dados também são criptografados (PROT P).
- FTP sem criptografia envia a senha em texto aberto pela rede: o menu avisa
  o usuário e recomenda FTPS ou SFTP.
"""

from __future__ import annotations

import ftplib
import posixpath
import socket
import ssl
from datetime import datetime, timezone
from typing import List, Optional

from .base import AuthError, ConnectError, RemoteEntry, RemoteStat, Transport, TransportError, clean_remote_path

TIMEOUT = 30


class _ReuseSessionMixin:
    """Reaproveita a sessão TLS no canal de dados (exigido por vsftpd, FileZilla Server etc.)."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


class _ExplicitFTPS(_ReuseSessionMixin, ftplib.FTP_TLS):
    pass


class _ImplicitFTPS(_ReuseSessionMixin, ftplib.FTP_TLS):
    """FTPS implícito: o TLS começa logo na conexão (normalmente porta 990)."""

    def __init__(self, *args, **kwargs):
        self._sock = None
        super().__init__(*args, **kwargs)

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value


def _parse_mdtm(reply: str) -> Optional[float]:
    # Resposta: "213 20261214220000" ou "213 20261214220000.123" (sempre UTC)
    try:
        value = reply.split()[1].split(".")[0]
        dt = datetime.strptime(value, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (IndexError, ValueError):
        return None


class FtpTransport(Transport):
    def __init__(self, host: str, port: int, username: str, password: str, base_path: str,
                 tls: bool = False, implicit: bool = False, verify_cert: bool = True):
        self.host = host
        self.tls = tls
        self.implicit = tls and implicit
        self.port = port or (990 if self.implicit else 21)
        self.username = username
        self._password = password
        self.base = base_path or ""
        self.verify_cert = verify_cert
        self.name = "ftps" if tls else "ftp"
        self._ftp: Optional[ftplib.FTP] = None

    # -- conexão ----------------------------------------------------------- #
    def _context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if not self.verify_cert:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def connect(self) -> None:
        if not self.tls:
            ftp: ftplib.FTP = ftplib.FTP(timeout=TIMEOUT)
        elif self.implicit:
            ftp = _ImplicitFTPS(context=self._context(), timeout=TIMEOUT)
        else:
            ftp = _ExplicitFTPS(context=self._context(), timeout=TIMEOUT)
        ftp.encoding = "utf-8"
        try:
            ftp.connect(self.host, self.port, timeout=TIMEOUT)
            ftp.login(self.username, self._password)
            if self.tls:
                ftp.prot_p()
            ftp.set_pasv(True)
            ftp.voidcmd("TYPE I")
        except ssl.SSLCertVerificationError as exc:
            self._quiet_close(ftp)
            raise ConnectError(
                f"o certificado de {self.host} não é confiável ({exc.verify_message}). "
                "Se for um certificado autoassinado, desative a validação na tarefa.") from None
        except ftplib.error_perm as exc:
            self._quiet_close(ftp)
            if str(exc).startswith("530"):
                raise AuthError(f"usuário ou senha recusados por {self.host}") from None
            raise ConnectError(f"o servidor {self.host} recusou a conexão: {exc}") from None
        except (OSError, EOFError, ftplib.Error) as exc:
            self._quiet_close(ftp)
            raise ConnectError(f"não foi possível conectar a {self.host}:{self.port} ({exc.__class__.__name__}: {exc})") from None
        self._ftp = ftp

    @staticmethod
    def _quiet_close(ftp: ftplib.FTP) -> None:
        try:
            ftp.close()
        except Exception:
            pass

    def close(self) -> None:
        if self._ftp is not None:
            try:
                self._ftp.quit()
            except Exception:
                self._quiet_close(self._ftp)
        self._ftp = None

    # -- utilitários ------------------------------------------------------- #
    @property
    def ftp(self) -> ftplib.FTP:
        if self._ftp is None:
            raise TransportError("FTP não conectado")
        return self._ftp

    def _full(self, remote_path: str) -> str:
        rel = clean_remote_path(remote_path)
        if not self.base:
            return rel or "."
        return posixpath.join(self.base, rel) if rel else self.base

    @staticmethod
    def _wrap(action: str, exc: Exception) -> TransportError:
        return TransportError(f"{action}: {exc}")

    _ERRORS = (ftplib.Error, OSError, EOFError, socket.timeout)

    # -- operações --------------------------------------------------------- #
    def makedirs(self, path: str) -> None:
        full = self._full(path)
        current = "/" if full.startswith("/") else ""
        for part in [p for p in full.split("/") if p and p != "."]:
            current = posixpath.join(current, part) if current else part
            try:
                self.ftp.mkd(current)
            except ftplib.error_perm:
                pass  # já existe (ou sem permissão; o envio vai falhar e ser registrado)
            except self._ERRORS as exc:
                raise self._wrap(f"falha ao criar a pasta {current}", exc) from None

    def upload(self, local_path: str, remote_path: str, mtime: Optional[float] = None) -> None:
        dest = self._full(remote_path)
        tmp = posixpath.join(posixpath.dirname(dest), f".{posixpath.basename(dest)}.tick-tmp")
        try:
            with open(local_path, "rb") as fh:
                self.ftp.storbinary(f"STOR {tmp}", self._counting(fh), blocksize=1024 * 256)
            try:
                self.ftp.rename(tmp, dest)
            except ftplib.error_perm:
                # Alguns servidores não renomeiam por cima de um arquivo existente:
                # a cópia anterior é guardada como .tick-bak e só é apagada no fim.
                bak = tmp[: -len(".tick-tmp")] + ".tick-bak"
                self.ftp.rename(dest, bak)
                try:
                    self.ftp.rename(tmp, dest)
                except ftplib.Error:
                    self.ftp.rename(bak, dest)
                    raise
                self.ftp.delete(bak)
            if mtime is not None:
                stamp = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y%m%d%H%M%S")
                try:
                    self.ftp.sendcmd(f"MFMT {stamp} {dest}")
                except ftplib.Error:
                    pass  # servidor sem MFMT: a verificação aceita data posterior ao início
        except self._ERRORS as exc:
            try:
                self.ftp.delete(tmp)
            except Exception:
                pass
            raise self._wrap(f"falha ao enviar {remote_path}", exc) from None

    def stat(self, remote_path: str) -> Optional[RemoteStat]:
        full = self._full(remote_path)
        try:
            self.ftp.voidcmd("TYPE I")
            size = self.ftp.size(full)
        except ftplib.error_perm:
            return None
        except self._ERRORS as exc:
            raise self._wrap(f"falha ao consultar {remote_path}", exc) from None
        if size is None:
            return None
        try:
            mtime = _parse_mdtm(self.ftp.sendcmd(f"MDTM {full}"))
        except ftplib.Error:
            mtime = None
        return RemoteStat(size=int(size), mtime=mtime)

    def listdir(self, path: str) -> List[RemoteEntry]:
        full = self._full(path)
        try:
            return [RemoteEntry(name, facts.get("type") == "dir", int(facts.get("size", 0) or 0))
                    for name, facts in self.ftp.mlsd(full, facts=["type", "size"])
                    if facts.get("type") in ("file", "dir")]
        except ftplib.error_perm as exc:
            if not str(exc).startswith("500") and not str(exc).startswith("502"):
                return []
        except self._ERRORS as exc:
            raise self._wrap(f"falha ao listar {path}", exc) from None
        # Servidor sem MLSD: usa NLST e descobre se é arquivo pelo SIZE.
        out = []
        try:
            names = self.ftp.nlst(full)
        except ftplib.error_perm:
            return []
        for item in names:
            name = posixpath.basename(item.rstrip("/"))
            if name in (".", ".."):
                continue
            st = self.stat(posixpath.join(clean_remote_path(path), name))
            out.append(RemoteEntry(name, st is None, st.size if st else 0))
        return out

    def rename(self, src: str, dst: str) -> None:
        parent = posixpath.dirname(clean_remote_path(dst))
        if parent:
            self.makedirs(parent)
        try:
            self.ftp.rename(self._full(src), self._full(dst))
        except self._ERRORS as exc:
            raise self._wrap(f"falha ao mover {src} para {dst}", exc) from None

    def remove(self, remote_path: str) -> None:
        try:
            self.ftp.delete(self._full(remote_path))
        except ftplib.error_perm as exc:
            if str(exc).startswith("550"):
                return
            raise self._wrap(f"falha ao apagar {remote_path}", exc) from None
        except self._ERRORS as exc:
            raise self._wrap(f"falha ao apagar {remote_path}", exc) from None
