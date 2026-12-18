"""Execução de uma tarefa de backup.

Fluxo de run_task():
 1. Trava a tarefa (impede duas execuções ao mesmo tempo).
 2. Varre as origens, aplicando a lista de itens ignorados (links simbólicos não são seguidos).
 3. Decide o que enviar: completo = tudo; incremental = só o que mudou desde a
    última execução bem-sucedida (registro local em state/<tarefa>.manifest.json).
 4. Conecta ao destino (com novas tentativas em falha de rede).
 5. Envia:
    - Compactado: gera .zip ou .tar.gz em tmp/, confere o conteúdo, envia e verifica.
    - Espelhado A (per_run):   <tarefa>/<DD-MM-AAAA_HHhMMm>/...
    - Espelhado B (overwrite): <tarefa>/<origem>/...  (sobrescreve; 0.10: sem a pasta Origem/)
    - Espelhado C (history):   <tarefa>/Origem/<origem>/...  e a versão antiga vai para
                               <tarefa>/_versoes/<DD-MM-AAAA_HHhMMm>/...
 6. Verifica cada arquivo enviado (core/verify.py). Nada é "concluído" sem verificação.
 7. Arquivos apagados na origem: só saem do destino se a tarefa tiver a opção
    ativada (no modo C vão para _versoes em vez de serem apagados).
 8. Atualiza o registro local só com o que foi verificado e grava o resumo no log.

Tarefas de banco de dados (0.8, run_database): cada banco vira um .sql.zip gerado pelo programa do próprio
banco (core/database.py), conferido (fim da cópia e zip íntegro), enviado e verificado como um compactado.

Contrato: run_task(tarefa, conexão, AppPaths, senha|None, Logger, db_password=senha do banco|None,
          started_by=quem pediu) -> RunResult.
Erros: BackupError.
"""

from __future__ import annotations

import errno
import fnmatch
import math
import os
import re
import shutil
import stat as stat_mod
import tarfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from transport import create_transport
from transport.base import (AuthError, CountingReader, HostKeyMismatch, HostKeyUnknown,  # noqa: F401
                            InvalidPathError, Transport, TransportError)

from .config import (LABELS, AppPaths, ConfigError, Connection, ConnectionStore, Task, TaskStore, read_json,
                     split_source, write_json_atomic)
from .logger import Logger, human_duration, human_size
from .verify import check_archive_members, check_file
from .version import VERSION

RETRIES = 3          # tentativas por operação de rede
RETRY_WAIT = 5.0     # segundos entre tentativas (multiplicado pela tentativa)
LOCK_STALE_HOURS = 24
MAX_LISTED = 50      # máximo de itens listados no log para avisos repetitivos
MAX_DELETE_RATIO = 0.5  # acima disso (e de MAX_DELETE_MIN arquivos) a remoção no destino é suspensa
MAX_DELETE_MIN = 20

MIRROR_DIR = "Origem"        # espelho único do modo C (0.10; B e C até a 0.9); era "espelho" até a 0.4
LAYOUT = "v5"               # organização das pastas no destino (muda o registro do incremental)
LAYOUT_B = "v6"             # 0.10: o modo B grava direto no destino, sem Origem/ (envio completo na 1ª vez)
VERSIONS_DIR = "_versoes"


class BackupError(Exception):
    """Falha que impede a execução da tarefa (ex.: tarefa já em execução)."""


@dataclass
class FileEntry:
    source: str      # caminho absoluto na origem
    rel: str         # caminho relativo usado no destino (com "/")
    size: int
    mtime: float
    base: str = ""   # 0.9: pasta da origem onde o arquivo foi achado (a leitura não sai dela; "" = origem é o arquivo)


@dataclass
class RunResult:
    status: str = "ok"                  # ok | partial | failed | nothing
    run_id: str = ""
    scanned: int = 0
    to_send: int = 0
    verified: int = 0
    failed: int = 0
    unchanged: int = 0
    removed_in_source: int = 0
    removed_in_dest: int = 0
    missing_in_dest: int = 0             # arquivos que sumiram do destino e foram reenviados
    bytes_sent: int = 0
    location: str = ""
    errors: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return {
            "ok": "CONCLUÍDO COM SUCESSO",
            "partial": "CONCLUÍDO COM FALHAS",
            "failed": "FALHOU",
            "nothing": "NADA A ENVIAR",
        }[self.status]


# --------------------------------------------------------------------------- #
# Trava de execução
# --------------------------------------------------------------------------- #

class TaskLock:
    """Impede duas execuções da mesma tarefa.

    Linux: trava do sistema (flock), liberada automaticamente se o processo morrer.
    Outros sistemas: arquivo exclusivo com PID, considerado abandonado após 24 h.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._held = False
        self._fd: Optional[int] = None

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if os.name != "posix":
            return True  # no Windows a trava antiga expira por tempo
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _is_stale(self) -> bool:
        try:
            pid = int(self.path.read_text().strip() or "0")
            age_h = (time.time() - self.path.stat().st_mtime) / 3600
        except (OSError, ValueError):
            return True
        return age_h > LOCK_STALE_HOURS or not self._pid_alive(pid)

    def acquire(self) -> None:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise BackupError("esta tarefa já está em execução em outro processo") from None
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
            self._fd = fd
            self._held = True
            return
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if self._is_stale():
                    try:
                        self.path.unlink()
                    except OSError:
                        pass
                    continue
                raise BackupError("esta tarefa já está em execução em outro processo")
            with os.fdopen(fd, "w") as fh:
                fh.write(str(os.getpid()))
            self._held = True
            return
        raise BackupError("não foi possível travar a tarefa para execução")

    def held_elsewhere(self) -> bool:
        """Consulta, SEM tomar a trava, se outro processo vivo a segura (pelo PID gravado no arquivo).
        Tomar a trava só para consultar faria o agendador perder um horário que caísse no mesmo instante."""
        if self._held:
            return False
        if not self.path.is_file():
            return False
        return not self._is_stale()

    def release(self) -> None:
        if not self._held:
            return
        if self._fd is not None:
            os.close(self._fd)  # a trava some com o descritor; o arquivo pode ficar
            self._fd = None
        else:
            try:
                self.path.unlink()
            except OSError:
                pass
        self._held = False


# --------------------------------------------------------------------------- #
# Varredura das origens
# --------------------------------------------------------------------------- #

def _matches(patterns: List[str], rel: str, name: str, abs_path: str, is_dir: bool) -> bool:
    for raw in patterns:
        p = raw.strip()
        if not p:
            continue
        dir_only = p.endswith("/")
        p = p.rstrip("/")
        if dir_only and not is_dir:
            continue
        if os.path.isabs(p) or p.startswith("~"):
            target = os.path.normpath(os.path.expanduser(p))
            if abs_path == target or abs_path.startswith(target.rstrip(os.sep) + os.sep):
                return True
            continue
        if "/" in p:
            if fnmatch.fnmatchcase(rel, p) or fnmatch.fnmatchcase(rel, "*/" + p):
                return True
        elif fnmatch.fnmatchcase(name, p):
            return True
    return False


RUN_ID_FORMAT = "%d-%m-%Y_%Hh%Mm"  # 0.13: ex. 18-12-2026_11h19m (0.12: 18-12-2026_11h19; antes 2026-12-18_111900)
# Nome de uma execução no destino: formato da 0.12 ou o antigo, com o "-2", "-3"... de execuções no mesmo minuto.
RUN_ID_RE = re.compile(r"(?:\d\d-\d\d-\d{4}_\d\dh\d\dm?|\d{4}-\d\d-\d\d_\d{6})(?:-\d+)?")


def _root_names(sources: List[str]) -> List[str]:
    """Nome da pasta de cada origem no destino. 0.12: origem "pasta/*" (só o conteúdo) não tem pasta: ""."""
    names, used = [], set()
    for src in sources:
        path, contents = split_source(src)
        if contents:
            names.append("")
            continue
        base = os.path.basename(os.path.normpath(path)) or "raiz"
        base = base.replace(":", "") or "raiz"
        name, n = base, 2
        while name in used:
            name = f"{base}-{n}"
            n += 1
        used.add(name)
        names.append(name)
    return names


def top_names(sources: List[str]) -> List[Set[str]]:
    """0.12: nomes que cada origem ocupa direto no destino (ou na raiz do compactado): o nome da pasta ou do
    arquivo e, para "pasta/*", o que está dentro da pasta agora (pasta inexistente ou sem acesso = nada)."""
    result = []
    for src, root in zip(sources, _root_names(sources)):
        if root:
            result.append({root})
            continue
        try:
            result.append(set(os.listdir(split_source(src)[0])))
        except OSError:
            result.append(set())
    return result


# Nome de algo gravado por outra tarefa sem a pasta da tarefa: "<id>_<execução>" (modo A), "<id>_<execução>_completo.zip",
# "<id>_<execução>_<banco>.sql.zip".
_FOREIGN_RUN_RE = re.compile(r"_(?:" + RUN_ID_RE.pattern + r")(?:[_.]|$)")


def reserved_top_names(task: Task, conn: Connection, paths: AppPaths) -> Set[str]:
    """0.12 (revisão de segurança): nomes (em minúsculas) que uma origem "pasta/*" do modo B sem a pasta da tarefa
    não pode ocupar direto na pasta da conexão, porque são da ferramenta ou de outra tarefa no mesmo destino:
    Origem/ e _versoes/ (modo C), a pasta de outra tarefa e o que o modo B de outra tarefa grava ali.
    O menu confere isso ao salvar, mas o conteúdo de "pasta/*" muda depois (quem grava na origem cria nomes)."""
    names = {MIRROR_DIR.lower(), VERSIONS_DIR.lower()}
    try:
        places = {c.id: c.place_key() for c in ConnectionStore(paths).load()}
        others = TaskStore(paths).load()
    except (ConfigError, OSError, ValueError):
        return names
    here = conn.place_key()
    for o in others:
        if o.id == task.id or (o.connection_id != task.connection_id and places.get(o.connection_id) != here):
            continue
        if o.task_folder:
            names.add(o.dest_folder().lower())
        elif not o.is_database and o.backup_type == "mirror" and o.mirror_mode == "overwrite":
            names |= {n.lower() for group in top_names(o.sources) for n in group}
    return names


def _bad_name(name: str) -> bool:
    """Nomes com caracteres de controle ou barra invertida não podem ir para o destino com segurança.
    Nomes que não são UTF-8 válido (no Linux viram surrogates, ex.: byte 0xFF -> U+DCFF) também não: servidores,
    .zip, log e registro do incremental usam UTF-8, e um único arquivo assim fazia a execução inteira falhar."""
    return "\\" in name or any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in name)


def scan_sources(task: Task, logger: Logger, skip_dirs: Optional[List[str]] = None,
                 empty_dirs: Optional[List[str]] = None) -> Tuple[List[FileEntry], List[str]]:
    """Lista os arquivos das origens. Retorna (arquivos, problemas).
    Se `empty_dirs` for dado, recebe as pastas vazias (caminho relativo usado no destino)."""
    entries: List[FileEntry] = []
    problems: List[str] = []
    skip = [os.path.normpath(d) for d in (skip_dirs or [])]
    ignored = symlinks = special = 0

    def walk_error(err: OSError) -> None:
        problems.append(f"sem acesso a {err.filename}: {err.strerror}")

    seen: Dict[str, str] = {}   # 0.12: com origens "pasta/*", dois arquivos podem cair no mesmo lugar

    def add(entry: FileEntry) -> None:
        first = seen.get(entry.rel)
        if first is not None:
            problems.append(f"{entry.rel} existe em duas origens ({first} e {entry.source}); "
                            "só o da primeira foi copiado")
            return
        seen[entry.rel] = entry.source
        entries.append(entry)

    for typed, root_name in zip(task.sources, _root_names(task.sources)):
        path, contents = split_source(typed)
        src = os.path.normpath(path)
        if os.path.islink(src):
            problems.append(f"origem é um link simbólico e não será seguida: {src}")
            continue
        if contents and not os.path.isdir(src):
            problems.append(f"origem {typed} copia o conteúdo de uma pasta, mas {src} não é uma pasta"
                            if os.path.exists(src) else f"origem não encontrada: {src}")
            continue
        if os.path.isfile(src):
            st = os.lstat(src)
            if stat_mod.S_ISREG(st.st_mode):
                add(FileEntry(src, root_name, st.st_size, st.st_mtime))
            continue
        if not os.path.isdir(src):
            problems.append(f"origem não encontrada: {src}")
            continue
        for dirpath, dirnames, filenames in os.walk(src, onerror=walk_error, followlinks=False):
            rel_dir = os.path.relpath(dirpath, src)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            keep = []
            for d in sorted(dirnames):
                abs_d = os.path.join(dirpath, d)
                rel_d = f"{rel_dir}/{d}" if rel_dir else d
                if os.path.islink(abs_d):
                    symlinks += 1
                    continue
                if _bad_name(d):
                    problems.append(f"pasta com nome inválido (caracteres de controle, '\\' ou fora do UTF-8) "
                                    f"ignorada: {abs_d!r}")
                    continue
                if any(abs_d == s or abs_d.startswith(s + os.sep) for s in skip):
                    continue
                if _matches(task.excludes, rel_d, d, abs_d, True):
                    ignored += 1
                    continue
                keep.append(d)
            dirnames[:] = keep
            before = len(entries)
            for f in sorted(filenames):
                abs_f = os.path.join(dirpath, f)
                rel_f = f"{rel_dir}/{f}" if rel_dir else f
                if _matches(task.excludes, rel_f, f, abs_f, False):
                    ignored += 1
                    continue
                try:
                    st = os.lstat(abs_f)
                except OSError as exc:
                    problems.append(f"sem acesso a {abs_f}: {exc.strerror}")
                    continue
                if stat_mod.S_ISLNK(st.st_mode):
                    symlinks += 1
                    continue
                if not stat_mod.S_ISREG(st.st_mode):
                    special += 1  # FIFO, dispositivo, socket: ler poderia travar o backup
                    continue
                if _bad_name(f):
                    problems.append(f"arquivo com nome inválido (caracteres de controle, '\\' ou fora do UTF-8) "
                                    f"ignorado: {abs_f!r}")
                    continue
                add(FileEntry(abs_f, f"{root_name}/{rel_f}" if root_name else rel_f, st.st_size, st.st_mtime, src))
            if empty_dirs is not None and not keep and len(entries) == before:
                rel_empty = "/".join(p for p in (root_name, rel_dir) if p)
                if rel_empty:   # "pasta/*" vazia: não há pasta para criar no destino
                    empty_dirs.append(rel_empty)

    if ignored:
        logger.info(f"{ignored} item(ns) ignorado(s) pela lista de exclusões")
    if symlinks:
        logger.info(f"{symlinks} link(s) simbólico(s) não seguido(s)")
    if special:
        logger.info(f"{special} arquivo(s) especial(is) ignorado(s) (FIFO, dispositivo ou socket)")
    return entries, problems


# --------------------------------------------------------------------------- #
# Registro local (incremental)
# --------------------------------------------------------------------------- #

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_READ_FLAGS = (os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
               | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0))
_DIR_FLAGS = os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
_BENEATH = os.name == "posix" and bool(_O_NOFOLLOW) and os.open in os.supports_dir_fd


def _open_dir_nofollow(name: str, dir_fd: Optional[int]) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except NotADirectoryError:
        # Com O_DIRECTORY o Linux responde ENOTDIR (e não ELOOP) quando o nome é um link.
        if stat_mod.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), name) from None
        raise


def open_source(entry: FileEntry):
    """Abre o arquivo da origem para leitura, sem sair da pasta da origem. Devolve (arquivo, os.stat_result).

    0.9: a ferramenta roda como root. Entre a varredura e a leitura (que pode levar horas), o dono de uma pasta
    da origem poderia trocar o arquivo ou uma pasta acima dele por um link (ex.: /home/joao/docs -> /etc) e o
    root copiaria /etc/shadow para o backup. Por isso, no Linux, cada pasta desde a origem e o próprio arquivo
    são abertos sem seguir links (O_NOFOLLOW); um link no caminho é recusado. FIFO e dispositivos também
    (O_NONBLOCK não deixa a abertura travar). Erros: OSError (com mensagem em português em strerror)."""
    try:
        if _BENEATH and entry.base:
            rel = os.path.relpath(entry.source, entry.base)
            parts = rel.split(os.sep)
            if any(p in ("", ".", "..") for p in parts):
                raise OSError(0, "caminho fora da pasta da origem")
            dfd = _open_dir_nofollow(entry.base, None)
            try:
                for part in parts[:-1]:
                    nfd = _open_dir_nofollow(part, dfd)
                    os.close(dfd)
                    dfd = nfd
                fd = os.open(parts[-1], _READ_FLAGS, dir_fd=dfd)
            finally:
                os.close(dfd)
        else:
            fd = os.open(entry.source, _READ_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(0, "o arquivo ou uma pasta acima dele virou link simbólico durante o backup "
                             "(links não são seguidos)") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            raise OSError(0, "deixou de ser um arquivo comum durante o backup")
        return os.fdopen(fd, "rb"), st
    except BaseException:
        os.close(fd)
        raise


def opened_path(fh, fallback: str) -> str:
    """Caminho que os transportes usam para ler o arquivo JÁ ABERTO por open_source (Linux: /proc/self/fd/N,
    que reabre o mesmo arquivo mesmo que o caminho original tenha sido trocado depois)."""
    path = f"/proc/self/fd/{fh.fileno()}"
    return path if os.name == "posix" and os.path.exists(path) else fallback


def _zip_info(arcname: str, st: os.stat_result) -> zipfile.ZipInfo:
    """O mesmo que ZipInfo.from_file(strict_timestamps=False), a partir do arquivo já aberto."""
    date_time = time.localtime(st.st_mtime)[:6]
    if date_time[0] < 1980:
        date_time = (1980, 1, 1, 0, 0, 0)
    elif date_time[0] > 2107:
        date_time = (2107, 12, 31, 23, 59, 59)
    info = zipfile.ZipInfo(arcname, date_time)
    info.external_attr = (st.st_mode & 0xFFFF) << 16
    info.file_size = st.st_size
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def manifest_path(paths: AppPaths, task: Task) -> Path:
    return paths.state_dir / f"{task.id}.manifest.json"


def task_destination_key(task: Task, conn: Connection) -> str:
    """Onde a tarefa grava: conexão + pasta da tarefa + organização das pastas.
    Se mudar, o registro do incremental não vale (o novo lugar não tem os arquivos)."""
    layout = LAYOUT_B if task.backup_type == "mirror" and task.mirror_mode == "overwrite" else LAYOUT
    return f"{conn.destination_key()}|{task.dest_folder()}|{layout}"


def manifest_destination(paths: AppPaths, task: Task) -> Optional[str]:
    """Destino gravado no registro da última execução (None se não houver)."""
    try:
        value = read_json(manifest_path(paths, task)).get("destination")
    except (ConfigError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def load_manifest(paths: AppPaths, task: Task, destination: Optional[str] = None) -> Optional[Dict[str, List[float]]]:
    """Registro da última execução. Se `destination` for dado e o registro for de outro destino
    (a conexão da tarefa mudou), devolve None: o novo destino não tem os arquivos."""
    path = manifest_path(paths, task)
    if not path.exists():
        return None
    try:
        data = read_json(path)
        if destination is not None and data.get("destination") != destination:
            return None   # outro destino, outra organização de pastas ou registro antigo sem destino
        return {k: [int(v[0]), float(v[1])] for k, v in data["files"].items()}
    except (ConfigError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        return None


def load_manifest_dirs(paths: AppPaths, task: Task) -> Set[str]:
    """Pastas vazias já criadas no destino pela última execução (registro do incremental)."""
    try:
        value = read_json(manifest_path(paths, task)).get("empty_dirs")
    except (ConfigError, AttributeError):
        return set()
    return {d for d in value if isinstance(d, str)} if isinstance(value, list) else set()


def save_manifest(paths: AppPaths, task: Task, files: Dict[str, List[float]],
                  destination: Optional[str] = None, empty_dirs: Optional[List[str]] = None) -> None:
    data = {
        "format": 1,
        "app_version": VERSION,
        "task_id": task.id,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "files": files,
    }
    if destination is not None:
        data["destination"] = destination
    if empty_dirs:
        data["empty_dirs"] = empty_dirs
    write_json_atomic(manifest_path(paths, task), data)


def _changed(entry: FileEntry, previous: Optional[List[float]]) -> bool:
    if previous is None:
        return True
    return int(previous[0]) != entry.size or abs(float(previous[1]) - entry.mtime) > 1e-3


# --------------------------------------------------------------------------- #
# Execução
# --------------------------------------------------------------------------- #

class _Runner:
    def __init__(self, task: Task, conn: Connection, paths: AppPaths, password: Optional[str], logger: Logger,
                 transport_factory: Optional[Callable[[], Transport]] = None, db_password: Optional[str] = None):
        self.task = task
        self.conn = conn
        self.paths = paths
        self.log = logger
        self.password = password
        self.db_password = db_password
        self.factory = transport_factory or (lambda: create_transport(conn, password, paths.known_hosts))
        self.transport: Optional[Transport] = None
        self.result = RunResult()
        self.run_start = time.time()
        # 0.12: dia-mês-ano e hora sem ":" (o ":" não é aceito no Samba, no Windows e em alguns FTPs).
        # Duas execuções no mesmo minuto: a segunda ganha "-2" (_make_unique_run_id).
        self.run_id = datetime.fromtimestamp(self.run_start).strftime(RUN_ID_FORMAT)
        self.result.run_id = self.run_id
        self._dirs: Set[str] = set()
        self.empty_dirs: Set[str] = set()   # pastas vazias que estão no destino (vão para o registro)
        self.progress: Optional[Progress] = None   # 0.14: preenchido por run_task

    # -- rede -------------------------------------------------------------- #
    def connect(self) -> None:
        last: Optional[Exception] = None
        for attempt in range(1, RETRIES + 1):
            self.transport = self.factory()
            if self.progress is not None:
                self.transport.on_bytes = self.progress.add   # 0.14: bytes enviados contam no progresso
            try:
                self.transport.connect()
                self._dirs.clear()
                return
            except (AuthError, HostKeyUnknown, HostKeyMismatch):
                raise
            except TransportError as exc:
                last = exc
                self.log.warn(f"Tentativa {attempt}/{RETRIES} de conexão falhou: {exc}")
                if attempt < RETRIES:
                    time.sleep(RETRY_WAIT * attempt)
        raise last  # type: ignore[misc]

    def reconnect(self) -> None:
        self.disconnect()
        self.connect()

    def disconnect(self) -> None:
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass
            self.transport = None

    def with_retry(self, description: str, func: Callable[[], object]):
        for attempt in range(1, RETRIES + 1):
            try:
                return func()
            except InvalidPathError:
                raise
            except TransportError as exc:
                if attempt == RETRIES:
                    raise
                self.log.warn(f"{description}: tentativa {attempt}/{RETRIES} falhou ({exc}); tentando de novo")
                time.sleep(RETRY_WAIT * attempt)
                try:
                    self.reconnect()
                except TransportError as rexc:
                    self.log.warn(f"Reconexão falhou: {rexc}")

    def ensure_dir(self, remote_dir: str) -> None:
        if remote_dir and remote_dir not in self._dirs:
            self.transport.makedirs(remote_dir)
            self._dirs.add(remote_dir)

    def upload_verified(self, local: str, remote: str, size: int, mtime: float) -> Tuple[bool, str]:
        def do():
            self.ensure_dir(remote.rpartition("/")[0])
            self.transport.upload(local, remote, mtime)
            return check_file(size, mtime, self.transport.stat(remote), self.run_start)
        ok, reason = self.with_retry(f"Envio de {remote}", do)
        return ok, reason

    # -- tarefa ------------------------------------------------------------ #
    def _log_connection_warnings(self) -> None:
        if self.conn.type == "ftp":
            self.log.warn("FTP sem criptografia: usuário, senha e arquivos trafegam abertos pela rede")
        if self.conn.type == "ftps" and not self.conn.verify_cert:
            self.log.warn("FTPS sem validação do certificado do servidor: não protege contra servidor falso")

    def run(self) -> RunResult:
        if self.task.is_database:
            return self.run_database()
        t, log, r = self.task, self.log, self.result
        log.info(f"Tarefa: {t.name} (id {t.id})")
        log.info(f"Origens: {', '.join(t.sources)}")
        log.info(f"Conexão: {self.conn.name} | {self.conn.describe()}")
        kind = LABELS[t.backup_type]
        kind += f" {LABELS[t.archive_format]}" if t.backup_type == "compressed" else f" | {LABELS[t.mirror_mode]}"
        log.info(f"Tipo: {kind} | Modo: {LABELS[t.mode]}")
        if t.excludes:
            log.info(f"Itens ignorados: {', '.join(t.excludes)}")
        log.info("Apagar no destino o que sumiu da origem: " + ("SIM" if t.delete_removed else "não"))
        self._log_connection_warnings()

        log.section("Varredura das origens")
        empty: List[str] = []
        entries, problems = scan_sources(t, log, skip_dirs=self.paths.skip_dirs, empty_dirs=empty)
        if t.backup_type == "mirror" and t.mirror_mode == "overwrite" and not self.base \
                and any(split_source(s)[1] for s in t.sources):
            entries, empty = self._drop_foreign_names(entries, empty, problems)
        for p in problems:
            log.error(p)
            r.errors.append(p)
        r.scanned = len(entries)
        total = sum(e.size for e in entries)
        log.info(f"{len(entries)} arquivo(s) encontrado(s), {human_size(total)}"
                 + (f" e {len(empty)} pasta(s) vazia(s)" if empty else ""))

        dest_key = task_destination_key(t, self.conn)
        previous = load_manifest(self.paths, t, dest_key)
        if previous is None and manifest_path(self.paths, t).exists():
            log.warn("O destino da tarefa mudou desde a última execução (conexão, pasta da tarefa ou "
                     "organização das pastas): o registro anterior não vale para o novo destino, "
                     "então tudo será enviado")
        current = {e.rel: e for e in entries}
        done_dirs = load_manifest_dirs(self.paths, t) if previous is not None else set()
        if t.mode == "incremental":
            self.empty_dirs = done_dirs & set(empty)
            new_dirs = [d for d in empty if d not in done_dirs]
        else:
            new_dirs = list(empty)
        if t.mode == "incremental" and previous is None:
            log.warn("Sem registro de execução anterior: esta execução incremental vai enviar tudo")
        if t.mode == "incremental" and previous is not None:
            to_send = [e for e in entries if _changed(e, previous.get(e.rel))]
        else:
            to_send = list(entries)
        r.unchanged = len(entries) - len(to_send)
        removed = sorted(set(previous or {}) - set(current))
        r.removed_in_source = len(removed)
        r.to_send = len(to_send)
        log.info(f"A enviar: {len(to_send)} arquivo(s), {human_size(sum(e.size for e in to_send))}"
                 + (f" | sem alteração: {r.unchanged}" if t.mode == "incremental" else "")
                 + (f" | pastas vazias novas: {len(new_dirs)}" if new_dirs else ""))
        if removed:
            log.info(f"{len(removed)} arquivo(s) não existem mais na origem")

        handle_removed = bool(removed) and t.delete_removed and t.backup_type == "mirror" \
            and t.mirror_mode in ("overwrite", "history")
        keep_removed: Set[str] = set()
        if handle_removed:
            blocked = ""
            if problems:
                blocked = "houve erros ao ler as origens (pasta ausente, desmontada ou sem permissão)"
            elif previous and len(removed) >= MAX_DELETE_MIN and len(removed) > MAX_DELETE_RATIO * len(previous):
                blocked = (f"{len(removed)} de {len(previous)} arquivos sumiram da origem de uma vez "
                           "(possível disco desmontado ou erro); confira a origem")
            if blocked:
                log.warn(f"Remoção no destino SUSPENSA nesta execução: {blocked}. Nada foi apagado.")
                r.errors.append(f"Remoção no destino suspensa: {blocked}")
                handle_removed = False
                keep_removed = set(removed)  # continuam no registro para a próxima execução decidir
        self._allow_delete = handle_removed
        self._previous = previous or {}
        # Espelho único (B e C): confere se algum arquivo sumiu do destino para reenviá-lo.
        sending = {e.rel for e in to_send}
        unchanged = [e for e in entries if e.rel not in sending] if t.mode == "incremental" else []
        check_dest = t.backup_type == "mirror" and t.mirror_mode in ("overwrite", "history") and bool(unchanged)
        if not to_send and not new_dirs and not handle_removed and not check_dest:
            r.status = "nothing" if not r.errors else "partial"
            self._save_manifest(previous, current, set(), keep_removed)
            return r

        log.section("Conexão com o destino")
        self.connect()
        log.ok(f"Conectado a {self.conn.describe()}")
        self.with_retry("Consulta do destino", self._make_unique_run_id)
        if check_dest:
            missing = self.with_retry("Conferência do destino", lambda: self._missing_in_dest(unchanged))
            if missing:
                to_send = to_send + missing
                r.missing_in_dest = len(missing)
                r.unchanged -= len(missing)
                r.to_send = len(to_send)
            else:
                log.ok(f"Destino conferido: os {len(unchanged)} arquivo(s) sem alteração continuam lá")
            if not to_send and not new_dirs and not handle_removed:
                r.status = "nothing" if not r.errors else "partial"
                self._save_manifest(previous, current, set(), keep_removed)
                return r

        verified: Set[str] = set()
        if t.backup_type == "compressed":
            verified = self.run_compressed(to_send, new_dirs, empty)
            if removed:
                log.info("No compactado, os arquivos apagados na origem apenas não entram nos próximos pacotes")
        else:
            verified = self.run_mirror(to_send)
            self.create_empty_dirs(new_dirs)
            if removed:
                self.handle_removed(removed)

        self._save_manifest(previous, current, verified, keep_removed)
        r.verified = len(verified)
        r.failed = len(to_send) - len(verified)
        if r.failed == 0 and not r.errors:
            r.status = "ok"
        elif r.verified == 0 and r.to_send > 0:
            r.status = "failed"
        else:
            r.status = "partial"
        return r

    # -- banco de dados (0.8) ---------------------------------------------- #
    def run_database(self) -> RunResult:
        """Copia cada banco para um .sql.zip, confere, envia e verifica no destino."""
        from . import database as db
        t, log, r = self.task, self.log, self.result
        params = db.params_for(t, self.db_password or "")
        log.info(f"Tarefa: {t.name} (id {t.id})")
        log.info(f"Banco de dados: {params.label}")
        log.info(f"Bancos: {db.describe_selection(t.db_selection, t.db_names)}")
        log.info(f"Conexão: {self.conn.name} | {self.conn.describe()}")
        log.info("Arquivos: um .sql.zip por banco (cópia completa a cada execução)")
        self._log_connection_warnings()

        log.section("Banco de dados")
        if not self.db_password:
            return self._db_stop("a senha do banco não foi encontrada no cofre: edite a tarefa e informe a senha")
        self.paths.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._remove_db_leftovers()
        try:
            tools = db.find_tools(t.db_engine)
            version = db.tool_version(tools)
            log.info(f"Programa de cópia: {version}")
            info = db.server_info(params, tools, self.paths.tmp_dir)
            problem = db.version_problem(t.db_engine, version, info)
            if problem:
                raise db.DatabaseError(problem)
        except db.DatabaseError as exc:
            return self._db_stop(str(exc))
        log.ok(f"Login no banco: OK (servidor {info.version})")
        if info.skipped:
            log.warn(f"{info.skipped} banco(s) com nome que não é UTF-8 válido não podem ser copiados")
        names, missing = db.select_databases(t.db_selection, t.db_names, info)
        for name in missing:
            self._fail(f"O banco {name} (escolhido na tarefa) não existe mais no servidor")
        r.scanned = r.to_send = len(names)
        if not names:
            if r.errors:
                r.status = "failed"
            else:
                log.warn("O servidor não tem bancos para copiar (além dos internos do banco)")
                r.status = "nothing"
            return r
        log.info(f"{len(names)} banco(s) a copiar: {', '.join(names)}")
        for name in names:
            if info.non_innodb.get(name):
                log.warn(f"O banco {name} tem {info.non_innodb[name]} tabela(s) que não são InnoDB (ex.: MyISAM): "
                         "a cópia delas só fica consistente se ninguém gravar nelas durante o backup")

        # Espaço em disco: o .zip de cada banco é gerado em tmp/ antes do envio (um banco por vez).
        reserve = db.disk_reserve(self.paths.tmp_dir)
        free = shutil.disk_usage(str(self.paths.tmp_dir)).free
        if free <= reserve:
            return self._db_stop(f"espaço livre insuficiente em {self.paths.tmp_dir}: {human_size(free)} livres "
                                 f"(a ferramenta mantém pelo menos {human_size(reserve)} livres para não encher o disco)")
        biggest = max((max(info.databases.get(n, 0), 0) for n in names), default=0)
        if biggest > free - reserve:
            log.warn(f"Pode faltar espaço: o maior banco ocupa {human_size(biggest)} e há {human_size(free)} livres "
                     f"em {self.paths.tmp_dir} (a cópia compactada costuma ser bem menor que o banco)")
        else:
            log.ok(f"Espaço livre em {self.paths.tmp_dir}: {human_size(free)}")

        log.section("Conexão com o destino")
        self.connect()
        log.ok(f"Conectado a {self.conn.describe()}")
        self.with_retry("Consulta do destino", self._make_unique_run_id)
        self.disconnect()   # a cópia de um banco pode demorar: reconecta só para enviar
        r.location = self.base

        labels = db.file_labels(names)
        for n, name in enumerate(names):
            label = labels[name]
            archive = f"{self.run_name}_{label}.sql.zip"
            remote = self._join(archive)
            local = self.paths.tmp_dir / f"{t.id}_{self.run_id}_{label}.sql.zip"
            log.section(f"Banco {name}")
            if self.progress is not None:
                # um trecho por banco; dentro dele, só o envio do .sql.zip avança (a cópia não tem tamanho final)
                self.progress.stage(f"banco {n + 1} de {len(names)}", 0, 100.0 * n / len(names),
                                    100.0 * n / len(names))
            started = time.time()
            try:
                local.unlink()   # sobra de uma execução interrompida (pasta pessoal, só do usuário)
            except OSError:
                pass
            try:
                dumped = db.dump_to_zip(params, tools, name, local, f"{label}.sql", datetime.now(),
                                        self.paths.tmp_dir, reserve)
            except db.DatabaseError as exc:
                self._fail(f"Banco {name}: {exc}")
                continue
            try:
                for w in dumped.warnings:
                    log.warn(f"Aviso do {tools.name}: {w}")
                log.ok(f"Cópia gerada e conferida em {human_duration(time.time() - started)}: "
                       f"{human_size(dumped.sql_bytes)} de SQL, {human_size(dumped.zip_bytes)} compactado "
                       "(fim da cópia encontrado e zip íntegro)")
                st = local.stat()
                if self.progress is not None:
                    self.progress.stage(f"banco {n + 1} de {len(names)}", st.st_size, 100.0 * n / len(names),
                                        100.0 * (n + 1) / len(names))
                try:
                    self.connect()
                except TransportError as exc:
                    self.disconnect()
                    self._fail(f"{archive}: não foi possível conectar ao destino ({exc})")
                    rest = names[n + 1:]
                    if rest:
                        self._fail(f"Destino inacessível: {len(rest)} banco(s) não foram copiados ({', '.join(rest)})")
                    break
                try:
                    ok, reason = self.upload_verified(str(local), remote, st.st_size, st.st_mtime)
                except TransportError as exc:
                    self._fail(f"{archive}: falha ao enviar ({exc})")
                    continue
                finally:
                    self.disconnect()
                if not ok:
                    self._fail(f"{archive}: verificação falhou ({reason})")
                    continue
                r.verified += 1
                r.bytes_sent += st.st_size
                log.ok(f"{remote} enviado e verificado ({human_size(st.st_size)}; {reason})")
            finally:
                try:
                    local.unlink()
                except OSError:
                    pass
        r.failed = r.to_send - r.verified
        if r.verified == r.to_send and not r.errors:
            r.status = "ok"
        elif r.verified == 0:
            r.status = "failed"
        else:
            r.status = "partial"
        return r

    def _remove_db_leftovers(self) -> None:
        """Apaga cópias de banco que sobraram em tmp/ de uma execução derrubada (kill, desligamento): cada uma
        é um banco inteiro sem criptografia. A trava da tarefa garante que nenhuma outra execução dela está ativa;
        o "_" depois do id separa as tarefas (ids só têm letras minúsculas, números e "-")."""
        for old in self.paths.tmp_dir.glob(f"{self.task.id}_*.sql.zip"):
            try:
                old.unlink()
            except OSError:
                pass

    def _db_stop(self, message: str) -> RunResult:
        self._fail(message)
        self.result.status = "failed"
        return self.result

    def _missing_in_dest(self, expected: List[FileEntry]) -> List[FileEntry]:
        """Lista o espelho no destino (uma consulta por pasta) e devolve o que sumiu de lá."""
        by_dir: Dict[str, List[FileEntry]] = {}
        for e in expected:
            by_dir.setdefault(self._mirror_path(e.rel).rpartition("/")[0], []).append(e)
        missing: List[FileEntry] = []
        for remote_dir, files in sorted(by_dir.items()):
            present = {x.name for x in self.transport.listdir(remote_dir) if not x.is_dir}
            for e in files:
                if e.rel.rpartition("/")[2] not in present:
                    missing.append(e)
        if missing:
            self.log.section("Arquivos que sumiram do destino")
            for e in missing:
                self.log.warn(f"{e.rel} sumiu do destino; será enviado novamente")
        return missing

    def _make_unique_run_id(self) -> None:
        """Evita reaproveitar o nome de uma execução anterior (0.12: duas execuções no mesmo minuto)."""
        names = {e.name for e in self.transport.listdir(self.base)}
        names |= {e.name for e in self.transport.listdir(self._join(VERSIONS_DIR))}
        base, n = self.run_id, 2
        while any(nm == self.run_name or nm.startswith(self.run_name + "_") for nm in names):
            self.run_id = f"{base}-{n}"
            n += 1
        self.result.run_id = self.run_id

    def _drop_foreign_names(self, entries: List[FileEntry], empty: List[str],
                            problems: List[str]) -> Tuple[List[FileEntry], List[str]]:
        """0.12 (revisão): modo B direto na pasta da conexão com origem "pasta/*": o que estiver dentro da pasta com
        o nome de algo da ferramenta ou de outra tarefa (ex.: Origem/, _versoes/, "outra_18-12-2026_11h19m_completo.zip"
        ou a pasta de outra tarefa) não é enviado, para não sobrescrever o backup de outra tarefa. Vira erro, o que
        também suspende "Apagar no destino" nesta execução."""
        own = {n.lower() for n in _root_names(self.task.sources) if n}
        reserved = reserved_top_names(self.task, self.conn, self.paths) - own
        blocked: Set[str] = set()

        def foreign(rel: str) -> bool:
            top = rel.split("/", 1)[0]
            if top.lower() in reserved or _FOREIGN_RUN_RE.search(top):
                blocked.add(top)
                return True
            return False

        entries = [e for e in entries if not foreign(e.rel)]
        empty = [d for d in empty if not foreign(d)]
        for top in sorted(blocked):
            problems.append(f"{top}: não enviado; o nome é da ferramenta ou de outra tarefa neste destino e o "
                            "arquivo de lá seria sobrescrito (renomeie na origem ou ligue a pasta da tarefa)")
        return entries, empty

    # -- organização no destino --------------------------------------------- #
    @property
    def base(self) -> str:
        """Pasta da tarefa no destino ("" = direto na pasta da conexão)."""
        return self.task.dest_folder()

    @property
    def run_name(self) -> str:
        """Nome da execução (pasta do modo A, compactado, _versoes). Sem pasta da tarefa,
        leva o id da tarefa na frente para não misturar com outras tarefas na mesma pasta."""
        return self.run_id if self.base else f"{self.task.id}_{self.run_id}"

    def _join(self, *parts: str) -> str:
        return "/".join(p for p in (self.base, *parts) if p)

    def _save_manifest(self, previous, current: Dict[str, FileEntry], verified: Set[str], keep: Set[str]) -> None:
        """Grava o registro: arquivos verificados agora + os que não mudaram.

        Arquivos com falha mantêm o valor anterior para serem reenviados na próxima vez.
        `keep`: arquivos que sumiram da origem mas cuja remoção foi suspensa.
        """
        previous = previous or {}
        files: Dict[str, List[float]] = {rel: previous[rel] for rel in keep if rel in previous}
        for rel, e in current.items():
            if rel in verified:
                files[rel] = [e.size, e.mtime]
            elif rel in previous:
                files[rel] = previous[rel]
        save_manifest(self.paths, self.task, files, task_destination_key(self.task, self.conn), sorted(self.empty_dirs))

    # -- compactado -------------------------------------------------------- #
    def run_compressed(self, to_send: List[FileEntry], new_dirs: List[str], empty: List[str]) -> Set[str]:
        t, log, r = self.task, self.log, self.result
        ext = "zip" if t.archive_format == "zip" else "tar.gz"
        kind = "completo" if t.mode == "full" else "incremental"
        archive_name = f"{self.run_name}_{kind}.{ext}"
        local = self.paths.tmp_dir / f"{t.id}_{self.run_id}_{kind}.{ext}"
        remote = self._join(archive_name)
        r.location = remote
        self.paths.tmp_dir.mkdir(parents=True, exist_ok=True)

        log.section(f"Gerando o compactado {archive_name}")
        prog = self.progress
        if prog is not None:
            prog.stage("compactando", sum(e.size for e in to_send), 0.0, 50.0)
        included: Dict[str, int] = {}
        try:
            if ext == "zip":
                with zipfile.ZipFile(local, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True,
                                     strict_timestamps=False) as zf:
                    for d in new_dirs:
                        zf.writestr(zipfile.ZipInfo(d + "/", time.localtime()[:6]), "")
                    for e in to_send:
                        try:
                            # lido pelo descritor aberto sem sair da pasta da origem (open_source, 0.9)
                            fh, st = open_source(e)
                            with fh, zf.open(_zip_info(e.rel, st), "w") as dst:
                                shutil.copyfileobj(CountingReader(fh, prog.add if prog else None), dst, 1024 * 1024)
                            included[e.rel] = st.st_size
                        except OSError as exc:
                            self._fail(f"{e.rel}: não foi possível ler o arquivo ({exc.strerror})")
            else:
                with tarfile.open(local, "w:gz") as tf:
                    for d in new_dirs:
                        info = tarfile.TarInfo(d)
                        info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
                        tf.addfile(info)
                    for e in to_send:
                        try:
                            fh, st = open_source(e)
                            with fh:
                                tf.addfile(tf.gettarinfo(arcname=e.rel, fileobj=fh),
                                           CountingReader(fh, prog.add if prog else None))
                            included[e.rel] = st.st_size
                        except OSError as exc:
                            self._fail(f"{e.rel}: não foi possível ler o arquivo ({exc.strerror})")

            if not included and not new_dirs:
                self._fail("Nenhum arquivo pôde ser incluído no compactado")
                return set()
            ok, reason = check_archive_members(str(local), t.archive_format, included)
            if not ok:
                self._fail(f"Compactado inválido: {reason}")
                return set()
            log.ok(f"Compactado gerado: {len(included)} arquivo(s)"
                   + (f" e {len(new_dirs)} pasta(s) vazia(s)" if new_dirs else "")
                   + f", {human_size(local.stat().st_size)} ({reason})")

            log.section("Envio e verificação")
            st = local.stat()
            if prog is not None:
                prog.stage("enviando", st.st_size, 50.0, 100.0)
            try:
                ok, reason = self.upload_verified(str(local), remote, st.st_size, st.st_mtime)
            except TransportError as exc:
                self._fail(f"{archive_name}: falha ao enviar ({exc})")
                return set()
            if not ok:
                self._fail(f"{archive_name}: verificação falhou ({reason})")
                return set()
            r.bytes_sent += st.st_size
            log.ok(f"{remote} enviado e verificado ({human_size(st.st_size)}; {reason})")
            self.empty_dirs |= set(new_dirs)
            return set(included)
        finally:
            try:
                local.unlink()
            except OSError:
                pass

    # -- espelhado --------------------------------------------------------- #
    def _mirror_path(self, rel: str) -> str:
        if self.task.mirror_mode == "per_run":
            return self._join(self.run_name, rel)
        if self.task.mirror_mode == "overwrite":
            return self._join(rel)          # 0.10: o modo B grava direto no destino
        return self._join(MIRROR_DIR, rel)

    def _version_path(self, rel: str) -> str:
        return self._join(VERSIONS_DIR, self.run_name, rel)

    def run_mirror(self, to_send: List[FileEntry]) -> Set[str]:
        t, log, r = self.task, self.log, self.result
        r.location = (self._join(self.run_name) if t.mirror_mode == "per_run" else
                      self._join(MIRROR_DIR) if t.mirror_mode == "history" else self.base)
        log.section(f"Envio e verificação ({len(to_send)} arquivo(s)) para {r.location or 'a pasta da conexão'}")
        if self.progress is not None:
            self.progress.stage("enviando", sum(e.size for e in to_send))
        verified: Set[str] = set()
        for e in to_send:
            try:
                fh, st = open_source(e)   # 0.9: aberto sem sair da pasta da origem; o envio lê deste descritor
            except OSError as exc:
                self._fail(f"{e.rel}: não foi possível ler o arquivo ({exc.strerror})")
                continue
            e.size, e.mtime = st.st_size, st.st_mtime
            remote = self._mirror_path(e.rel)
            try:
                with fh:
                    if t.mirror_mode == "history":
                        self.with_retry(f"Histórico de {e.rel}",
                                        lambda e=e, remote=remote: self._archive_old(e, remote))
                    ok, reason = self.upload_verified(opened_path(fh, e.source), remote, e.size, e.mtime)
            except TransportError as exc:
                self._fail(f"{e.rel}: falha ao enviar ({exc})")
                continue
            except (OSError, ValueError) as exc:
                self._fail(f"{e.rel}: erro ao enviar ({exc.__class__.__name__}: {exc})")
                continue
            if ok:
                verified.add(e.rel)
                r.bytes_sent += e.size
                log.ok(f"{e.rel} enviado e verificado ({human_size(e.size)})")
            else:
                self._fail(f"{e.rel}: verificação falhou ({reason})")
        return verified

    def create_empty_dirs(self, new_dirs: List[str]) -> None:
        """Cria no destino as pastas vazias da origem (0.5)."""
        if not new_dirs:
            return
        self.log.section(f"Pastas vazias ({len(new_dirs)})")
        for d in new_dirs:
            remote = self._mirror_path(d)
            try:
                self.with_retry(f"Criação da pasta {d}", lambda remote=remote: self.ensure_dir(remote))
                parent, _, name = remote.rpartition("/")
                if not any(e.is_dir and e.name == name for e in self.transport.listdir(parent)):
                    raise TransportError("a pasta não aparece no destino")
            except TransportError as exc:
                self._fail(f"{d}/: não foi possível criar a pasta vazia no destino ({exc})")
                continue
            self.empty_dirs.add(d)
            self.log.ok(f"{d}/ pasta vazia criada no destino")

    def _archive_old(self, e: FileEntry, remote: str) -> None:
        """Modo C: antes de sobrescrever, move a versão antiga para _versoes/."""
        old = self.transport.stat(remote)
        if old is None:
            return
        same, _ = check_file(e.size, e.mtime, old, float("inf"))
        if same:
            return  # igual ao que vai ser enviado: não precisa guardar cópia
        dest = self._version_path(e.rel)
        self.transport.rename(remote, dest)
        self.log.info(f"Versão anterior de {e.rel} guardada em {dest}")

    def handle_removed(self, removed: List[str]) -> None:
        t, log, r = self.task, self.log, self.result
        if not getattr(self, "_allow_delete", False):
            shown = removed[:MAX_LISTED]
            log.section("Arquivos que não existem mais na origem (mantidos no destino)")
            for rel in shown:
                log.info(rel)
            if len(removed) > len(shown):
                log.info(f"... e mais {len(removed) - len(shown)}")
            return
        log.section("Arquivos apagados na origem (opção de apagar no destino ATIVADA)")
        previous = getattr(self, "_previous", {})
        for rel in removed:
            remote = self._mirror_path(rel)
            expected = previous.get(rel)

            def act(rel=rel, remote=remote, expected=expected) -> str:
                # Só mexe no arquivo que esta tarefa enviou: sem a pasta da tarefa, outra tarefa da
                # mesma conexão pode ter gravado no mesmo caminho (origens com o mesmo nome).
                st = self.transport.stat(remote)
                if st is None:
                    return "absent"
                if expected is None or st.size != int(expected[0]):
                    return "foreign"
                if t.mirror_mode == "history":
                    self.transport.rename(remote, self._version_path(rel))
                else:
                    self.transport.remove(remote)
                return "done"

            try:
                outcome = self.with_retry(f"Remoção de {rel}", act)
            except TransportError as exc:
                self._fail(f"{rel}: não foi possível remover do destino ({exc})")
                continue
            if outcome == "foreign":
                log.warn(f"{rel} NÃO foi removido do destino: o arquivo lá é diferente do enviado por esta "
                         "tarefa (pode ser de outra tarefa na mesma pasta ou ter sido alterado)")
                continue
            if t.mirror_mode == "history":
                log.warn(f"{rel} removido do espelho e guardado em {self._version_path(rel)}")
            else:
                log.warn(f"{rel} apagado do destino")
            r.removed_in_dest += 1

    def _fail(self, message: str) -> None:
        self.log.error(message)
        self.result.errors.append(message)

    def close(self) -> None:
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# Situação da última execução (tela inicial do menu, 0.6)
# --------------------------------------------------------------------------- #

class Progress:
    """0.14: progresso da execução em `estado/<id>.progress.json`, lido pelo menu ("Em andamento - 10%") e pelo
    Detalhar (previsão de término). Gravado no máximo a cada segundo; nunca atrapalha o backup.

    O percentual é o da etapa de trabalho atual, mapeado num trecho do total: espelhado = envio (0 a 100%);
    compactado = compactação (0 a 50%) e envio (50 a 100%); banco = um trecho por banco."""

    INTERVAL = 1.0

    def __init__(self, paths: AppPaths, task: Task, started: float):
        self.path = paths.state_dir / f"{task.id}.progress.json"
        self.started = started
        self.work_started: Optional[float] = None   # início da 1ª etapa com tamanho conhecido
        self.phase = "preparando"
        self.total = 0
        self.done = 0
        self.lo, self.hi = 0.0, 100.0
        self._saved = 0.0
        self.save(force=True)

    def stage(self, phase: str, total: int, lo: float = 0.0, hi: float = 100.0) -> None:
        if self.work_started is None:
            self.work_started = time.time()
        self.phase, self.total, self.done, self.lo, self.hi = phase, max(int(total), 0), 0, lo, hi
        self.save(force=True)

    def add(self, n: int) -> None:
        self.done += n
        self.save()

    @property
    def percent(self) -> Optional[float]:
        if self.work_started is None:
            return None
        frac = min(self.done / self.total, 1.0) if self.total > 0 else 1.0
        return round(self.lo + (self.hi - self.lo) * frac, 1)

    def save(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._saved < self.INTERVAL:
            return
        self._saved = now
        try:
            write_json_atomic(self.path, {"phase": self.phase, "percent": self.percent, "started": self.started,
                                          "work_started": self.work_started, "updated": now})
        except OSError:
            pass

    def clear(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


def run_progress(paths: AppPaths, task: Task, now: Optional[float] = None) -> Optional[Dict[str, object]]:
    """0.14: progresso de uma execução em andamento: {"phase", "percent" (None = preparando), "eta" (segundos
    que faltam, ou None)}. None se a tarefa não está executando agora."""
    st = last_run_status(paths, task)
    if not st or st[0] != "running":
        return None
    try:
        data = read_json(paths.state_dir / f"{task.id}.progress.json")
    except ConfigError:
        return {"phase": "preparando", "percent": None, "eta": None}
    now = time.time() if now is None else now
    pct = data.get("percent") if isinstance(data, dict) else None
    pct = float(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) and 0 <= pct <= 100 else None
    work = data.get("work_started") if isinstance(data, dict) else None
    eta = None
    if isinstance(work, bool) or not isinstance(work, (int, float)) or not (-1 < work < 32503680000):
        work = None   # arquivo corrompido (ex.: inteiro enorme, que nem cabe em float)
    if pct is not None and pct >= 1 and work is not None and _valid_time(float(work)):
        elapsed = max(now - float(work), 0.0)
        eta = elapsed * (100 - pct) / pct
    phase = data.get("phase") if isinstance(data, dict) else None
    return {"phase": phase if isinstance(phase, str) else "", "percent": pct, "eta": eta}


def progress_label(info: Optional[Dict[str, object]]) -> str:
    """"Em andamento - 10%" ou "Em andamento - preparando"."""
    pct = info.get("percent") if info else None
    return f"Em andamento - {int(pct)}%" if isinstance(pct, (int, float)) else "Em andamento - preparando"


RUN_STATUS = {"ok": "Concluída", "nothing": "Concluída", "running": "Em andamento",
              "partial": "Erro", "failed": "Erro", "interrupted": "Erro"}


def status_path(paths: AppPaths, task: Task) -> Path:
    return paths.state_dir / f"{task.id}.status.json"


def _save_run_status(paths: AppPaths, task: Task, status: str, started: float,
                     finished: Optional[float] = None) -> None:
    try:
        write_json_atomic(status_path(paths, task), {"status": status, "started": started, "finished": finished})
    except OSError:
        pass  # a situação é só informativa: nunca atrapalha o backup


def last_run_status(paths: AppPaths, task: Task) -> Optional[Tuple[str, float]]:
    """(situação, horário) da última execução, ou None se nunca rodou. Situações: as de RunResult,
    "running" (em execução agora) e "interrupted" (o processo terminou sem concluir)."""
    try:
        data = read_json(status_path(paths, task))
        status, started = str(data["status"]), float(data["started"])
        finished = data.get("finished")
    except (ConfigError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    if status not in RUN_STATUS or not _valid_time(started):
        return None
    if status == "running":
        # Só consulta a trava (sem tomá-la): a tela inicial não pode atrapalhar o agendador.
        if TaskLock(paths.state_dir / f"{task.id}.lock").held_elsewhere():
            return "running", started      # a trava está com outro processo: ainda executando
        return "interrupted", started
    if (isinstance(finished, (int, float)) and not isinstance(finished, bool) and -1 < finished < 32503680000
            and _valid_time(float(finished))):
        return status, float(finished)
    return status, started


def _valid_time(value: float) -> bool:
    """Horário utilizável na tela (o arquivo pode estar corrompido: NaN, infinito, ano absurdo)."""
    return math.isfinite(value) and 0 <= value < 32503680000  # até o ano 3000


def run_task(task: Task, conn: Connection, paths: AppPaths, password: Optional[str], logger: Logger,
             transport_factory: Optional[Callable[[], Transport]] = None,
             db_password: Optional[str] = None, started_by: str = "") -> RunResult:
    """Executa a tarefa e grava tudo no log. Nunca lança exceção de rede: ela vira status 'failed'.
    `db_password`: senha do banco (tarefas de banco de dados, 0.8).
    `started_by`: quem pediu a execução (0.9: nome do usuário ou "agendador"), registrado no log."""
    paths.ensure()
    if password:
        logger.add_secret(password)
    if db_password:
        logger.add_secret(db_password)
    lock = TaskLock(paths.state_dir / f"{task.id}.lock")
    lock.acquire()
    started = time.time()
    _save_run_status(paths, task, "running", started)
    logger.start(f'Execução da tarefa "{task.name}" (id {task.id})')   # 0.12: id para Tarefas > Logs
    if started_by:
        logger.info(f"Executada por: {started_by}")
    runner = _Runner(task, conn, paths, password, logger, transport_factory, db_password)
    runner.progress = Progress(paths, task, started)
    result = runner.result
    try:
        result = runner.run()
    except KeyboardInterrupt:
        # Ctrl+C no meio da execução: registra como falha (antes ficava "concluído") e devolve ao menu.
        result.status = "failed"
        result.errors.append("Execução interrompida pelo usuário (Ctrl+C)")
        logger.error("Execução interrompida pelo usuário (Ctrl+C)")
        raise
    except (TransportError, OSError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        result.status = "failed"
        text = f"Execução interrompida: {detail}"
        logger.error(text)
        result.errors.append(text)
    except Exception as exc:  # erro inesperado: registra e marca como falha, sem esconder o tipo
        result.status = "failed"
        text = f"Erro inesperado ({exc.__class__.__name__}): {exc}"
        logger.error(text)
        result.errors.append(text)
    finally:
        runner.close()
        summary = (f"{result.label} | verificados {result.verified} de {result.to_send}"
                   f" | erros {len(result.errors)}"
                   f" | enviados {human_size(result.bytes_sent)}")
        if result.removed_in_dest:
            summary += f" | removidos do destino {result.removed_in_dest}"
        if result.missing_in_dest:
            summary += f" | reenviados (sumiram do destino) {result.missing_in_dest}"
        logger.finish(summary)
        _save_run_status(paths, task, result.status, started, time.time())
        runner.progress.clear()
        lock.release()
    return result


# --------------------------------------------------------------------------- #
# Conferência de um destino (usada quando a conexão de uma tarefa muda)
# --------------------------------------------------------------------------- #

@dataclass
class DestinationCheck:
    kind: str                 # "mirror" (espelho único B/C) ou "runs" (compactado / espelhado A)
    expected: int = 0         # espelho: arquivos da origem
    present: int = 0          # espelho: quantos já estão no destino
    runs: int = 0             # compactado / A: backups anteriores encontrados no destino

    @property
    def complete(self) -> bool:
        return self.present >= self.expected if self.kind == "mirror" else self.runs > 0

    def describe(self) -> str:
        if self.kind == "mirror":
            if self.expected == 0:
                return "a origem não tem arquivos para copiar"
            if self.present == self.expected:
                return f"o destino já tem todos os {self.expected} arquivo(s) da tarefa"
            if self.present == 0:
                return f"o destino não tem nenhum dos {self.expected} arquivo(s) da tarefa"
            return f"o destino tem {self.present} de {self.expected} arquivo(s) da tarefa"
        if self.runs:
            return f"o destino já tem {self.runs} backup(s) desta tarefa"
        return "o destino não tem nenhum backup desta tarefa"


class _QuietLogger(Logger):
    """Logger que não grava nada (a conferência não é uma execução)."""

    def _write(self, lines):  # noqa: D401
        pass


def check_destination(task: Task, conn: Connection, paths: AppPaths, password: Optional[str],
                      transport_factory: Optional[Callable[[], Transport]] = None) -> DestinationCheck:
    """Confere se o destino da conexão já tem os arquivos/backups da tarefa. Lança TransportError."""
    quiet = _QuietLogger(paths.logs_dir)
    runner = _Runner(task, conn, paths, password, quiet, transport_factory)
    transport = runner.factory()
    runner.transport = transport
    try:
        transport.connect()
        if not task.is_database and task.backup_type == "mirror" and task.mirror_mode in ("overwrite", "history"):
            entries, _ = scan_sources(task, quiet, skip_dirs=paths.skip_dirs)
            missing = runner._missing_in_dest(entries) if entries else []
            return DestinationCheck("mirror", expected=len(entries), present=len(entries) - len(missing))
        names = transport.listdir(runner.base)
        prefix = "" if runner.base else f"{task.id}_"
        # nome da execução logo depois do prefixo, no formato novo (0.12) ou no antigo
        mine = [(e, m.group(0)) for e in names if e.name.startswith(prefix)
                for m in [RUN_ID_RE.match(e.name, len(prefix))] if m]
        if task.is_database:
            # um .sql.zip por banco: conta as execuções (data e hora no nome), não os arquivos
            runs = len({rid for e, rid in mine if not e.is_dir and e.name.endswith(".sql.zip")})
        elif task.backup_type == "compressed":
            runs = sum(1 for e, _ in mine if not e.is_dir and e.name.endswith((".zip", ".tar.gz")))
        else:
            runs = sum(1 for e, _ in mine if e.is_dir)
        return DestinationCheck("runs", runs=runs)
    finally:
        transport.close()
