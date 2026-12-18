"""Destino: compartilhamento Samba/Windows (SMB), usando a biblioteca smbprotocol.

Segurança:
- Só SMB2/SMB3 (a biblioteca não implementa o SMB1, que é inseguro).
- Assinatura das mensagens exigida (protege contra alteração no caminho).
- Criptografia SMB3 opcional por tarefa (smb_encrypt).
"""

from __future__ import annotations

import errno
import shutil
import stat as stat_mod
from typing import Dict, List, Optional

import smbclient
from smbprotocol.exceptions import LogonFailure, SMBAuthenticationError, SMBException, SMBOSError

from .base import AuthError, ConnectError, RemoteEntry, RemoteStat, Transport, TransportError, clean_remote_path

CHUNK = 1024 * 1024
TIMEOUT = 30


class SmbTransport(Transport):
    name = "smb"

    def __init__(self, host: str, port: int, username: str, password: str, share: str, base_path: str,
                 encrypt: bool = False):
        self.host = host
        self.port = port or 445
        self.username = username
        self._password = password
        self.share = share.strip("\\/")
        self.base = clean_remote_path(base_path)
        self.encrypt = encrypt
        self._cache: Dict = {}
        self._connected = False

    # -- conexão ----------------------------------------------------------- #
    def connect(self) -> None:
        try:
            smbclient.register_session(self.host, username=self.username, password=self._password,
                                       port=self.port, encrypt=True if self.encrypt else None,
                                       connection_timeout=TIMEOUT, connection_cache=self._cache,
                                       require_signing=True)
            self._connected = True
            self._check_share()
            # Confere se a pasta base existe (cria o que faltar dentro do compartilhamento).
            self._makedirs_unc("")
        except ConnectError:
            self.close()
            raise
        except (LogonFailure, SMBAuthenticationError):
            self.close()
            raise AuthError(f"usuário ou senha recusados por {self.host}") from None
        except SMBOSError as exc:
            self.close()
            raise ConnectError(f"não foi possível acessar \\\\{self.host}\\{self.share}: {exc.strerror}") from None
        except (SMBException, ValueError, OSError) as exc:
            self.close()
            raise ConnectError(f"não foi possível conectar a {self.host}:{self.port} ({exc.__class__.__name__}: {exc})") from None

    def close(self) -> None:
        if self._cache or self._connected:
            try:
                smbclient.reset_connection_cache(connection_cache=self._cache)
            except Exception:
                pass
        self._connected = False

    # -- utilitários ------------------------------------------------------- #
    def _unc(self, remote_path: str) -> str:
        rel = clean_remote_path(remote_path)
        parts = [p for p in (self.base, rel) if p]
        tail = "\\".join(parts).replace("/", "\\")
        root = self._unc_root()
        return f"{root}\\{tail}" if tail else root

    def _unc_root(self) -> str:
        return f"\\\\{self.host}\\{self.share}"

    def _check_share(self) -> None:
        """O compartilhamento precisa existir: ele não é criado (é o 1º nome da pasta de destino)."""
        try:
            self._kw_call(smbclient.stat, self._unc_root())
        except SMBOSError as exc:
            if exc.errno == errno.ENOENT:
                raise ConnectError(
                    f'compartilhamento "{self.share}" não encontrado em {self.host}. O 1º nome da pasta de destino '
                    f'é o compartilhamento (ex.: arquivos/TECNOLOGIA/Backups, onde "arquivos" é o compartilhamento)'
                ) from None
            raise

    def _makedirs_unc(self, remote_path: str) -> None:
        """Cria as pastas uma a uma a partir da raiz do compartilhamento, sem nunca subir acima dela.
        (O smbclient.makedirs repete para sempre quando a raiz responde "não encontrado".)"""
        rel = clean_remote_path(remote_path)
        parts = [p for p in "/".join(x for x in (self.base, rel) if x).split("/") if p]
        current = self._unc_root()
        for part in parts:
            current += "\\" + part
            try:
                st = self._kw_call(smbclient.stat, current)
            except SMBOSError as exc:
                if exc.errno != errno.ENOENT:
                    raise
                try:
                    self._kw_call(smbclient.mkdir, current)
                except SMBOSError as exc2:
                    if exc2.errno != errno.EEXIST:
                        raise
                continue
            if not stat_mod.S_ISDIR(st.st_mode):
                raise OSError(errno.ENOTDIR, f"existe um arquivo com o nome da pasta: {current}")

    def _kw_call(self, func, *args, **kwargs):
        kwargs.setdefault("port", self.port)
        kwargs.setdefault("connection_cache", self._cache)
        return func(*args, **kwargs)

    @staticmethod
    def _wrap(action: str, exc: Exception) -> TransportError:
        msg = getattr(exc, "strerror", None) or str(exc) or exc.__class__.__name__
        return TransportError(f"{action}: {msg}")

    # -- operações --------------------------------------------------------- #
    def makedirs(self, path: str) -> None:
        try:
            self._makedirs_unc(path)
        except (SMBException, OSError) as exc:
            raise self._wrap(f"falha ao criar a pasta {path}", exc) from None

    def upload(self, local_path: str, remote_path: str, mtime: Optional[float] = None) -> None:
        dest = self._unc(remote_path)
        head, _, name = dest.rpartition("\\")
        tmp = f"{head}\\.{name}.tick-tmp"
        try:
            with open(local_path, "rb") as src, self._kw_call(smbclient.open_file, tmp, mode="wb") as dst:
                shutil.copyfileobj(self._counting(src), dst, CHUNK)
            if mtime is not None:
                self._kw_call(smbclient.utime, tmp, times=(mtime, mtime))
            self._kw_call(smbclient.replace, tmp, dest)
        except (SMBException, OSError) as exc:
            try:
                self._kw_call(smbclient.remove, tmp)
            except Exception:
                pass
            raise self._wrap(f"falha ao enviar {remote_path}", exc) from None

    def stat(self, remote_path: str) -> Optional[RemoteStat]:
        try:
            st = self._kw_call(smbclient.stat, self._unc(remote_path))
        except SMBOSError as exc:
            if exc.errno == errno.ENOENT:
                return None
            raise self._wrap(f"falha ao consultar {remote_path}", exc) from None
        except (SMBException, OSError) as exc:
            raise self._wrap(f"falha ao consultar {remote_path}", exc) from None
        return RemoteStat(size=st.st_size, mtime=float(st.st_mtime))

    def listdir(self, path: str) -> List[RemoteEntry]:
        try:
            entries = list(self._kw_call(smbclient.scandir, self._unc(path)))
        except SMBOSError as exc:
            if exc.errno == errno.ENOENT:
                return []
            raise self._wrap(f"falha ao listar {path}", exc) from None
        out = []
        for e in entries:
            is_dir = e.is_dir()
            out.append(RemoteEntry(e.name, is_dir, 0 if is_dir else e.stat().st_size))
        return out

    def rename(self, src: str, dst: str) -> None:
        parent = clean_remote_path(dst).rpartition("/")[0]
        if parent:
            self.makedirs(parent)
        try:
            self._kw_call(smbclient.replace, self._unc(src), self._unc(dst))
        except (SMBException, OSError) as exc:
            raise self._wrap(f"falha ao mover {src} para {dst}", exc) from None

    def remove(self, remote_path: str) -> None:
        try:
            self._kw_call(smbclient.remove, self._unc(remote_path))
        except SMBOSError as exc:
            if exc.errno == errno.ENOENT:
                return
            raise self._wrap(f"falha ao apagar {remote_path}", exc) from None
