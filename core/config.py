"""Conexões, tarefas de backup e opções, gravadas em JSON.

Contrato resumido (detalhes em docs/contratos.md):
- AppPaths: pasta central /var/lib/tick-bkp (0.9: tarefas, conexões, estado, logs, cofre e temporários de todos).
- Connection: destino completo reaproveitável (servidor, porta, usuário, pasta de destino).
  Nunca guarda a senha, só `secret_ref` (referência no cofre).
- Task: o que copiar, como copiar, qual conexão usar e quando rodar sozinha.
- ConnectionStore / TaskStore: carregar, validar, salvar, criar, atualizar e remover.
- Erros: ConfigError (dados inválidos ou arquivo corrompido).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .version import VERSION

DEST_TYPES = ("local", "sftp", "smb", "ftp", "ftps")
BACKUP_TYPES = ("compressed", "mirror")
BACKUP_MODES = ("full", "incremental")
ARCHIVE_FORMATS = ("zip", "tar.gz")
MIRROR_MODES = ("per_run", "overwrite", "history")
TASK_KINDS = ("files", "database")              # 0.8: o que a tarefa copia
DB_ENGINES = ("mysql", "postgresql")
DB_SELECTIONS = ("all", "only", "except")       # todos / só alguns / todos, menos alguns
DB_DEFAULT_PORTS = {"mysql": 3306, "postgresql": 5432}
DB_HOST = "127.0.0.1"                           # 0.8: só banco na própria máquina (decisão do usuário)

DEFAULT_PORTS = {"sftp": 22, "smb": 445, "ftp": 21, "ftps": 21}
FTPS_IMPLICIT_PORT = 990
DATA_FORMAT = 3  # formato dos arquivos JSON (0.3 em diante)

# Nomes legíveis para o menu e os logs.
LABELS = {
    "local": "Pasta local/montada",
    "sftp": "SFTP",
    "smb": "Samba (SMB)",
    "ftp": "FTP",
    "ftps": "FTPS",
    "compressed": "Compactado",
    "mirror": "Espelhado",
    "full": "Completo",
    "incremental": "Incremental",
    "zip": ".zip",
    "tar.gz": ".tar.gz",
    "per_run": "A) Pasta nova por execução",
    "overwrite": "B) Espelho único, sobrescrevendo",
    "history": "C) Espelho único + histórico (_versoes)",
    "files": "Arquivos e pastas",
    "database": "Banco de dados",
    "mysql": "MySQL/MariaDB",
    "postgresql": "PostgreSQL",
}

# Controles C0, DEL, C1 (ex.: \x9b = CSI em terminais de 8 bits) e controles de direção do texto
# (bidi): mexeriam no terminal de outro usuário ou do root, ou disfarçariam o que é exibido.
# Surrogates (0.7): o JSON aceita "\udc9b"; na tela isso derrubava a listagem de todos
# (UnicodeEncodeError) ou saía como o byte 0x9B (CSI) com o locale C/C.UTF-8.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


class ConfigError(Exception):
    """Configuração inválida ou arquivo de configuração ilegível."""


class TaskError(ConfigError):
    """Tarefa inválida (0.10). `fields`: campos da tarefa com problema, na ordem em que aparecem no erro
    ("name", "sources", "excludes", "connection", "type", "mode", "database", "schedules", "delete"),
    para o menu abrir direto o campo a corrigir."""

    def __init__(self, message: str, fields: Optional[List[str]] = None):
        super().__init__(message)
        self.fields = list(fields or [])


TASK_NAME_MAX = 64
TASK_NAME_RULES = f"até {TASK_NAME_MAX} caracteres; não aceita Tab nem caracteres invisíveis"


def task_name_errors(name: str) -> List[str]:
    """Problemas do nome da tarefa (vazio, longo demais ou com caracteres de controle/invisíveis)."""
    errors: List[str] = []
    if not name.strip():
        errors.append("o nome da tarefa não pode ficar vazio")
    if len(name) > TASK_NAME_MAX:
        errors.append(f"o nome da tarefa deve ter no máximo {TASK_NAME_MAX} caracteres")
    if _CONTROL_CHARS.search(name):
        errors.append("o nome da tarefa contém caracteres inválidos (Tab ou caracteres invisíveis)")
    return errors


# --------------------------------------------------------------------------- #
# Caminhos da ferramenta
# --------------------------------------------------------------------------- #

DATA_ROOT = "/var/lib/tick-bkp"     # pasta central (criada pelo install.sh; só o root acessa)
ADMIN_GROUP = "tick-bkp"            # 0.9: grupo autorizado a usar a ferramenta sem digitar sudo (criado pelo install.sh)
_USER_RE = re.compile(r"[a-z_][a-z0-9_.-]{0,31}\$?", re.IGNORECASE)


def current_user() -> str:
    """Nome do usuário do sistema que está rodando a ferramenta (root, na instalação)."""
    if os.name == "posix":
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name
    import getpass
    return getpass.getuser()


def operator_name() -> str:
    """Quem está usando a ferramenta, para o cabeçalho e os logs (0.9).

    A ferramenta roda como root; quem entrou pelo sudo (ou pelo grupo tick-bkp, que usa o sudo por baixo)
    aparece pelo nome de verdade (SUDO_USER), ex.: "joao". Valor estranho é ignorado.
    """
    me = current_user()
    sudo_user = os.environ.get("SUDO_USER", "")
    if is_root() and sudo_user and sudo_user != "root" and valid_user_name(sudo_user):
        return sudo_user
    return me


def is_root() -> bool:
    return os.name == "posix" and os.geteuid() == 0


def valid_user_name(name: str) -> bool:
    return bool(_USER_RE.fullmatch(name or ""))


class AppPaths:
    """Pastas de dados da ferramenta (0.9: tudo central e compartilhado por quem tem acesso).

    Pasta central (padrão /var/lib/tick-bkp, 700, só o root):
      tarefas.json, conexoes.json, estado/, logs/, privado/ (cofre, chave, known_hosts) e tmp/.

    `root` (usado nos testes) coloca a pasta central em root/dados.
    A variável TICK_BKP_DATA troca a pasta central (desenvolvimento, sem root).
    `user` é só o nome de quem usa (cabeçalho e logs): não muda nenhum caminho.
    """

    def __init__(self, root: Optional[Path] = None, user: Optional[str] = None,
                 data_root: Optional[Path] = None, private_dir: Optional[Path] = None):
        self.user = user or operator_name()
        if root is not None:
            data_root = data_root or Path(root).resolve() / "dados"
        if data_root is None:
            data_root = Path(os.environ.get("TICK_BKP_DATA") or DATA_ROOT)
        self.data_root = Path(data_root)
        self.private_dir = Path(private_dir) if private_dir is not None else self.data_root / "privado"
        self.tasks_file = self.data_root / "tarefas.json"
        self.connections_file = self.data_root / "conexoes.json"
        self.state_dir = self.data_root / "estado"
        self.logs_dir = self.data_root / "logs"
        self.tmp_dir = self.data_root / "tmp"
        self.schedule_state = self.state_dir / "agendador.json"
        self.vault_file = self.private_dir / "secrets.vault"
        self.key_file = self.private_dir / "secrets.key"
        self.known_hosts = self.private_dir / "known_hosts"
        self._test_mode = root is not None

    @property
    def skip_dirs(self) -> List[str]:
        """Pastas da própria ferramenta, que nunca entram num backup."""
        return [str(self.data_root), str(self.private_dir)]

    def ensure(self) -> "AppPaths":
        """Cria as subpastas e confere que a pasta central é de quem roda a ferramenta (o root)
        e que ninguém mais grava nela."""
        if not self.data_root.is_dir():
            if not self._test_mode:
                raise ConfigError(f"a pasta {self.data_root} não existe: instale a ferramenta com "
                                  "sudo sh install.sh")
            self.data_root.mkdir(parents=True, exist_ok=True)
        check_private_dir(self.data_root)
        restrict_permissions(self.data_root, is_dir=True)
        for d in (self.state_dir, self.logs_dir, self.private_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)
            check_private_dir(d)
            restrict_permissions(d, is_dir=True)
        return self


def check_private_dir(path: Path) -> None:
    """A pasta precisa ser uma pasta de verdade (não link), de quem roda a ferramenta, e ninguém mais
    pode gravar nela (senão outro usuário trocaria tarefas, conexões ou o cofre)."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ConfigError(f"pasta inacessível: {path}") from exc
    import stat as _stat
    if not _stat.S_ISDIR(st.st_mode):
        raise ConfigError(f"{path} não é uma pasta (pode ser um link): reinstale a ferramenta com sudo sh install.sh")
    if os.name != "posix":
        return
    if st.st_uid != os.geteuid():
        raise ConfigError(f"a pasta {path} não pertence a {current_user()}: reinstale a ferramenta com "
                          "sudo sh install.sh")
    if st.st_mode & 0o022:
        raise ConfigError(f"a pasta {path} pode ser alterada por outros usuários: reinstale a ferramenta com "
                          "sudo sh install.sh")


def restrict_permissions(path: Path, is_dir: bool = False) -> None:
    """Deixa o arquivo/pasta acessível só pelo dono (sem efeito no Windows)."""
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def write_json_atomic(path: Path, data: Any) -> None:
    """Grava JSON de forma atômica: escreve num temporário e troca de nome (só o dono lê e grava).

    Evita arquivo corrompido se a máquina desligar no meio da gravação.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        restrict_permissions(Path(tmp))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


MAX_JSON_BYTES = 10 * 1024 * 1024


def read_json(path: Path) -> Any:
    """Lê JSON sem seguir links simbólicos e com limite de tamanho.

    Só aceita arquivo comum: um FIFO (pipe com nome) travaria a leitura e uma pasta quebraria o menu.
    """
    name = Path(path).name
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise ConfigError(f"não foi possível ler {name}: {exc.strerror}") from exc
    try:
        import stat as _stat
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{name} não é um arquivo comum")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise ConfigError(f"Arquivo {name} é grande demais")
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Arquivo {name} está corrompido: {exc}") from exc
    except RecursionError:
        raise ConfigError(f"Arquivo {name} está corrompido: estrutura aninhada demais") from None
    except OSError as exc:
        raise ConfigError(f"não foi possível ler {name}: {exc.strerror}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def slugify(name: str) -> str:
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:40] or "item"


def normalize_folder(path: str, keep_leading: bool = True) -> str:
    """Junta barras repetidas e tira a barra do fim.

    "config/teste", "/config/teste" e "//config//teste/" viram "/config/teste"
    (ou "config/teste" quando keep_leading=False ou o caminho original era relativo).
    """
    raw = (path or "").strip().replace("\\", "/")
    parts = [p for p in raw.split("/") if p]
    if not parts:
        return "/" if raw.startswith("/") and keep_leading else ""
    joined = "/".join(parts)
    return "/" + joined if (keep_leading and raw.startswith("/")) else joined


# --------------------------------------------------------------------------- #
# Conexões (destinos reaproveitáveis)
# --------------------------------------------------------------------------- #

@dataclass
class Connection:
    id: str
    name: str
    type: str
    path: str = ""            # pasta de destino (no SMB o 1º nome é o compartilhamento)
    host: str = ""
    port: int = 0
    username: str = ""
    ftps_implicit: bool = False
    verify_cert: bool = True  # FTPS: validar certificado do servidor
    smb_encrypt: bool = False
    secret_ref: str = ""      # referência da senha no cofre (nunca a senha)
    test_failed: bool = False  # 0.6: o último teste falhou; tarefas não podem escolher esta conexão
    no_delete: bool = False    # 0.10: o último teste não conseguiu excluir/mover no destino
    created_at: str = ""

    def needs_secret(self) -> bool:
        return self.type in ("sftp", "smb", "ftp", "ftps")

    def effective_port(self) -> int:
        if self.port:
            return self.port
        if self.type == "ftps" and self.ftps_implicit:
            return FTPS_IMPLICIT_PORT
        return DEFAULT_PORTS.get(self.type, 0)

    # SMB: "/config/teste" -> compartilhamento "config", pasta "teste"
    @property
    def smb_share(self) -> str:
        parts = normalize_folder(self.path, keep_leading=False).split("/")
        return parts[0] if parts and parts[0] else ""

    @property
    def smb_folder(self) -> str:
        return "/".join(normalize_folder(self.path, keep_leading=False).split("/")[1:])

    def remote_path(self) -> str:
        """Pasta usada pelo transporte (já sem barras duplicadas)."""
        if self.type == "local":
            return self.path
        if self.type == "smb":
            return self.smb_folder
        return normalize_folder(self.path)

    def place_key(self) -> str:
        """0.10: o lugar físico do destino, para achar conexões repetidas: protocolo (FTP e FTPS contam como o mesmo),
        servidor, porta e pasta. O usuário não entra (dois usuários na mesma pasta gravam no mesmo lugar).
        No SMB a pasta não diferencia maiúsculas (Windows/Samba); no FTP, SFTP e local, diferencia (Linux)."""
        if self.type == "local":
            return "local|" + os.path.normpath(os.path.abspath(self.path or "."))
        kind = "ftp" if self.type in ("ftp", "ftps") else self.type
        folder = normalize_folder(self.path, keep_leading=False)
        if self.type == "smb":
            folder = folder.lower()
        return "|".join([kind, self.host.strip().lower(), str(self.effective_port()), "/" + folder])

    def destination_key(self) -> str:
        """Identifica o lugar onde os arquivos são gravados (muda se trocar servidor, porta, usuário,
        compartilhamento ou pasta). Guardado no registro do incremental para detectar troca de destino."""
        if self.type == "local":
            return f"local|{os.path.normcase(os.path.abspath(self.path))}"
        kind = "ftp" if self.type in ("ftp", "ftps") else self.type
        return "|".join([kind, self.host.strip().lower(), str(self.effective_port()), self.username,
                         normalize_folder(self.path)])

    def describe(self) -> str:
        """Descrição segura para menu e logs (sem senha)."""
        if self.type == "local":
            return f"{LABELS['local']}: {self.path}"
        user = f"{self.username}@" if self.username else ""
        folder = normalize_folder(self.path, keep_leading=False)
        if self.type in ("sftp", "ftp", "ftps") and not self.path.strip().startswith("/"):
            folder = "~/" + folder if folder else "~"  # relativo à pasta inicial do usuário
        return f"{LABELS[self.type]}: {user}{self.host}:{self.effective_port()}/{folder}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> "Connection":
        try:
            fields = Connection.__dataclass_fields__
            return Connection(**{k: v for k, v in data.items() if k in fields})
        except TypeError as exc:
            raise ConfigError(f"Conexão com formato inválido: {exc}") from exc


def validate_connection(c: Connection) -> None:
    errors: List[str] = []
    if not c.name.strip():
        errors.append("o nome da conexão não pode ficar vazio")
    if len(c.name) > 64:
        errors.append("o nome da conexão deve ter no máximo 64 caracteres")
    if not re.fullmatch(r"[a-z0-9-]{1,40}", c.id or ""):
        errors.append("identificador da conexão inválido")
    if c.type not in DEST_TYPES:
        errors.append(f"tipo de conexão inválido: {c.type}")
    elif c.type == "local":
        if not c.path or not os.path.isabs(c.path):
            errors.append("a pasta de destino local precisa ser um caminho absoluto")
    else:
        if not c.host.strip():
            errors.append("informe o endereço do servidor")
        if _CONTROL_CHARS.search(c.host) or " " in c.host.strip():
            errors.append("endereço do servidor inválido")
        if not c.username.strip():
            errors.append("informe o usuário do servidor")
        if not isinstance(c.port, int) or isinstance(c.port, bool) or not (0 <= c.port <= 65535):
            errors.append("porta inválida")
        if c.type == "smb" and not c.smb_share:
            errors.append("informe a pasta de destino do SMB (ex.: /compartilhamento/pasta)")
        if not c.secret_ref:
            errors.append("a senha da conexão não foi registrada no cofre")
    for value in (c.path, c.username, c.name):
        if _CONTROL_CHARS.search(value or ""):
            errors.append("a conexão contém caracteres inválidos")
            break
    if any(part == ".." for part in re.split(r"[\\/]", c.path or "")):
        errors.append("a pasta de destino não pode conter '..'")
    if errors:
        raise ConfigError("; ".join(errors))


# --------------------------------------------------------------------------- #
# Tarefas
# --------------------------------------------------------------------------- #

CONTENTS_SUFFIX = "/*"   # 0.12: origem "pasta/*" = copia só o que está dentro da pasta (sem a pasta)


def split_source(src: str) -> Tuple[str, bool]:
    """Separa a origem em (caminho, só o conteúdo?). Ex.: "/srv/backups/*" -> ("/srv/backups", True);
    "/*" -> ("/", True); "/srv/backups" -> ("/srv/backups", False)."""
    if src.endswith(CONTENTS_SUFFIX):
        return src[:-len(CONTENTS_SUFFIX)] or "/", True
    return src, False


@dataclass
class Task:
    id: str
    name: str
    sources: List[str]
    connection_id: str
    backup_type: str = "mirror"
    mode: str = "full"
    archive_format: str = "zip"
    mirror_mode: str = "per_run"
    delete_removed: bool = False   # apagar no destino o que sumiu da origem (desligado)
    excludes: List[str] = field(default_factory=list)
    schedules: List[Dict[str, Any]] = field(default_factory=list)
    schedule_enabled: bool = True  # agendamento ligado/desligado (por tarefa)
    task_folder: bool = False      # criar no destino uma pasta com o nome da tarefa (0.5; padrão não)
    created_at: str = ""
    # 0.8: tarefa de banco de dados (kind="database"). Usa o compactado .zip completo; origens não valem.
    kind: str = "files"            # "files" (arquivos e pastas) ou "database" (banco de dados)
    db_engine: str = ""            # "mysql" (MySQL/MariaDB) ou "postgresql"
    db_port: int = 0               # 0 = porta padrão do banco
    db_user: str = ""
    db_selection: str = "all"      # "all" (todos) | "only" (só os de db_names) | "except" (todos menos db_names)
    db_names: List[str] = field(default_factory=list)
    db_secret_ref: str = ""        # referência da senha do banco no cofre ("db:<id>"); nunca a senha

    @property
    def is_database(self) -> bool:
        return self.kind == "database"

    def effective_db_port(self) -> int:
        return self.db_port or DB_DEFAULT_PORTS.get(self.db_engine, 0)

    def dest_folder(self) -> str:
        """Pasta da tarefa no destino ("" quando a opção está desligada)."""
        if not self.task_folder:
            return ""
        name = re.sub(r"[\\/]+", "-", self.name).strip()
        # Só pontos e espaços ("", ".", "..", "...", ". ."): servidores Windows/SMB descartam pontos e
        # espaços do fim do nome, e a pasta viraria a própria pasta da conexão (ou a de cima).
        return self.id if not name.strip(". ") else name

    @property
    def schedule_active(self) -> bool:
        return bool(self.schedules) and self.schedule_enabled is True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> "Task":
        try:
            fields = Task.__dataclass_fields__
            return Task(**{k: v for k, v in data.items() if k in fields})
        except TypeError as exc:
            raise ConfigError(f"Tarefa com formato inválido: {exc}") from exc


def validate_task(task: Task) -> None:
    """Valida a tarefa. Lança TaskError (um ConfigError) com mensagem clara em português e os campos com problema."""
    from .schedule import ScheduleError, validate_schedule

    errors: List[Tuple[str, str]] = []

    def add(field_name: str, msg: str) -> None:
        errors.append((field_name, msg))

    for msg in task_name_errors(task.name):
        add("name", msg)
    if not re.fullmatch(r"[a-z0-9-]{1,40}", task.id or ""):
        add("name", "identificador da tarefa inválido")
    if not task.connection_id:
        add("connection", "escolha a conexão de destino")

    if task.kind not in TASK_KINDS:
        add("type", f"tipo de tarefa inválido: {task.kind}")
    elif task.kind == "database":
        for msg in _database_errors(task):
            add("database", msg)
    else:
        if not task.sources:
            add("sources", "informe ao menos uma origem")
        for src in task.sources:
            if not os.path.isabs(split_source(src)[0]):
                add("sources", f"a origem precisa ser um caminho absoluto: {src}")
            if _CONTROL_CHARS.search(src):
                add("sources", "a origem contém caracteres inválidos")

    if task.backup_type not in BACKUP_TYPES:
        add("type", f"tipo de backup inválido: {task.backup_type}")
    if task.mode not in BACKUP_MODES:
        add("mode", f"modo de backup inválido: {task.mode}")
    if task.archive_format not in ARCHIVE_FORMATS:
        add("type", f"formato de compactação inválido: {task.archive_format}")
    if task.mirror_mode not in MIRROR_MODES:
        add("type", f"modo do espelhado inválido: {task.mirror_mode}")
    if not isinstance(task.delete_removed, bool):
        add("type", "a opção de apagar no destino deve ser sim ou não")
    if not all(isinstance(p, str) and p.strip() for p in task.excludes):
        add("excludes", "a lista de itens ignorados contém valores vazios")
    elif any(_CONTROL_CHARS.search(p) for p in task.excludes):
        add("excludes", "a lista de itens ignorados contém caracteres inválidos")
    if not isinstance(task.task_folder, bool):
        add("folder", "a opção de pasta da tarefa no destino deve ser sim ou não")
    if not isinstance(task.schedule_enabled, bool):
        add("schedules", "a opção de agendamento ligado deve ser sim ou não")
    if not isinstance(task.schedules, list):
        add("schedules", "a lista de agendamentos é inválida")
    for sched in (task.schedules if isinstance(task.schedules, list) else []):
        try:
            validate_schedule(sched)
        except ScheduleError as exc:
            add("schedules", f"agendamento inválido: {exc}")

    if errors:
        raise TaskError("; ".join(m for _, m in errors), [f for f, _ in errors])


def _database_errors(task: Task) -> List[str]:
    """Campos da tarefa de banco de dados (0.8)."""
    errors: List[str] = []
    if task.db_engine not in DB_ENGINES:
        errors.append(f"tipo de banco inválido: {task.db_engine or '(vazio)'}")
    if not isinstance(task.db_port, int) or isinstance(task.db_port, bool) or not (0 <= task.db_port <= 65535):
        errors.append("porta do banco inválida")
    if not isinstance(task.db_user, str) or not task.db_user.strip():
        errors.append("informe o usuário do banco")
    elif len(task.db_user) > 128 or _CONTROL_CHARS.search(task.db_user):
        errors.append("usuário do banco inválido")
    if task.db_selection not in DB_SELECTIONS:
        errors.append(f"escolha dos bancos inválida: {task.db_selection}")
    if not isinstance(task.db_names, list) or not all(isinstance(n, str) and n for n in task.db_names):
        errors.append("a lista de bancos é inválida")
    else:
        if task.db_selection in ("only", "except") and not task.db_names:
            errors.append("escolha ao menos um banco")
        if any(len(n) > 128 or _CONTROL_CHARS.search(n) for n in task.db_names):
            errors.append("a lista de bancos contém nomes inválidos")
        if len(set(task.db_names)) != len(task.db_names):
            errors.append("a lista de bancos tem nomes repetidos")
    if not task.db_secret_ref:
        errors.append("a senha do banco não foi registrada no cofre")
    elif task.db_secret_ref != f"db:{task.id}":
        # Só a senha do banco desta tarefa: uma referência trocada à mão (ex.: "conn:<id>") mandaria a senha
        # de uma conexão para o banco ou apagaria a senha errada ao excluir a tarefa.
        errors.append("referência da senha do banco inválida (deve ser db:<id da tarefa>)")
    return errors


# --------------------------------------------------------------------------- #
# Armazenamento
# --------------------------------------------------------------------------- #

class _JsonStore:
    """Base comum: lista de itens num arquivo JSON com versão e formato."""

    key = "items"
    label = "item"

    def __init__(self, paths: AppPaths):
        self.paths = paths

    @property
    def file(self) -> Path:
        raise NotImplementedError

    def _from(self, data):
        raise NotImplementedError

    def _validate(self, item) -> None:
        raise NotImplementedError

    def load(self) -> list:
        if not os.path.lexists(self.file):
            return []
        data = read_json(self.file)
        if not isinstance(data, dict) or not isinstance(data.get(self.key), list):
            raise ConfigError(f"{self.file.name} não tem o formato esperado")
        if data.get("format") != DATA_FORMAT:
            # Arquivo de versão anterior (sem conversão automática, decisão da 0.2):
            # guarda uma cópia e começa vazio.
            # O número do formato vem do arquivo: só entra no nome se for um inteiro
            # (um texto como "../x" ou muito longo quebraria ou desviaria a cópia).
            old = data.get("format")
            tag = old if isinstance(old, int) and not isinstance(old, bool) and 0 <= old < 10 ** 6 else "desconhecido"
            backup = self.file.with_name(f"{self.file.stem}-formato-{tag}.json.bak")
            os.replace(self.file, backup)
            return []
        # Arquivo editado à mão pode ter qualquer conteúdo: tipos errados (nome numérico,
        # item que não é objeto...) viram ConfigError em vez de derrubar o menu.
        try:
            items = []
            for item in data[self.key]:
                if not isinstance(item, dict):
                    raise ConfigError(f"{self.file.name} contém um item que não é um objeto")
                items.append(self._from(item))
            for it in items:
                self._validate(it)
        except (TypeError, AttributeError, ValueError, KeyError) as exc:
            raise ConfigError(f"{self.file.name} contém valores com tipo inválido "
                              f"({exc.__class__.__name__})") from None
        return items

    def save(self, items: list) -> None:
        ids = [i.id for i in items]
        if len(ids) != len(set(ids)):
            raise ConfigError(f"existem itens ({self.label}) com o mesmo identificador")
        for it in items:
            self._validate(it)
        write_json_atomic(self.file, {"app_version": VERSION, "format": DATA_FORMAT,
                                      self.key: [i.to_dict() for i in items]})

    def get(self, item_id: str):
        for it in self.load():
            if it.id == item_id:
                return it
        raise ConfigError(f"{self.label} não encontrada: {item_id}")

    def new_id(self, name: str, existing: Optional[list] = None) -> str:
        existing_ids = {i.id for i in (existing if existing is not None else self.load())}
        base = slugify(name)
        candidate, n = base, 2
        while candidate in existing_ids:
            suffix = f"-{n}"
            candidate = base[: 40 - len(suffix)] + suffix
            n += 1
        return candidate

    def add(self, item):
        items = self.load()
        if any(i.id == item.id for i in items):
            raise ConfigError(f"já existe {self.label} com o identificador {item.id}")
        if not item.created_at:
            item.created_at = datetime.now().isoformat(timespec="seconds")
        items.append(item)
        self.save(items)
        return item

    def update(self, item) -> None:
        items = self.load()
        for idx, it in enumerate(items):
            if it.id == item.id:
                items[idx] = item
                self.save(items)
                return
        raise ConfigError(f"{self.label} não encontrada: {item.id}")

    def remove(self, item_id: str):
        items = self.load()
        for idx, it in enumerate(items):
            if it.id == item_id:
                removed = items.pop(idx)
                self.save(items)
                return removed
        raise ConfigError(f"{self.label} não encontrada: {item_id}")


class ConnectionStore(_JsonStore):
    key = "connections"
    label = "conexão"

    @property
    def file(self) -> Path:
        return self.paths.connections_file

    def _from(self, data):
        return Connection.from_dict(data)

    def _validate(self, item) -> None:
        validate_connection(item)

    def duplicate_of(self, conn: "Connection") -> Optional["Connection"]:
        """0.10: outra conexão salva com o mesmo protocolo, servidor, porta e pasta (place_key)."""
        key = conn.place_key()
        return next((c for c in self.load() if c.id != conn.id and c.place_key() == key), None)


class TaskStore(_JsonStore):
    key = "tasks"
    label = "tarefa"

    @property
    def file(self) -> Path:
        return self.paths.tasks_file

    def _from(self, data):
        return Task.from_dict(data)

    def _validate(self, item) -> None:
        validate_task(item)

    def using_connection(self, connection_id: str) -> List[Task]:
        return [t for t in self.load() if t.connection_id == connection_id]
