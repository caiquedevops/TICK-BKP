"""Backup de bancos de dados (0.8): MySQL/MariaDB e PostgreSQL na própria máquina.

Usa os programas do próprio banco, que precisam estar instalados na máquina:
  - MySQL/MariaDB: mariadb-dump (ou mysqldump) e mariadb (ou mysql), pacote mariadb-client;
  - PostgreSQL: pg_dump e psql, pacote postgresql-client.

Cada banco vira um arquivo .sql.zip (o SQL vai direto do programa de cópia para o zip, sem ocupar o disco
duas vezes). A cópia só vale se o programa terminar sem erro, o fim da cópia aparecer no SQL e o zip
passar na conferência; depois o arquivo é enviado e verificado no destino como qualquer compactado.

Segurança:
  - a senha nunca vai na linha de comando (qualquer usuário da máquina a veria com `ps`). No MySQL/MariaDB
    vai num arquivo de opções entregue por um pipe (/dev/fd/N): nada é gravado em disco. No PostgreSQL vai
    na variável PGPASSWORD do processo (só o próprio usuário e o root leem o ambiente de um processo);
  - o servidor é sempre 127.0.0.1 (decisão da 0.8: banco na própria máquina);
  - nomes de bancos vêm do servidor e podem ter qualquer caractere. No MySQL vão depois de "--" (nunca viram
    opção do programa). No PostgreSQL vão na variável PGDATABASE: um nome como "host=outro dbname=x" passado
    como argumento seria lido como texto de conexão e mandaria a senha para outro servidor;
  - nenhum shell: os programas recebem uma lista de argumentos e um ambiente sem variáveis PG*/MYSQL*.

Contrato:
- find_tools(engine) -> Tools                                  DatabaseError se faltar algum programa
- tool_version(Tools) -> str
- server_info(DbParams, Tools, tmp_dir) -> ServerInfo          login, versão e bancos encontrados
- select_databases(seleção, nomes, ServerInfo) -> (bancos, faltando)
- check_dump(DbParams, Tools, banco, tmp_dir) -> None          lê só a estrutura (teste das permissões)
- dump_to_zip(DbParams, Tools, banco, arquivo, nome_no_zip, data, tmp_dir, reserva) -> DumpInfo
- file_labels(bancos) -> {banco: nome seguro para arquivo}
Erros: DatabaseError (mensagens sem senha).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from .config import DB_DEFAULT_PORTS, DB_HOST, LABELS

PACKAGES = {"mysql": "mariadb-client", "postgresql": "postgresql-client"}
# Bancos internos do MySQL/MariaDB: não aparecem para escolha e nunca entram em "todos".
MYSQL_SYSTEM = frozenset({"information_schema", "performance_schema", "sys", "mysql"})
# Linha que o programa de cópia grava no fim do SQL quando termina tudo.
END_MARKERS = {"mysql": b"-- Dump completed", "postgresql": b"-- PostgreSQL database dump complete"}

QUERY_TIMEOUT = 120         # segundos para login e consultas
CHECK_TIMEOUT = 600         # segundos para a leitura da estrutura de um banco (teste)
CHUNK = 1 << 20             # leitura do SQL em blocos de 1 MiB
TAIL = 8192                 # fim do SQL guardado para procurar a linha de conclusão
DISK_CHECK_EVERY = 32 << 20  # confere o espaço livre a cada 32 MiB de SQL


class DatabaseError(Exception):
    """Programa do banco ausente, login recusado, cópia com erro ou arquivo inválido."""


@dataclass
class DbParams:
    engine: str             # "mysql" ou "postgresql"
    port: int
    user: str
    password: str = field(repr=False)   # nunca aparece no repr (tracebacks, mensagens de depuração)
    host: str = DB_HOST

    @property
    def label(self) -> str:
        return f"{LABELS.get(self.engine, self.engine)} em {self.host}:{self.port} (usuário {self.user})"


def params_for(task, password: str) -> DbParams:
    return DbParams(task.db_engine, task.db_port or DB_DEFAULT_PORTS.get(task.db_engine, 0), task.db_user, password)


@dataclass
class Tools:
    dump: List[str]         # comando do programa de cópia (mariadb-dump, mysqldump ou pg_dump)
    client: List[str]       # comando do cliente (mariadb, mysql ou psql)
    name: str = ""          # nome do programa de cópia (para mensagens)


@dataclass
class ServerInfo:
    version: str = ""
    major: int = 0                                          # PostgreSQL: versão principal (ex.: 17)
    databases: Dict[str, int] = field(default_factory=dict)  # nome -> tamanho em bytes (-1 = sem acesso)
    non_innodb: Dict[str, int] = field(default_factory=dict)  # MySQL: tabelas que não são InnoDB, por banco
    skipped: int = 0                                         # nomes que não são UTF-8 válido (não copiados)


@dataclass
class DumpInfo:
    sql_bytes: int
    zip_bytes: int
    warnings: List[str] = field(default_factory=list)       # mensagens do programa numa cópia bem-sucedida


# --------------------------------------------------------------------------- #
# Programas do banco
# --------------------------------------------------------------------------- #

def find_tools(engine: str) -> Tools:
    """Encontra o programa de cópia e o cliente do banco no PATH."""
    if engine == "mysql":
        dump = shutil.which("mariadb-dump") or shutil.which("mysqldump")
        client = shutil.which("mariadb") or shutil.which("mysql")
        names = ("mariadb-dump", "mariadb")
    elif engine == "postgresql":
        dump, client = shutil.which("pg_dump"), shutil.which("psql")
        names = ("pg_dump", "psql")
    else:
        raise DatabaseError(f"tipo de banco desconhecido: {engine}")
    missing = [n for n, found in zip(names, (dump, client)) if not found]
    if missing:
        raise DatabaseError(f"os programas do {LABELS[engine]} não estão instalados nesta máquina (falta "
                            f"{' e '.join(missing)}). Peça ao administrador: sudo apt install {PACKAGES[engine]}")
    return Tools([dump], [client], os.path.basename(dump))


def tool_version(tools: Tools) -> str:
    """Primeira linha de "<programa de cópia> --version" (ex.: "pg_dump (PostgreSQL) 17.6")."""
    try:
        proc = subprocess.run(tools.dump + ["--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, env=_base_env(), timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return tools.name
    text = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    return text[0].strip()[:120] if text else tools.name


def _base_env() -> Dict[str, str]:
    """Ambiente dos programas do banco: sem variáveis que mudariam servidor, usuário ou senha
    (PGHOST, PGSERVICE, MYSQL_HOST...) e com mensagens em inglês, para a ferramenta reconhecer os erros
    (a explicação em português vem na frente)."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PG", "MYSQL", "MARIADB"))}
    if "LC_ALL" in env:
        env["LC_CTYPE"] = env.pop("LC_ALL")
    env["LC_MESSAGES"] = "C"
    return env


def _cnf_quote(value: str) -> str:
    """Valor entre aspas para o arquivo de opções do MySQL/MariaDB (\\ e " escapados)."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise DatabaseError("o usuário ou a senha do banco contém caracteres de controle (Tab, quebra de linha)")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mysql_options(params: DbParams) -> str:
    """Arquivo de opções com o login (lido só pelo programa, por um pipe)."""
    return ("[client]\n"
            f"user={_cnf_quote(params.user)}\n"
            f"password={_cnf_quote(params.password)}\n"
            f"host={params.host}\n"
            f"port={int(params.port)}\n"
            "protocol=TCP\n")


@contextmanager
def _option_file(text: str, tmp_dir: Optional[Path]) -> Iterator[Tuple[str, Tuple[int, ...]]]:
    """Entrega o arquivo de opções ao programa. Linux: por um pipe (/dev/fd/N), sem gravar nada em disco.
    Outros sistemas: arquivo temporário só do dono, apagado logo depois."""
    if os.name == "posix":
        r, w = os.pipe()
        try:
            os.write(w, text.encode("utf-8"))   # bem menor que o buffer do pipe: não trava
        finally:
            os.close(w)
        try:
            if os.path.exists(f"/dev/fd/{r}"):
                yield f"/dev/fd/{r}", (r,)
                return
        finally:
            os.close(r)
    fd, path = tempfile.mkstemp(prefix="tick-db-", suffix=".cnf", dir=str(tmp_dir) if tmp_dir else None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        yield path, ()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


@contextmanager
def _command(params: DbParams, program: List[str], args: List[str], database: Optional[str],
             tmp_dir: Optional[Path]) -> Iterator[Tuple[List[str], Dict[str, str], Tuple[int, ...]]]:
    """Monta (comando, ambiente, descritores) com o login fora da linha de comando."""
    env = _base_env()
    if params.engine == "mysql":
        with _option_file(mysql_options(params), tmp_dir) as (path, fds):
            # --defaults-file precisa ser a primeira opção; o nome do banco vem depois de "--" em `args`.
            yield program + [f"--defaults-file={path}"] + args, env, fds
        return
    env.update({"PGPASSWORD": params.password, "PGDATABASE": database or "postgres",
                "PGCONNECT_TIMEOUT": "15", "PGAPPNAME": "tick-bkp"})
    # --no-password: nunca para esperando uma senha digitada (no agendador não há ninguém para digitar).
    yield program + [f"--host={params.host}", f"--port={int(params.port)}", f"--username={params.user}",
                     "--no-password"] + args, env, ()


def explain(raw: bytes, params: DbParams) -> str:
    """Mensagem de erro do programa do banco, com uma explicação em português na frente."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    detail = " | ".join(lines[-4:])[:600] or "o programa não informou o motivo"
    low = text.lower()
    hint = ""
    if "(using password:" in low or "error 1045" in low or "password authentication failed" in low \
            or "no password supplied" in low or "authentication failed" in low:
        hint = "usuário ou senha recusados pelo banco"
    elif "can't connect" in low or "connection refused" in low or "could not connect" in low \
            or "is the server running" in low or "lost connection" in low:
        hint = f"o banco não respondeu em {params.host}:{params.port} (confira se ele está ligado e a porta)"
    elif "server version mismatch" in low:
        hint = ("o pg_dump é mais antigo que o servidor: instale o postgresql-client da mesma versão do "
                "servidor (ou mais nova)")
    elif "unknown database" in low or ("database" in low and "does not exist" in low):
        hint = "banco não encontrado no servidor"
    elif "permission denied" in low or "access denied" in low or "command denied" in low \
            or "insufficient privilege" in low:
        hint = "o usuário do banco não tem permissão para ler tudo (veja as permissões recomendadas no guia)"
    return f"{hint} ({detail})" if hint else detail


def _run(cmd: List[str], env: Dict[str, str], fds: Tuple[int, ...], timeout: int,
         params: DbParams) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, pass_fds=fds, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise DatabaseError(f"o banco não respondeu em {timeout} segundos") from None
    except OSError as exc:
        raise DatabaseError(f"não foi possível executar {os.path.basename(cmd[0])}: {exc.strerror}") from None
    if proc.returncode != 0:
        raise DatabaseError(explain(proc.stderr, params))
    return proc


# --------------------------------------------------------------------------- #
# Login e bancos do servidor
# --------------------------------------------------------------------------- #

# Nomes em hexadecimal: chegam intactos mesmo com quebra de linha, Tab ou acentos no nome.
_MYSQL_QUERY = (
    "SELECT CONCAT('v:', VERSION());"
    "SELECT CONCAT('d:', HEX(s.SCHEMA_NAME), ':', IFNULL(SUM(t.DATA_LENGTH + t.INDEX_LENGTH), 0), ':', "
    "IFNULL(SUM(t.TABLE_TYPE IN ('BASE TABLE', 'SYSTEM VERSIONED') AND t.ENGINE IS NOT NULL "
    "AND t.ENGINE <> 'InnoDB'), 0)) "
    "FROM information_schema.SCHEMATA s LEFT JOIN information_schema.TABLES t "
    "ON t.TABLE_SCHEMA = s.SCHEMA_NAME GROUP BY s.SCHEMA_NAME;")
_PG_QUERY = (
    "SELECT 'v:' || current_setting('server_version_num') || ':' || current_setting('server_version') "
    "UNION ALL "
    "SELECT 'd:' || encode(convert_to(datname::text, 'UTF8'), 'hex') || ':' || "
    "CASE WHEN has_database_privilege(oid, 'CONNECT') THEN pg_database_size(oid)::text ELSE '-1' END "
    "FROM pg_database WHERE datallowconn AND NOT datistemplate")


def _unhex(value: str) -> Optional[str]:
    try:
        return bytes.fromhex(value).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def server_info(params: DbParams, tools: Tools, tmp_dir: Optional[Path] = None) -> ServerInfo:
    """Entra no banco e lista os bancos (sem os internos do MySQL e sem os modelos do PostgreSQL)."""
    if params.engine == "mysql":
        args = ["--batch", "--skip-column-names", "--connect-timeout=15", f"--execute={_MYSQL_QUERY}"]
    else:
        args = ["--no-psqlrc", "--quiet", "--tuples-only", "--no-align", "--set=ON_ERROR_STOP=1",
                f"--command={_PG_QUERY}"]
    with _command(params, tools.client, args, None, tmp_dir) as (cmd, env, fds):
        proc = _run(cmd, env, fds, QUERY_TIMEOUT, params)
    info = ServerInfo()
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line.startswith("v:"):
            if params.engine == "postgresql":
                num, _, text = line[2:].partition(":")
                info.version = text.strip() or num
                info.major = int(num) // 10000 if num.isdigit() else 0
            else:
                info.version = line[2:].strip()
        elif line.startswith("d:"):
            parts = line[2:].split(":")
            name = _unhex(parts[0])
            if name is None:
                info.skipped += 1
                continue
            if params.engine == "mysql" and name.lower() in MYSQL_SYSTEM:
                continue
            try:
                info.databases[name] = int(float(parts[1])) if len(parts) > 1 else 0
                if len(parts) > 2 and int(float(parts[2])):
                    info.non_innodb[name] = int(float(parts[2]))
            except ValueError:
                info.databases[name] = 0
    if not info.version:
        raise DatabaseError("o banco respondeu de um jeito inesperado (versão não informada)")
    return info


def version_problem(engine: str, dump_version: str, info: ServerInfo) -> Optional[str]:
    """PostgreSQL: o pg_dump precisa ser da mesma versão do servidor ou mais novo (senão a cópia é recusada)."""
    if engine != "postgresql" or not info.major:
        return None
    m = re.search(r"\b(\d+)(?:\.\d+)?", dump_version.partition(")")[2] or dump_version)
    if m and int(m.group(1)) < info.major:
        return (f"o pg_dump desta máquina ({m.group(1)}) é mais antigo que o servidor ({info.major}): instale o "
                f"postgresql-client-{info.major} (a cópia precisa de um pg_dump da mesma versão ou mais novo)")
    return None


def select_databases(selection: str, names: Sequence[str], info: ServerInfo) -> Tuple[List[str], List[str]]:
    """Bancos a copiar e os escolhidos que não existem mais no servidor."""
    available = sorted(info.databases)
    if selection == "only":
        return [n for n in names if n in info.databases], [n for n in names if n not in info.databases]
    if selection == "except":
        skip = set(names)
        return [n for n in available if n not in skip], []
    return available, []


def describe_selection(selection: str, names: Sequence[str]) -> str:
    if selection == "only":
        return "só " + ", ".join(names)
    if selection == "except":
        return "todos, menos " + ", ".join(names)
    return "todos (os criados depois também entram)"


def file_label(name: str) -> str:
    """Nome do banco pronto para nome de arquivo (só letras sem acento, números, _ . -)."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("._-")
    return text[:64] or "banco"


def file_labels(names: Sequence[str]) -> Dict[str, str]:
    """Um nome de arquivo para cada banco, sem repetir (servidores Windows/SMB não diferenciam maiúsculas)."""
    used, result = set(), {}
    for name in names:
        base = file_label(name)
        label, n = base, 2
        while label.lower() in used:
            label = f"{base}-{n}"
            n += 1
        used.add(label.lower())
        result[name] = label
    return result


# --------------------------------------------------------------------------- #
# Cópia
# --------------------------------------------------------------------------- #

def _dump_args(params: DbParams, database: str, schema_only: bool) -> List[str]:
    if params.engine == "mysql":
        args = ["--single-transaction", "--quick", "--routines", "--events", "--triggers", "--hex-blob",
                "--no-tablespaces", "--default-character-set=utf8mb4"]
        if schema_only:
            args.append("--no-data")
        return args + ["--databases", "--", database]
    args = ["--create", "--format=plain"]
    return args + (["--schema-only"] if schema_only else [])


def check_dump(params: DbParams, tools: Tools, database: str, tmp_dir: Optional[Path] = None) -> None:
    """Teste: copia só a estrutura do banco (sem os dados) e descarta. Mostra falta de permissão
    (tabelas, visões, rotinas, gatilhos, eventos) antes da primeira execução."""
    args = _dump_args(params, database, schema_only=True)
    with _command(params, tools.dump, args, database, tmp_dir) as (cmd, env, fds):
        proc = _run(cmd, env, fds, CHECK_TIMEOUT, params)
    if END_MARKERS[params.engine] not in proc.stdout[-TAIL:]:
        raise DatabaseError("a leitura da estrutura terminou incompleta" + (
            f" ({explain(proc.stderr, params)})" if proc.stderr.strip() else ""))


def disk_reserve(path: Path) -> int:
    """Espaço que fica sempre livre no disco dos temporários: 5% do disco, entre 64 MiB e 1 GiB.
    O banco costuma estar no mesmo disco, e um disco cheio pode derrubá-lo."""
    total = shutil.disk_usage(str(path)).total
    return max(64 << 20, min(1 << 30, total // 20))


def _unlink(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


def dump_to_zip(params: DbParams, tools: Tools, database: str, out_path: Path, entry: str, when: datetime,
                tmp_dir: Path, reserve: int = 0) -> DumpInfo:
    """Copia o banco direto para um .zip e confere. Em qualquer falha o arquivo parcial é apagado."""
    out_path = Path(out_path)
    args = _dump_args(params, database, schema_only=False)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(out_path), flags, 0o600)
    except OSError as exc:
        raise DatabaseError(f"não foi possível criar o arquivo temporário {out_path.name}: {exc.strerror}") from None
    total, tail = 0, b""
    proc: Optional[subprocess.Popen] = None
    try:
        with tempfile.TemporaryFile(dir=str(tmp_dir)) as errf, \
                _command(params, tools.dump, args, database, tmp_dir) as (cmd, env, fds):
            # (o arquivo de opções fica disponível até o programa terminar)
            try:
                try:
                    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errf,
                                            env=env, pass_fds=fds)
                except OSError as exc:
                    raise DatabaseError(f"não foi possível executar {tools.name}: {exc.strerror}") from None
                with os.fdopen(fd, "wb") as fh:
                    fd = -1
                    with zipfile.ZipFile(fh, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                        info = zipfile.ZipInfo(entry, when.timetuple()[:6])
                        info.compress_type = zipfile.ZIP_DEFLATED
                        info.external_attr = 0o600 << 16
                        next_check = DISK_CHECK_EVERY
                        with zf.open(info, "w", force_zip64=True) as dst:
                            while True:
                                chunk = proc.stdout.read(CHUNK)
                                if not chunk:
                                    break
                                dst.write(chunk)
                                total += len(chunk)
                                tail = (tail + chunk)[-TAIL:]
                                if reserve and total >= next_check:
                                    next_check += DISK_CHECK_EVERY
                                    free = shutil.disk_usage(str(out_path.parent)).free
                                    if free < reserve:
                                        raise DatabaseError(
                                            f"cópia interrompida: o disco de {out_path.parent} ficaria quase cheio "
                                            f"(livres {_size(free)}; a ferramenta mantém {_size(reserve)} livres)")
                    fh.flush()
                    os.fsync(fh.fileno())
                rc = proc.wait()
            except BaseException:
                if proc is not None:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()
                raise
            finally:
                if proc is not None and proc.stdout is not None:
                    proc.stdout.close()
            errf.seek(0)
            err = errf.read(64 * 1024)
    except BaseException:
        # Qualquer falha, inclusive antes de o programa começar (arquivo de opções, temporário do stderr):
        # fecha o arquivo e apaga o que foi criado.
        if fd >= 0:
            os.close(fd)
        _unlink(out_path)
        raise
    if rc != 0:
        _unlink(out_path)
        raise DatabaseError(explain(err, params) + f" (código de saída {rc})")
    if END_MARKERS[params.engine] not in tail:
        _unlink(out_path)
        raise DatabaseError("a cópia terminou incompleta: a linha de conclusão do programa não apareceu no fim "
                            "do SQL" + (f" ({explain(err, params)})" if err.strip() else ""))
    try:
        with zipfile.ZipFile(str(out_path)) as zf:
            bad = zf.testzip()
            size = zf.getinfo(entry).file_size
    except (OSError, zipfile.BadZipFile, KeyError, RuntimeError) as exc:
        _unlink(out_path)
        raise DatabaseError(f"o arquivo compactado não pôde ser conferido ({exc})") from None
    if bad is not None or size != total:
        _unlink(out_path)
        raise DatabaseError("o arquivo compactado não confere com a cópia (arquivo corrompido)")
    warnings = [ln.strip()[:300] for ln in err.decode("utf-8", "replace").splitlines() if ln.strip()][:10]
    return DumpInfo(total, out_path.stat().st_size, warnings)


def _size(num: float) -> str:
    from .logger import human_size
    return human_size(num)
