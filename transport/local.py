"""Destino: pasta local ou montada (pendrive, disco externo, NFS já montado).

0.9: a ferramenta roda como root. A pasta da conexão é aberta uma vez (connect) e tudo abaixo dela é criado,
gravado, movido, consultado e apagado pelos descritores das pastas, SEM seguir links simbólicos (O_NOFOLLOW),
e o temporário de cada envio é criado exclusivo (O_EXCL, 600). Sem isso, quem pudesse gravar na pasta de
destino (ex.: disco cuja raiz é de um usuário comum, pasta dentro de /home ou /tmp) trocaria uma subpasta
("Origem") ou o temporário (".nome.tick-tmp") por um link para /etc ou /root/.ssh, e o root gravaria por cima,
moveria (modo C) ou apagaria (exclusão no destino) arquivos do sistema. Um link no caminho é recusado.
Fora do Linux (desenvolvimento no Windows) usa os caminhos, como antes.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat as stat_mod
from pathlib import Path
from typing import List, Optional, Tuple

from .base import (ConnectError, InvalidPathError, RemoteEntry, RemoteStat, Transport, TransportError,
                   clean_remote_path)

CHUNK = 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _CLOEXEC
_SECURE = (os.name == "posix" and bool(_NOFOLLOW) and bool(_DIRECTORY)
           and all(f in os.supports_dir_fd for f in (os.open, os.mkdir, os.stat, os.unlink, os.rename))
           and os.scandir in os.supports_fd and os.utime in os.supports_fd)


def _error(message: str, exc: OSError) -> TransportError:
    if exc.errno == errno.ELOOP:
        # Não adianta tentar de novo: alguém pôs um link no lugar de uma pasta ou arquivo do destino.
        return InvalidPathError(f"{message}: há um link simbólico no caminho do destino (não é seguido)")
    return TransportError(f"{message}: {exc.strerror or exc}")


class LocalTransport(Transport):
    name = "local"

    def __init__(self, base_path: str):
        self.base = Path(base_path)
        self._fd: Optional[int] = None

    # -- caminhos pelos descritores (Linux) ----------------------------------- #
    def _base_fd(self) -> int:
        if self._fd is None:
            # A pasta da conexão foi escolhida por quem configurou: links nela (ex.: /backup -> /mnt/disco) valem.
            self._fd = os.open(str(self.base), _DIR_FLAGS)
        return self._fd

    def _close_fd(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def __del__(self):
        try:
            self._close_fd()
        except Exception:
            pass

    @staticmethod
    def _parts(remote_path: str) -> List[str]:
        rel = clean_remote_path(remote_path)
        return rel.split("/") if rel else []

    def _split(self, remote_path: str) -> Tuple[List[str], str]:
        parts = self._parts(remote_path)
        if not parts:
            raise InvalidPathError("caminho remoto vazio")
        return parts[:-1], parts[-1]

    def _open_dir(self, parts: List[str], create: bool) -> int:
        """Abre a pasta (relativa à pasta da conexão) sem seguir links em nenhum nível; cria as que faltam."""
        fd = os.dup(self._base_fd())
        try:
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                try:
                    nfd = os.open(part, _DIR_FLAGS | _NOFOLLOW, dir_fd=fd)
                except NotADirectoryError:
                    # Com O_DIRECTORY o Linux responde ENOTDIR (e não ELOOP) quando o nome é um link.
                    if stat_mod.S_ISLNK(os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode):
                        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), part) from None
                    raise
                os.close(fd)
                fd = nfd
            return fd
        except BaseException:
            os.close(fd)
            raise

    # -- contrato ------------------------------------------------------------- #
    def _full(self, remote_path: str) -> Path:
        rel = clean_remote_path(remote_path)
        return self.base / rel if rel else self.base

    def connect(self) -> None:
        try:
            self.base.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConnectError(f"não foi possível acessar a pasta de destino {self.base}: {exc.strerror}") from exc
        if not os.access(self.base, os.W_OK):
            raise ConnectError(f"sem permissão de escrita na pasta de destino {self.base}")
        if _SECURE:
            self._close_fd()
            try:
                self._base_fd()
            except OSError as exc:
                raise ConnectError(f"não foi possível acessar a pasta de destino {self.base}: {exc.strerror}") from exc

    def close(self) -> None:
        self._close_fd()

    def makedirs(self, path: str) -> None:
        if not _SECURE:
            try:
                self._full(path).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise TransportError(f"não foi possível criar a pasta {path}: {exc.strerror}") from exc
            return
        parts = self._parts(path)
        try:
            if self._fd is None:
                self.base.mkdir(parents=True, exist_ok=True)
            os.close(self._open_dir(parts, create=True))
        except OSError as exc:
            raise _error(f"não foi possível criar a pasta {path}", exc) from None

    def upload(self, local_path: str, remote_path: str, mtime: Optional[float] = None) -> None:
        if not _SECURE:
            return self._upload_path(local_path, remote_path, mtime)
        dirs, name = self._split(remote_path)
        tmp = f".{name}.tick-tmp"
        dfd: Optional[int] = None
        try:
            if self._fd is None:
                self.base.mkdir(parents=True, exist_ok=True)
            dfd = self._open_dir(dirs, create=True)
            try:
                os.unlink(tmp, dir_fd=dfd)       # sobra de um envio interrompido (ou plantada por alguém)
            except FileNotFoundError:
                pass
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC, 0o600, dir_fd=dfd)
            with os.fdopen(out, "wb") as dst:
                with open(local_path, "rb") as src:
                    shutil.copyfileobj(self._counting(src), dst, CHUNK)
                dst.flush()
                if mtime is not None:
                    os.utime(dst.fileno(), (mtime, mtime))
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)   # troca o nome: um link no lugar some
        except OSError as exc:
            if dfd is not None:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
            raise _error(f"falha ao copiar para {remote_path}", exc) from None
        finally:
            if dfd is not None:
                os.close(dfd)

    def _upload_path(self, local_path: str, remote_path: str, mtime: Optional[float]) -> None:
        dest = self._full(remote_path)
        tmp = dest.with_name(f".{dest.name}.tick-tmp")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(local_path, "rb") as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(self._counting(src), dst, CHUNK)
            if mtime is not None:
                os.utime(tmp, (mtime, mtime))
            os.replace(tmp, dest)
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise TransportError(f"falha ao copiar para {remote_path}: {exc.strerror}") from exc

    def stat(self, remote_path: str) -> Optional[RemoteStat]:
        if not _SECURE:
            try:
                st = self._full(remote_path).stat()
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise TransportError(f"falha ao consultar {remote_path}: {exc.strerror}") from exc
            return RemoteStat(size=st.st_size, mtime=st.st_mtime)
        parts = self._parts(remote_path)
        try:
            if not parts:
                st = os.fstat(self._base_fd())
            else:
                dfd = self._open_dir(parts[:-1], create=False)
                try:
                    st = os.stat(parts[-1], dir_fd=dfd, follow_symlinks=False)
                finally:
                    os.close(dfd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _error(f"falha ao consultar {remote_path}", exc) from None
        if stat_mod.S_ISLNK(st.st_mode):
            raise InvalidPathError(f"falha ao consultar {remote_path}: é um link simbólico no destino (não é seguido)")
        return RemoteStat(size=st.st_size, mtime=st.st_mtime)

    def listdir(self, path: str) -> List[RemoteEntry]:
        if not _SECURE:
            target = self._full(path)
            if not target.is_dir():
                return []
            out = []
            for entry in os.scandir(target):
                is_dir = entry.is_dir(follow_symlinks=False)
                out.append(RemoteEntry(entry.name, is_dir, 0 if is_dir else entry.stat(follow_symlinks=False).st_size))
            return out
        try:
            dfd = self._open_dir(self._parts(path), create=False)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError as exc:
            raise _error(f"falha ao listar {path or '/'}", exc) from None
        try:
            out = []
            with os.scandir(dfd) as it:
                for entry in it:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    out.append(RemoteEntry(entry.name, is_dir,
                                           0 if is_dir else entry.stat(follow_symlinks=False).st_size))
            return out
        except OSError as exc:
            raise _error(f"falha ao listar {path or '/'}", exc) from None
        finally:
            os.close(dfd)

    def rename(self, src: str, dst: str) -> None:
        if not _SECURE:
            target = self._full(dst)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(self._full(src), target)
            except OSError as exc:
                raise TransportError(f"falha ao mover {src} para {dst}: {exc.strerror}") from exc
            return
        sdirs, sname = self._split(src)
        ddirs, dname = self._split(dst)
        sfd = dfd = None
        try:
            sfd = self._open_dir(sdirs, create=False)
            dfd = self._open_dir(ddirs, create=True)
            os.replace(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd)   # move o nome; nunca segue um link
        except OSError as exc:
            raise _error(f"falha ao mover {src} para {dst}", exc) from None
        finally:
            for fd in (sfd, dfd):
                if fd is not None:
                    os.close(fd)

    def remove(self, remote_path: str) -> None:
        if not _SECURE:
            try:
                self._full(remote_path).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise TransportError(f"falha ao apagar {remote_path}: {exc.strerror}") from exc
            return
        dirs, name = self._split(remote_path)
        try:
            dfd = self._open_dir(dirs, create=False)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise _error(f"falha ao apagar {remote_path}", exc) from None
        try:
            os.unlink(name, dir_fd=dfd)                  # um link no lugar é apagado; o que ele aponta, não
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise _error(f"falha ao apagar {remote_path}", exc) from None
        finally:
            os.close(dfd)
