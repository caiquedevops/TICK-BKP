"""Destino: SFTP (SSH), usando a biblioteca paramiko.

Segurança:
- A chave do servidor é conferida em config/known_hosts.
- Servidor desconhecido: a conexão é recusada com HostKeyUnknown, que traz a
  impressão digital (SHA256) para o usuário conferir e confirmar no menu.
- Chave diferente da gravada: HostKeyMismatch (possível ataque), sem opção de seguir.
- Não usa chaves SSH nem agente do sistema: só usuário e senha do cofre.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import posixpath
import socket
import stat as stat_mod
from pathlib import Path
from typing import List, Optional

import paramiko

from .base import (AuthError, ConnectError, HostKeyMismatch, HostKeyUnknown, RemoteEntry, RemoteStat,
                   Transport, TransportError, clean_remote_path)

TIMEOUT = 20


def fingerprint(key: paramiko.PKey) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def host_entry(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


class _RejectUnknown(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        err = HostKeyUnknown(hostname, key.get_name(), fingerprint(key))
        err.key = key  # usado por trust_host_key após confirmação do usuário
        raise err


def trust_host_key(known_hosts: Path, host: str, port: int, key: paramiko.PKey) -> None:
    """Grava a chave do servidor como confiável (após o usuário confirmar)."""
    known_hosts = Path(known_hosts)
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    keys = paramiko.HostKeys()
    if known_hosts.exists():
        keys.load(str(known_hosts))
    keys.add(host_entry(host, port), key.get_name(), key)
    keys.save(str(known_hosts))
    from core.config import restrict_permissions
    restrict_permissions(known_hosts)


class SftpTransport(Transport):
    name = "sftp"

    def __init__(self, host: str, port: int, username: str, password: str, base_path: str,
                 known_hosts: Path):
        self.host = host
        self.port = port or 22
        self.username = username
        self._password = password
        self.base = base_path or "."
        self.known_hosts = Path(known_hosts)
        self._client: Optional[paramiko.SSHClient] = None
        self._sftp: Optional[paramiko.SFTPClient] = None

    # -- conexão ----------------------------------------------------------- #
    def connect(self) -> None:
        client = paramiko.SSHClient()
        if self.known_hosts.exists():
            client.load_host_keys(str(self.known_hosts))
        client.set_missing_host_key_policy(_RejectUnknown())
        try:
            client.connect(self.host, port=self.port, username=self.username, password=self._password,
                           timeout=TIMEOUT, banner_timeout=TIMEOUT, auth_timeout=TIMEOUT,
                           allow_agent=False, look_for_keys=False)
        except HostKeyUnknown:
            client.close()
            raise
        except paramiko.BadHostKeyException as exc:
            client.close()
            raise HostKeyMismatch(
                f"a chave do servidor {self.host} MUDOU (recebida {fingerprint(exc.key)}). "
                "Pode ser um ataque. Confira com o administrador do servidor.") from None
        except paramiko.AuthenticationException:
            client.close()
            raise AuthError(f"usuário ou senha recusados por {self.host}") from None
        except (socket.error, paramiko.SSHException, EOFError) as exc:
            client.close()
            raise ConnectError(f"não foi possível conectar a {self.host}:{self.port} ({exc.__class__.__name__}: {exc})") from None
        try:
            self._sftp = client.open_sftp()
            self._sftp.get_channel().settimeout(120)
        except (socket.error, paramiko.SSHException, EOFError) as exc:
            client.close()
            raise ConnectError(f"o servidor {self.host} não abriu o SFTP ({exc.__class__.__name__}: {exc})") from None
        self._client = client

    def close(self) -> None:
        for obj in (self._sftp, self._client):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self._sftp = self._client = None

    # -- utilitários ------------------------------------------------------- #
    @property
    def sftp(self) -> paramiko.SFTPClient:
        if self._sftp is None:
            raise TransportError("SFTP não conectado")
        return self._sftp

    def _full(self, remote_path: str) -> str:
        rel = clean_remote_path(remote_path)
        return posixpath.join(self.base, rel) if rel else self.base

    def _wrap(self, action: str, exc: Exception) -> TransportError:
        msg = getattr(exc, "strerror", None) or str(exc) or exc.__class__.__name__
        return TransportError(f"{action}: {msg}")

    # -- operações --------------------------------------------------------- #
    def makedirs(self, path: str) -> None:
        full = self._full(path)
        current = "/" if full.startswith("/") else ""
        for part in [p for p in full.split("/") if p]:
            current = posixpath.join(current, part) if current else part
            try:
                st = self.sftp.stat(current)
                if not stat_mod.S_ISDIR(st.st_mode or 0):
                    raise TransportError(f"{current} existe e não é uma pasta")
            except IOError as exc:
                if getattr(exc, "errno", None) != errno.ENOENT:
                    raise self._wrap(f"falha ao consultar {current}", exc) from None
                try:
                    self.sftp.mkdir(current)
                except IOError as exc2:
                    raise self._wrap(f"falha ao criar a pasta {current}", exc2) from None

    def upload(self, local_path: str, remote_path: str, mtime: Optional[float] = None) -> None:
        dest = self._full(remote_path)
        tmp = posixpath.join(posixpath.dirname(dest), f".{posixpath.basename(dest)}.tick-tmp")
        try:
            sent = [0]

            def progress(done: int, _total: int) -> None:   # 0.14: paramiko informa o total enviado até agora
                if self.on_bytes is not None and done > sent[0]:
                    try:
                        self.on_bytes(done - sent[0])
                    except Exception:
                        pass
                sent[0] = done

            self.sftp.put(local_path, tmp, callback=progress, confirm=True)
            if mtime is not None:
                self.sftp.utime(tmp, (mtime, mtime))
            try:
                self.sftp.posix_rename(tmp, dest)
            except IOError:
                # Servidor sem a extensão posix-rename: troca guardando a cópia anterior até o fim.
                bak = tmp[: -len(".tick-tmp")] + ".tick-bak"
                had_old = self.stat(remote_path) is not None
                if had_old:
                    self.sftp.rename(dest, bak)
                try:
                    self.sftp.rename(tmp, dest)
                except IOError:
                    if had_old:
                        self.sftp.rename(bak, dest)
                    raise
                if had_old:
                    self.sftp.remove(bak)
        except (IOError, OSError, paramiko.SSHException) as exc:
            try:
                self.sftp.remove(tmp)
            except Exception:
                pass
            raise self._wrap(f"falha ao enviar {remote_path}", exc) from None

    def stat(self, remote_path: str) -> Optional[RemoteStat]:
        try:
            st = self.sftp.stat(self._full(remote_path))
        except IOError as exc:
            if getattr(exc, "errno", None) == errno.ENOENT:
                return None
            raise self._wrap(f"falha ao consultar {remote_path}", exc) from None
        return RemoteStat(size=st.st_size or 0, mtime=float(st.st_mtime) if st.st_mtime is not None else None)

    def listdir(self, path: str) -> List[RemoteEntry]:
        try:
            items = self.sftp.listdir_attr(self._full(path))
        except IOError as exc:
            if getattr(exc, "errno", None) == errno.ENOENT:
                return []
            raise self._wrap(f"falha ao listar {path}", exc) from None
        return [RemoteEntry(i.filename, stat_mod.S_ISDIR(i.st_mode or 0), i.st_size or 0) for i in items]

    def rename(self, src: str, dst: str) -> None:
        dst_parent = posixpath.dirname(clean_remote_path(dst))
        if dst_parent:
            self.makedirs(dst_parent)
        try:
            self.sftp.posix_rename(self._full(src), self._full(dst))
        except IOError:
            try:
                self.sftp.rename(self._full(src), self._full(dst))
            except IOError as exc:
                raise self._wrap(f"falha ao mover {src} para {dst}", exc) from None

    def remove(self, remote_path: str) -> None:
        try:
            self.sftp.remove(self._full(remote_path))
        except IOError as exc:
            if getattr(exc, "errno", None) == errno.ENOENT:
                return
            raise self._wrap(f"falha ao apagar {remote_path}", exc) from None
