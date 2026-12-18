"""Menu de texto numerado do TICK-BKP para Linux (funciona em qualquer terminal e via SSH).

Uso (0.9: como root, com sudo ou por quem está no grupo tick-bkp; todos veem e alteram todas as tarefas):
  tick-bkp                  abre o menu
  tick-bkp executar <id>    executa uma tarefa direto
  tick-bkp editar <id>      abre a edição de uma tarefa
  tick-bkp excluir <id>     abre a exclusão de uma tarefa
  tick-bkp agendador        executa as tarefas agendadas que estiverem na hora (chamado pelo cron do sistema)
  tick-bkp --versao         mostra a versão
"""

from __future__ import annotations

import copy
import getpass
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core import database as db
from core.backup import (RUN_STATUS, BackupError, check_destination, last_run_status, manifest_path,
                         progress_label, run_progress, run_task)
from core.config import (BACKUP_MODES, BACKUP_TYPES, DB_DEFAULT_PORTS, DB_ENGINES, DB_HOST, DEST_TYPES, LABELS,
                         ADMIN_GROUP, TASK_NAME_RULES, AppPaths, ConfigError, Connection, ConnectionStore, Task,
                         CONTENTS_SUFFIX, TaskError, TaskStore, is_root, normalize_folder, split_source,
                         task_name_errors, validate_connection, validate_task)
from core.logger import Logger, escape_control, human_size
from core.schedule import (DT_FMT, WEEKDAYS, describe_schedule, load_state, mark_baseline, next_run,
                           run_scheduled, save_state)
from core.secrets import Vault, VaultError
from core.version import MIN_PYTHON, banner
from transport import create_transport
from transport.base import HostKeyMismatch, HostKeyUnknown, TransportError

from linux import completar, paginar, ui


class Cancelled(Exception):
    """Usuário cancelou a operação atual (Ctrl+C ou fim da entrada)."""


class Back(Exception):
    """Usuário escolheu "Voltar"."""


TEST_TIMEOUT = 120   # 0.10: segundos para o teste de uma conexão (nada pode prender o menu para sempre)


@contextmanager
def _time_limit(seconds: int):
    """Interrompe o bloco com TransportError depois de `seconds` (Linux, só na thread principal; no Windows
    valem só os tempos limite de rede de cada protocolo)."""
    import signal
    import threading
    if not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def expired(signum, frame):
        raise TransportError(f"o destino não respondeu em {seconds} segundos (tempo limite do teste)")

    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


# --------------------------------------------------------------------------- #
# Entrada de dados
# --------------------------------------------------------------------------- #

def clear_screen() -> None:
    """Limpa o terminal (só quando é um terminal de verdade)."""
    if sys.stdout.isatty():
        print("\033[2J\033[H", end="", flush=True)


def _input(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise Cancelled() from None


def ask(prompt: str, default: Optional[str] = None, required: bool = True) -> str:
    suffix = f" [{default}]" if default not in (None, "") else ""
    while True:
        value = _input(f"{prompt}{suffix}: ").strip()
        if not value and default is not None:
            return default
        if value or not required:
            return value
        print("  Valor obrigatório.")


def ask_int(prompt: str, default: Optional[int] = None, low: int = 0, high: int = 65535) -> int:
    while True:
        raw = ask(prompt, str(default) if default is not None else None)
        try:
            value = int(raw)
            if low <= value <= high:
                return value
        except ValueError:
            pass
        print(f"  Digite um número entre {low} e {high}.")


def ask_yes_no(prompt: str, default: bool = False) -> bool:
    """Pergunta de sim ou não. Enter escolhe o padrão (a opção mais segura)."""
    while True:
        value = _input(f"{prompt} [S/N]: ").strip().lower()
        if not value:
            return default
        if value in ("s", "sim", "y", "yes"):
            return True
        if value in ("n", "nao", "não", "no"):
            return False
        print("  Responda S (sim) ou N (não).")


def choose(prompt: str, options: Sequence[Tuple[str, str]], default: Optional[str] = None,
           back: bool = True) -> str:
    """Mostra opções numeradas (e "0. Voltar") e devolve a chave escolhida. Voltar lança Back."""
    print(ui.paint(prompt, "bold") if prompt.strip() else prompt)
    keys = [k for k, _ in options]
    for i, (_, label) in enumerate(options, 1):
        mark = ui.paint(" (Enter)", "dim") if default is not None and keys[i - 1] == default else ""
        print(ui.option(i, label, mark))
    if back:
        print(ui.option(0, "Voltar"))
    default_n = keys.index(default) + 1 if default in keys else None
    n = ask_int("Opção", default_n, 0 if back else 1, len(options))
    if n == 0:
        raise Back()
    return keys[n - 1]


def ask_password(prompt: str, confirm: bool = False, allow_empty_keep: bool = False) -> Optional[str]:
    while True:
        try:
            value = getpass.getpass(f"{prompt}: ")
        except EOFError:
            raise Cancelled() from None
        if not value:
            if allow_empty_keep:
                return None
            print("  A senha não pode ficar vazia.")
            continue
        if confirm:
            try:
                again = getpass.getpass("Repita a senha: ")
            except EOFError:
                raise Cancelled() from None
            if again != value:
                print("  As senhas não conferem.")
                continue
        return value


def ask_time(prompt: str, default: Optional[str] = None) -> str:
    while True:
        raw = ask(prompt, default)
        try:
            return datetime.strptime(raw, "%H:%M").strftime("%H:%M")
        except ValueError:
            print("  Use o formato HH:MM (ex.: 22:30).")


def ask_date(prompt: str, default: Optional[str] = None) -> date:
    while True:
        raw = ask(prompt, default)
        try:
            return datetime.strptime(raw, "%d/%m/%Y").date()
        except ValueError:
            print("  Use o formato DD/MM/AAAA (ex.: 20/12/2026).")


def eta_words(seconds: float) -> str:
    """0.14: tempo que falta em palavras: "12 min", "1 h 05 min", "2 dias 3 h"."""
    minutes = max(int(round(seconds / 60.0)), 1)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} dia{'s' if days > 1 else ''} {hours} h"


MAIN_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")   # entrada isolada (python -I)
README_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "README.md")


def help_text(path: str = README_PATH) -> str:
    """0.12: o README.md do programa (o guia de uso) sem os símbolos do Markdown, para ler no terminal:
    títulos em MAIÚSCULAS com uma linha embaixo, sem ** e `, blocos de código recuados."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return f"Guia não encontrado ({path}). Reinstale o TICK-BKP."
    out: List[str] = []
    code = False
    for line in raw.splitlines():
        if line.strip().startswith("```"):
            code = not code
            continue
        if code:
            out.append("    " + escape_control(line))
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            title = escape_control(re.sub(r"[*`]", "", m.group(2)).strip().upper())
            out += ["", title, ("=" if len(m.group(1)) == 1 else "-") * min(len(title), 62)]
            continue
        line = line.replace("**", "").replace("`", "")
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)   # [texto](link) -> texto
        out.append(escape_control(line))
    return "\n".join(out).strip() + "\n"


def pause() -> None:
    try:
        input("\nPressione Enter para continuar...")
    except EOFError:
        pass


# --------------------------------------------------------------------------- #
# Aplicação
# --------------------------------------------------------------------------- #

def _server_changed(old: Connection, new: Connection) -> bool:
    """Outro servidor (ou outro tipo de conexão): a senha salva não deve ir para ele sem o usuário informar."""
    return old.type != new.type or old.host.strip().lower() != new.host.strip().lower()


class App:
    def __init__(self, paths: Optional[AppPaths] = None):
        self.paths = (paths or AppPaths()).ensure()
        self.me = self.paths.user      # quem está usando (0.9: o nome de quem entrou pelo sudo), para os logs
        self.tasks = TaskStore(self.paths)
        self.conns = ConnectionStore(self.paths)
        self.logger = Logger(self.paths.logs_dir)
        self._vault: Optional[Vault] = None
        self._just_tested: Optional[str] = None  # conexão recém-cadastrada (o cadastro já a testou)
        self._new_db_password: Optional[str] = None  # 0.8: senha do banco digitada e testada, ainda não salva
        self._resolving_delete = False   # 0.10: já está pedindo para corrigir a permissão de excluir no destino
        self.last_test_no_delete = False  # 0.10: o último teste de conexão não conseguiu excluir/mover
        self._children: List["subprocess.Popen"] = []   # 0.14: execuções em segundo plano abertas por este menu

    def vault(self) -> Vault:
        if self._vault is None:
            self._vault = Vault.load(self.paths)
        return self._vault

    def password_for(self, conn: Connection) -> Optional[str]:
        if not conn.needs_secret():
            return None
        try:
            return self.vault().get(conn.secret_ref)
        except VaultError as exc:
            raise ConfigError(f"{exc}. Edite a conexão e informe a senha novamente.") from None

    def connection_of(self, task: Task) -> Connection:
        return self.conns.get(task.connection_id)

    def _check_scheduler(self) -> None:
        """0.9: o agendador fica sempre no cron do sistema (/etc/cron.d/tick-bkp, instalado pelo install.sh).
        Com alguma tarefa agendada e ligada, avisa se o arquivo do cron ou o serviço cron não estiverem prontos."""
        from linux import cron
        if os.name != "posix" or not any(t.schedule_active for t in self.tasks.load()):
            return
        ok, msg = cron.status()
        if not ok:
            print(ui.warn(f"\nATENÇÃO: o agendamento não vai rodar: {msg}"))
        elif cron.cron_daemon_running() is False:
            print(ui.warn("\nATENÇÃO: o serviço cron não parece estar rodando. Ligue com: "
                          "sudo systemctl enable --now cron"))

    # ===================================================================== #
    # Conexões
    # ===================================================================== #
    def pick_connection(self, title: str, allow_new: bool = False, current: Optional[str] = None,
                        usable_only: bool = False) -> Connection:
        """Escolhe uma conexão (0.9: todas são compartilhadas). Voltar lança Back.
        `usable_only`: para tarefas, esconde as conexões cujo último teste falhou."""
        conns = self.conns.load()
        if usable_only:
            failed = [c.name for c in conns if c.test_failed]
            if failed:
                print(f"\nConexões com falha no último teste (não podem ser usadas em tarefas): {', '.join(failed)}.")
                print("Corrija-as em Conexões > Editar.")
            conns = [c for c in conns if not c.test_failed]
        if not conns and not allow_new:
            print("\nNão há conexões cadastradas" + (" que passaram no teste" if usable_only else "")
                  + ". Use Conexões > Cadastrar.")
            raise Back()
        options = [(c.id, f"{c.name}  [{c.describe()}]") for c in conns]
        if allow_new:
            options.append(("__nova__", "Cadastrar nova conexão"))
        key = choose(f"\n{title}", options, current)
        if key == "__nova__":
            conn = self.connection_wizard()
            if conn is None:
                raise Back()
            self._just_tested = conn.id
            if usable_only and conn.test_failed:
                print("\nA conexão foi salva com falha no teste e não pode ser usada nesta tarefa.")
                pause()
                raise Back()
            return conn
        return next(c for c in conns if c.id == key)

    def list_connections(self) -> None:
        conns = self.conns.load()
        if not conns:
            print("\nNenhuma conexão cadastrada.")
            return
        tasks = self.tasks.load()
        print(ui.sep())
        for n, c in enumerate(conns, 1):
            names = [t.name for t in tasks if t.connection_id == c.id]
            used = ", ".join(names) if names else "nenhuma tarefa"
            print(self.connection_card(c, number=n, used=used, show_status=True))
            same = [o.name for o in conns if o.id != c.id and o.place_key() == c.place_key()]
            if same:   # 0.10: repetidas de antes do bloqueio
                print(ui.warn(f"    ATENÇÃO: mesmo destino da conexão {', '.join(ui.safe(x) for x in same)}. "
                              "Use só uma delas nas tarefas."))
            print(ui.sep())

    def connection_wizard(self, current: Optional[Connection] = None) -> Optional[Connection]:
        """Cadastra ou edita uma conexão. Devolve a conexão salva (ou None se cancelada)."""
        editing = current is not None
        if editing:
            edited = self.connection_field_editor(current, "Editar conexão")
            if edited is None or (edited[0] == current and edited[1] is None):
                print("Nada foi alterado.")
                return None
            conn, new_password = edited
        else:
            clear_screen()
            self._header("Nova conexão")
            print(ui.paint(" Ctrl+C cancela\n", "dim"))
            conn = Connection(id="", name="", type="local")
            self._f_name(conn)
            new_password = self._f_type(conn)
            conn.id = self.conns.new_id(conn.name)
            while True:
                clear_screen()
                self._header("Resumo da conexão")
                print(self.describe_connection(conn))
                print()
                try:
                    action = choose("O que deseja fazer?", [("save", "Salvar"), ("edit", "Editar"),
                                                            ("cancel", "Cancelar")], "save")
                except Back:
                    action = "cancel"
                if action == "cancel":
                    print("A conexão não foi cadastrada.")
                    return None
                if action == "edit":
                    edited = self.connection_field_editor(conn, "Editar a nova conexão", new_password)
                    if edited is not None:
                        conn, new_password = edited
                    continue
                break

        resolved = self._resolve_duplicate(conn, current, new_password)
        if resolved is None:
            return None
        conn, new_password = resolved
        if conn.needs_secret():
            conn.secret_ref = f"conn:{conn.id}"
        vault = self.vault() if conn.needs_secret() else None
        if vault is not None and not new_password and not vault.has(conn.secret_ref):
            new_password = ask_password("Senha do servidor", confirm=True)
        if editing and vault is not None and not new_password and _server_changed(current, conn):
            # o teste é automático: a senha antiga não vai para outro servidor sem o usuário informar
            new_password = ask_password("O servidor mudou. Senha para o novo servidor", confirm=True)
        validate_connection(conn)

        # 0.6: toda conexão configurada é testada na hora, e o resultado é sempre mostrado.
        while True:
            password = new_password or (self.password_for(conn) if conn.needs_secret() else None)
            clear_screen()
            tested = self.test_connection(conn, password=password, mark=False)
            deleting = [t for t in (self.tasks.using_connection(conn.id) if editing else [])
                        if not t.is_database and t.delete_removed and t.backup_type == "mirror"
                        and t.mirror_mode in ("overwrite", "history")]
            if tested and not (self.last_test_no_delete and deleting):
                conn.test_failed = False
                conn.no_delete = self.last_test_no_delete
                break
            used = self.tasks.using_connection(conn.id) if editing else []
            if tested:
                # 0.10: passou, mas não exclui/move, e há tarefas que apagam no destino com esta conexão
                print(ui.warn(f"\nAs tarefas {', '.join(t.name for t in deleting)} apagam no destino o que some da origem "
                              "e esta conexão não tem permissão para isso. Corrija a permissão no servidor ou "
                              "desligue a opção nessas tarefas antes."))
            options = [("edit", "Editar a conexão e testar de novo")]
            if not used:
                options.append(("save", "Salvar assim (fica marcada com falha; nenhuma tarefa pode usá-la)"))
            options.append(("cancel", "Cancelar (nada é salvo)" + (", a conexão continua como era" if editing else "")))
            if used and not tested:
                print(ui.warn(f"\nComo a conexão é usada por {', '.join(t.name for t in used)}, ela só é salva se o teste passar."))
            question = "O que deseja fazer?" if tested else "O teste falhou. Confira os dados da conexão. O que deseja fazer?"
            try:
                action = choose("\n" + question, options, "edit")
            except Back:
                action = "cancel"
            if action == "cancel":
                print("Nada foi salvo.")
                return None
            if action == "save":
                conn.test_failed = True
                break
            edited = self.connection_field_editor(conn, "Corrigir conexão", new_password)
            if edited is not None:
                before = conn
                conn, edited_password = edited
                new_password = edited_password or new_password
                resolved = self._resolve_duplicate(conn, current, new_password)
                if resolved is None:
                    return None
                conn, new_password = resolved
                if conn.needs_secret():
                    conn.secret_ref = f"conn:{conn.id}"
                    if not new_password and not self.vault().has(conn.secret_ref):
                        new_password = ask_password("Senha do servidor", confirm=True)
                    elif not edited_password and _server_changed(before, conn):
                        new_password = ask_password("O servidor mudou. Senha para o novo servidor", confirm=True)
                validate_connection(conn)
        if vault is not None and new_password:
            vault.set(conn.secret_ref, new_password)
        if not conn.needs_secret() and editing and current.secret_ref:
            self.vault().delete(current.secret_ref)
            conn.secret_ref = ""
        if editing:
            self.conns.update(conn)
            self.logger.info(f'Conexão "{conn.name}" ({conn.id}) alterada por {self.me}')
        else:
            self.conns.add(conn)
            self.logger.info(f'Conexão "{conn.name}" ({conn.id}) cadastrada por {self.me}')
        print(ui.ok("Conexão salva.") + (ui.err(" ATENÇÃO: marcada com falha no teste.") if conn.test_failed else ""))
        if editing and conn.destination_key() != current.destination_key():
            for task in self.tasks.using_connection(conn.id):
                print(f'\nO destino da tarefa "{task.name}" mudou.')
                self.offer_backup_on_new_destination(task)
        return conn

    def _duplicate_message(self, conn: Connection, current: Optional[Connection]) -> Optional[str]:
        """0.10: outra conexão com o mesmo destino (protocolo, servidor, porta e pasta). Na edição, só conta se a
        mudança criou a repetição (conexões repetidas de antes da 0.10 podem ser corrigidas)."""
        if current is not None and current.place_key() == conn.place_key():
            return None
        other = self.conns.duplicate_of(conn)
        if other is None:
            return None
        return (f'Já existe a conexão "{other.name}" com o mesmo destino ({LABELS.get(other.type, other.type)} '
                f"{other.describe()}). Use essa conexão nas tarefas")

    def _resolve_duplicate(self, conn: Connection, current: Optional[Connection],
                           password: Optional[str]) -> Optional[Tuple[Connection, Optional[str]]]:
        """Enquanto o destino repetir outra conexão: mostra qual e pergunta Editar ou Cancelar (None = cancelado)."""
        while True:
            msg = self._duplicate_message(conn, current)
            if not msg:
                return conn, password
            print(ui.err(f"\n{escape_control(msg)}."))
            try:
                action = choose("O que deseja fazer?", [
                    ("edit", "Editar a conexão"),
                    ("cancel", "Cancelar (nada é salvo)" + (", a conexão continua como era" if current else ""))],
                    "edit")
            except Back:
                action = "cancel"
            if action == "cancel":
                print("Nada foi salvo.")
                return None
            edited = self.connection_field_editor(conn, "Corrigir conexão", password)
            if edited is not None:
                conn, new_pwd = edited
                password = new_pwd or password
                validate_connection(conn)

    def connection_card(self, c: Connection, number: Optional[int] = None,
                        used: Optional[str] = None, show_status: bool = False) -> str:
        """Cartão da conexão. `show_status`: mostra o resultado do último teste (só nas conexões salvas)."""
        label = ("Falhou no teste" if c.test_failed else "Teste OK") if show_status else ""
        fields: List[Tuple[str, str]] = [("Tipo", LABELS.get(c.type, c.type)), ("Destino", ui.safe(c.describe()))]
        if c.type == "ftps":
            fields.append(("FTPS", f"{'implícito' if c.ftps_implicit else 'explícito'}{ui.dot()}"
                                   f"certificado {'validado' if c.verify_cert else 'NÃO validado'}"))
        if c.type == "smb":
            fields.append(("SMB", f"compartilhamento {ui.safe(c.smb_share)}{ui.dot()}"
                                  f"pasta /{ui.safe(c.smb_folder)}{ui.dot()}"
                                  f"criptografia SMB3 {'exigida' if c.smb_encrypt else 'não exigida'}"))
        if used is not None:
            fields.append(("Usada por", ui.safe(used)))
        if c.test_failed:
            fields.append(("Aviso", ui.err("não pode ser usada em tarefas até passar num teste")))
        elif c.no_delete:
            fields.append(("Exclusão", ui.warn('sem permissão para excluir/mover no destino (não serve para '
                                               '"Apagar no destino")')))
        return ui.card(ui.safe(c.name or "(sem nome)"), fields, ui.status(label) if label else "",
                       ui.status_plain(label) if label else "", number)

    def describe_connection(self, c: Connection) -> str:
        return self.connection_card(c)

    def connection_field_editor(self, conn: Connection, title: str,
                                password: Optional[str] = None) -> Optional[Tuple[Connection, Optional[str]]]:
        """Mostra a conexão e pergunta o que editar. Devolve (conexão, senha nova ou None) ou None (descartado)."""
        draft = copy.deepcopy(conn)
        pwd = password
        while True:
            clear_screen()
            self._header(title)
            print(self.describe_connection(draft))
            print()
            fields = self._connection_fields(draft)
            options = [(str(i), label) for i, (label, _) in enumerate(fields)]
            options.append(("save", "Salvar alterações"))
            changed = draft != conn or pwd != password
            try:
                key = choose("O que deseja editar?", options, "save" if changed else None)
            except Back:
                if not changed or ask_yes_no("Descartar as alterações feitas?", True):
                    return None
                continue
            if key == "save":
                return draft, pwd
            try:
                new_pwd = fields[int(key)][1](draft)
                if new_pwd:
                    pwd = new_pwd
            except Back:
                pass

    def _connection_fields(self, c: Connection) -> List[Tuple[str, Callable[[Connection], Optional[str]]]]:
        fields: List[Tuple[str, Callable[[Connection], Optional[str]]]] = [
            ("Nome", self._f_name), ("Tipo (pede os dados do novo tipo)", self._f_type)]
        if c.type == "local":
            return fields + [("Pasta de destino", self._f_folder)]
        if c.type == "ftps":
            fields.append(("Modo do FTPS (explícito ou implícito)", self._f_ftps_mode))
        fields += [("Servidor", self._f_host), ("Porta", self._f_port), ("Usuário", self._f_user),
                   ("Senha", self._f_password),
                   ("Pasta de Destino (SMB)" if c.type == "smb" else "Pasta de destino", self._f_folder)]
        if c.type == "ftps":
            fields.append(("Validar o certificado do servidor", self._f_verify))
        if c.type == "smb":
            fields.append(("Criptografia SMB3", self._f_smb_encrypt))
        return fields

    # -- campos da conexão (usados no cadastro e na edição) ------------------ #
    def _f_name(self, c: Connection) -> None:
        c.name = ask("Nome da conexão (ex.: NAS do escritório)", c.name or None)

    def _f_type(self, c: Connection) -> Optional[str]:
        """Escolhe o tipo e pede os dados dele. Devolve a senha informada (ou None)."""
        ctype = choose("\nTipo:", [(k, LABELS[k]) for k in DEST_TYPES], c.type if c.name and c.id else "local")
        if c.id and ctype == c.type:
            return None
        same_kind = {c.type, ctype} <= {"ftp", "ftps"}
        c.type = ctype
        if not same_kind:
            c.host, c.port, c.username, c.path = "", 0, "", ""
        c.ftps_implicit, c.verify_cert, c.smb_encrypt = False, True, False
        if ctype == "local":
            self._f_folder(c)
            return None
        if ctype == "ftp":
            print(ui.warn("  ATENÇÃO: FTP sem criptografia envia usuário, senha e arquivos abertos pela rede."))
            print("  Prefira FTPS ou SFTP sempre que o servidor permitir.")
        if ctype == "ftps":
            self._f_ftps_mode(c)
        self._f_host(c)
        self._f_port(c)
        self._f_user(c)
        self._f_folder(c)
        if ctype == "ftps":
            self._f_verify(c)
        if ctype == "smb":
            self._f_smb_encrypt(c)
        # Outro tipo de servidor (endereço e usuário pedidos de novo): a senha antiga não é oferecida,
        # para não ser enviada por engano a outro servidor com um simples Enter.
        return self._f_password(c, allow_keep=same_kind)

    def _f_host(self, c: Connection) -> None:
        c.host = ask("Servidor (endereço ou IP)", c.host or None)

    def _f_port(self, c: Connection) -> None:
        port = ask_int("Porta", c.effective_port(), 1, 65535)
        c.port = 0 if port == Connection("", "", c.type, ftps_implicit=c.ftps_implicit).effective_port() else port

    def _f_user(self, c: Connection) -> None:
        c.username = ask("Usuário (domínio: EMPRESA\\usuario)" if c.type == "smb" else "Usuário", c.username or None)

    def _f_password(self, c: Connection, allow_keep: bool = True) -> Optional[str]:
        has_old = bool(allow_keep and c.secret_ref and self.vault().has(c.secret_ref))
        return ask_password("Senha do servidor" + (" (Enter mantém a atual)" if has_old else ""),
                            confirm=True, allow_empty_keep=has_old)

    def _f_folder(self, c: Connection) -> None:
        if c.type == "local":
            c.path = os.path.abspath(os.path.expanduser(ask("Pasta de destino", c.path or None)))
            return
        if c.type == "smb":
            print("  Informe o compartilhamento e a pasta, ex.: /backups/servidores")
            while True:
                raw = ask("Pasta de Destino (SMB)", "/" + normalize_folder(c.path, False) if c.path else None)
                c.path = "/" + normalize_folder(raw, keep_leading=False)
                if c.smb_share:
                    return
                print("  Informe ao menos o nome do compartilhamento.")
        if c.type in ("ftp", "ftps"):
            print("  Digite a pasta exatamente como está escrita no servidor FTP: maiúsculas e minúsculas")
            print("  fazem diferença na maioria dos servidores (ex.: /Backups não é a mesma pasta que /backups).")
        raw = ask("Pasta de destino no servidor (vazio = pasta inicial do usuário)", c.path or "", required=False)
        c.path = normalize_folder(raw)

    def _f_ftps_mode(self, c: Connection) -> None:
        old_default = c.port == 0
        c.ftps_implicit = choose("Modo do FTPS:", [("exp", "Explícito (porta 21, mais comum)"),
                                                  ("imp", "Implícito (porta 990)")],
                                 "imp" if c.ftps_implicit else "exp") == "imp"
        if old_default:
            c.port = 0  # continua na porta padrão do modo escolhido

    def _f_verify(self, c: Connection) -> None:
        c.verify_cert = ask_yes_no("Validar o certificado do servidor? (não, só para certificado autoassinado)",
                                   c.verify_cert)

    def _f_smb_encrypt(self, c: Connection) -> None:
        c.smb_encrypt = ask_yes_no("Exigir criptografia SMB3?", c.smb_encrypt)

    def edit_connection(self) -> None:
        self.connection_wizard(self.pick_connection("Qual conexão editar?"))

    def delete_connection(self) -> None:
        conn = self.pick_connection("Qual conexão excluir?")
        used = self.tasks.using_connection(conn.id)
        if used:
            print(ui.err(f"\nNão é possível excluir: a conexão é usada por {', '.join(t.name for t in used)}."))
            print("Troque a conexão dessas tarefas ou exclua-as antes.")
            return
        print(ui.warn("\nOs arquivos já copiados no destino NÃO serão apagados."))
        if not ask_yes_no(f'Excluir a conexão "{conn.name}"?', False):
            return
        if conn.secret_ref:
            self.vault().delete(conn.secret_ref)
        self.conns.remove(conn.id)
        self.logger.info(f'Conexão "{conn.name}" ({conn.id}) excluída por {self.me}')
        print(ui.ok("Conexão excluída."))

    def connections_menu(self) -> None:
        # Regra da interface: excluir é sempre a penúltima opção (logo antes de "0. Voltar").
        # 0.12: só a ação no nome da opção; Detalhar (antes "Listar") no fim, como em Tarefas.
        self._submenu("Conexões", [("Cadastrar", lambda: self.connection_wizard()),
                                   ("Editar", self.edit_connection),
                                   ("Testar", lambda: self.test_connection()),
                                   ("Excluir", self.delete_connection),
                                   ("Detalhar", self.list_connections)],
                      top=self._print_connections_summary)

    # ===================================================================== #
    # Tarefas
    # ===================================================================== #
    def pick_task(self, title: str) -> Task:
        tasks = self.tasks.load()
        if not tasks:
            print("\nNenhuma tarefa cadastrada. Use Tarefas > Criar.")
            raise Back()
        options = [(str(i), ui.safe(t.name)) for i, t in enumerate(tasks)]
        return tasks[int(choose(f"\n{title}", options))]

    def list_tasks(self) -> None:
        tasks = self.tasks.load()
        if not tasks:
            print("\nNenhuma tarefa cadastrada.")
            return
        print(ui.sep())
        for n, t in enumerate(tasks, 1):
            print(self.describe_task(t, number=n))
            print(ui.sep())

    def _connection_label(self, t: Task) -> str:
        try:
            conn = self.conns.get(t.connection_id)
        except ConfigError:
            return "(conexão não encontrada)"
        folder = (t.dest_folder() or "<nome da tarefa>") if t.task_folder else ""
        if conn.type == "local":
            return f"{conn.name} [{os.path.join(conn.path, folder) if folder else conn.path}]"
        where = conn.describe()
        if folder:
            where = where.rstrip("/") + "/" + folder
        return f"{conn.name} [{where}]"

    def describe_task(self, t: Task, number: Optional[int] = None, compare: Optional[Task] = None) -> str:
        """Cartão da tarefa: nome e situação da última execução, e os campos em MAIÚSCULAS.
        `compare` (0.10): tarefa antes da edição; os campos diferentes aparecem em ciano."""
        fields = self._card_fields(t)
        changed: Optional[List[str]] = None
        if compare is not None:
            before = dict(self._card_fields(compare))
            changed = [label for label, value in fields if before.get(label) != value]
            if (t.name or "") != (compare.name or ""):
                changed.append(ui.TITLE)
        return self._task_card(t, number, fields, changed)

    def _card_fields(self, t: Task) -> List[Tuple[str, str]]:
        if t.is_database:
            return self._db_card_fields(t)
        kind = LABELS.get(t.backup_type, t.backup_type)
        if t.backup_type == "compressed":
            kind += f" {LABELS.get(t.archive_format, t.archive_format)}"
        else:
            kind += f" {LABELS.get(t.mirror_mode, t.mirror_mode)}"
        kind += ui.dot() + LABELS.get(t.mode, t.mode)
        dest = self._connection_label(t) if t.connection_id else "-"
        fields: List[Tuple[str, str]] = [
            # rascunhos (ainda não validados) e arquivos editados à mão: nada vai cru para a tela
            ("Origens", "\n".join(ui.safe(s) for s in t.sources) if t.sources else "-"),
            ("Ignorar", ui.safe(", ".join(t.excludes)) if t.excludes else "-"),
            ("Destino", ui.safe(dest)),
            ("Pasta", "com pasta da tarefa no destino" if t.task_folder else "direto na pasta da conexão"),
            ("Tipo", kind),
        ]
        if t.backup_type == "mirror" and t.mirror_mode in ("overwrite", "history"):
            fields.append(("Exclusão", ui.warn("apaga no destino o que sumiu da origem") if t.delete_removed
                           else "mantém no destino o que sumiu da origem"))
        fields.append(self._schedule_field(t))
        return fields

    def _db_card_fields(self, t: Task) -> List[Tuple[str, str]]:
        """Campos do cartão da tarefa de banco de dados (0.8)."""
        dest = self._connection_label(t) if t.connection_id else "-"
        fields: List[Tuple[str, str]] = [
            ("Tipo", LABELS["database"] + ui.dot() + LABELS.get(t.db_engine, t.db_engine or "-")),
            ("Banco", f"{DB_HOST}:{t.effective_db_port()}{ui.dot()}usuário {ui.safe(t.db_user) or '-'}"),
            ("Bancos", ui.safe(db.describe_selection(t.db_selection, t.db_names))),
            ("Arquivos", "um .sql.zip por banco a cada execução (cópia completa)"),
            ("Destino", ui.safe(dest)),
            ("Pasta", "com pasta da tarefa no destino" if t.task_folder else "direto na pasta da conexão"),
        ]
        fields.append(self._schedule_field(t))
        return fields

    def _schedule_field(self, t: Task) -> Tuple[str, str]:
        if not t.schedules:
            return "Agenda", "nenhuma (só execução manual)"
        state = ui.ok("LIGADA") if t.schedule_enabled else ui.warn("DESLIGADA")
        items = [f"- {describe_schedule(s)}" for s in t.schedules]
        if t.schedule_enabled:
            nxt = next_run(t.schedules, datetime.now())
            items.append(f"próxima: {nxt:%d/%m/%Y %H:%M}" if nxt else "próxima: nenhuma")
        return "Agenda", "\n".join([state] + items)

    def _task_card(self, t: Task, number: Optional[int], fields: List[Tuple[str, str]],
                   changed: Optional[List[str]] = None) -> str:
        right = plain = ""
        if t.id:
            st = last_run_status(self.paths, t)
            if st is None:
                right, plain = ui.status("Nunca executada"), ui.status_plain("Nunca executada")
            else:
                when = time.strftime("%d/%m %H:%M", time.localtime(st[1]))
                label = self._status_label(t, st)
                right, plain = ui.status(label, when), f"{ui.status_plain(label)} {when}"
                if st[0] == "running":
                    fields = [("Andamento", self._progress_detail(t))] + list(fields)
        title = ui.safe(t.name or "(nova tarefa)")
        return ui.card(title, fields, right, plain, number, changed)

    def _status_label(self, t: Task, st: Tuple[str, float]) -> str:
        """Situação para a tela; 0.14: em andamento mostra a porcentagem ("Em andamento - 10%")."""
        if st[0] == "running":
            return progress_label(run_progress(self.paths, t))
        return RUN_STATUS[st[0]]

    def _progress_detail(self, t: Task) -> str:
        """0.14 (Detalhar): "42% · enviando · termina em ~12 min (às 15:20)"."""
        info = run_progress(self.paths, t)
        if not info or info.get("percent") is None:
            return "preparando (varrendo as origens e conferindo o destino)"
        parts = [f"{int(info['percent'])}%"]
        if info.get("phase"):
            parts.append(ui.safe(str(info["phase"])))
        eta = info.get("eta")
        if isinstance(eta, (int, float)):
            end = datetime.now() + timedelta(seconds=eta)
            parts.append(f"termina em ~{eta_words(eta)} (às {end:%H:%M})" if eta >= 60
                         else "termina em menos de 1 min")
        else:
            parts.append("calculando a previsão")
        return ui.dot().join(parts)

    # -- criar -------------------------------------------------------------- #
    def create_task(self) -> None:
        clear_screen()
        self._header("Nova tarefa")
        print(ui.paint(" Ctrl+C cancela\n", "dim"))
        task = Task(id="", name="", sources=[], connection_id="", mode="incremental")  # 0.10: incremental recomendado
        self._new_db_password = None
        try:
            self._create_task(task)
        finally:
            self._new_db_password = None

    def _creation_steps(self, task: Task) -> List[Callable[[Task], None]]:
        """Perguntas da criação, em ordem (dependem do tipo escolhido na 1ª)."""
        steps: List[Callable[[Task], None]] = [self._edit_kind, self._edit_name]
        if task.is_database:
            steps.append(self._edit_database)     # 0.8: tipo, porta, usuário e senha, bancos e testes
        else:
            steps += [self._edit_sources, self._edit_excludes]
        steps += [self._edit_connection, self._edit_task_folder]
        if not task.is_database:
            steps += [self._edit_type, self._edit_mode]
        steps.append(self._ask_schedules_on_create)
        return steps

    def _ask_schedules_on_create(self, task: Task) -> None:
        if ask_yes_no("\nAgendar execução automática desta tarefa?", bool(task.schedules)):
            self._edit_schedules(task)
        else:
            task.schedules = []   # voltou até aqui e respondeu N: os agendamentos feitos antes não ficam

    def _run_creation_steps(self, task: Task, start: int = 0) -> bool:
        """0.14: "0 Voltar" numa pergunta volta para a anterior (não sai da criação). Voltar na 1ª pergunta sai:
        devolve False. Ctrl+C continua cancelando tudo."""
        i = start
        while True:
            steps = self._creation_steps(task)
            if i >= len(steps):
                return True
            if i < 0:
                return False
            try:
                steps[i](task)
                i += 1
            except Back:
                i -= 1

    def _create_task(self, task: Task) -> None:
        if not self._run_creation_steps(task):
            print("A tarefa não foi criada.")
            return
        task.id = self.tasks.new_id(task.name)
        while True:
            clear_screen()
            self._header("Resumo da tarefa")
            print(self.describe_task(task))
            print()
            try:
                action = choose("O que deseja fazer?", [("save", "Salvar"), ("edit", "Editar"),
                                                        ("cancel", "Cancelar")], "save")
            except Back:
                # 0.14: Voltar no resumo volta para a última pergunta (o agendamento)
                if not self._run_creation_steps(task, len(self._creation_steps(task)) - 1):
                    print("A tarefa não foi criada.")
                    return
                continue
            if action == "cancel":
                print("A tarefa não foi criada.")
                return
            if action == "edit":
                edited = self.field_editor(task, "Editar a nova tarefa")
                if edited is not None:
                    task = edited
                continue
            try:
                self._save_task(task, None)
                return
            except TaskError as exc:
                # 0.10: erro conhecido ao salvar: continua na finalização e abre o campo a corrigir
                task = copy.deepcopy(task)
                self._fix_task_field(task, self._show_save_error(task, exc), "Corrigir a nova tarefa")

    def _show_save_error(self, task: Task, exc: TaskError) -> Optional[str]:
        """Mostra o erro ao salvar e devolve o campo a corrigir (None = só volta para a tarefa).
        Com mais de um campo possível, pergunta qual editar."""
        keys = {key: label for key, label, _ in self._task_fields(task)}
        fields = list(dict.fromkeys(f for f in exc.fields if f in keys))
        print(ui.err(f"\nA tarefa não foi salva: {escape_control(str(exc))}"))
        if not fields:
            pause()
            return None
        if len(fields) == 1:
            print(f"Abrindo {keys[fields[0]]} para corrigir.")
            pause()
            return fields[0]
        try:
            return choose("\nO que deseja editar?", [(f, keys[f]) for f in fields], fields[0])
        except Back:
            return None

    def _fix_task_field(self, task: Task, key: Optional[str], title: str) -> None:
        """Abre direto um campo da tarefa (0.10), com a tela limpa."""
        for k, label, func in self._task_fields(task):
            if k == key:
                clear_screen()
                self._header(f"{title}{ui.dot()}{label}")
                try:
                    func(task)
                except Back:
                    pass
                return

    def _destination_conflict(self, task: Task) -> Optional[Tuple[str, List[str]]]:
        """Outra tarefa que gravaria no mesmo lugar do destino (uma sobrescreveria a outra) ou que já copia a
        mesma origem para o mesmo destino (0.10: redundante). Devolve (motivo, campos para corrigir)."""
        from core.backup import MIRROR_DIR, VERSIONS_DIR, top_names

        def same_source(a: str, b: str) -> bool:
            # 0.12: "/srv/x" e "/srv/x/*" copiam os mesmos arquivos
            a, b = split_source(a)[0], split_source(b)[0]
            return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))

        def roots(t: Task) -> set:
            """Nomes que a tarefa ocupa direto na pasta de destino (espelho B e C, sem a pasta da tarefa)."""
            if t.is_database or t.backup_type != "mirror":
                return set()
            if t.mirror_mode == "overwrite":
                # 0.10: o B grava direto no destino; 0.12: "pasta/*" ocupa os nomes do que está dentro dela
                return {n.lower() for names in top_names(t.sources) for n in names}
            if t.mirror_mode == "history":
                return {MIRROR_DIR.lower(), VERSIONS_DIR.lower()}
            return set()

        fix = ["sources", "connection", "folder"] if not task.is_database else ["connection", "folder"]
        places = {c.id: c.place_key() for c in self.conns.load()}

        def same_place(a: str, b: str) -> bool:
            """0.10: mesma conexão ou conexões com o mesmo destino (protocolo, servidor, porta e pasta)."""
            return a == b or (a in places and places.get(a) == places.get(b))

        for o in self.tasks.load():
            if o.id == task.id or not same_place(o.connection_id, task.connection_id):
                continue
            if task.task_folder and o.task_folder and o.dest_folder().lower() == task.dest_folder().lower():
                return f'a tarefa "{o.name}" já usa a pasta "{o.dest_folder()}" neste destino', ["folder", "name",
                                                                                                "connection"]
            if task.task_folder != o.task_folder:
                # Só uma tem a pasta da tarefa: o espelho B/C da outra grava direto na pasta da conexão e não pode
                # cair dentro dela (ex.: origem /srv/Docs no modo B e outra tarefa com a pasta "Docs").
                folder_task, loose = (task, o) if task.task_folder else (o, task)
                folder = folder_task.dest_folder()
                if folder.lower() in roots(loose):
                    return (f'a tarefa "{o.name}" e esta tarefa usariam a mesma pasta "{folder}" neste destino '
                            "(os arquivos se misturariam)"), ["folder", "connection"]
                continue
            if task.task_folder:
                continue   # pastas diferentes no destino: não se misturam
            if not task.is_database and not o.is_database:
                dup = next((s for s in task.sources if any(same_source(s, x) for x in o.sources)), None)
                if dup:
                    return (f'a tarefa "{o.name}" já copia {dup} para o mesmo destino '
                            "(seria redundante)"), fix
            common = roots(task) & roots(o)
            if common and task.mirror_mode == o.mirror_mode == "history":
                return (f'a tarefa "{o.name}" também grava em {MIRROR_DIR}/ neste destino '
                        "(uma sobrescreveria a outra)"), ["folder", "connection"]
            if common:
                return (f'a tarefa "{o.name}" também grava em {sorted(common)[0]}/ neste destino '
                        "(uma sobrescreveria a outra)"), ["folder", "connection"]
        return None

    def _delete_blocked(self, t: Task) -> Optional[str]:
        """0.10: "Apagar no destino" ligado com uma conexão que não conseguiu excluir/mover no último teste."""
        if t.is_database or not t.connection_id or not t.delete_removed or t.backup_type != "mirror" \
                or t.mirror_mode not in ("overwrite", "history"):
            return None
        try:
            conn = self.conns.get(t.connection_id)
        except ConfigError:
            return None
        if not conn.no_delete:
            return None
        action = "mover (modo C)" if t.mirror_mode == "history" else "excluir"
        return (f'a conexão "{conn.name}" não tem permissão para {action} arquivos no destino (último teste), '
                'então a opção "Apagar no destino o que for apagado na origem" não pode ser usada com ela. '
                "Mude o tipo de backup ou a conexão")

    def _resolve_delete_block(self, t: Task) -> None:
        """Mostra o bloqueio da exclusão no destino e pergunta o que editar: tipo de backup ou conexão."""
        if self._resolving_delete:
            return   # já está dentro desta pergunta (o laço de fora confere de novo)
        self._resolving_delete = True
        try:
            while True:
                msg = self._delete_blocked(t)
                if not msg:
                    return
                print(ui.warn(f"\nATENÇÃO: {msg}."))
                try:
                    key = choose("O que deseja editar?", [("type", "Tipo de backup (ex.: não apagar no destino)"),
                                                          ("connection", "Conexão de destino")], "type")
                except Back:
                    return   # ao salvar, o bloqueio aparece de novo
                clear_screen()
                try:
                    (self._edit_type if key == "type" else self._edit_connection)(t)
                except Back:
                    pass
        finally:
            self._resolving_delete = False

    def _save_task(self, task: Task, old: Optional[Task]) -> None:
        if task.is_database:
            task.db_secret_ref = f"db:{task.id}"
            if not self._new_db_password and not self.vault().has(task.db_secret_ref):
                raise TaskError("Tarefa não salva: informe a senha do banco (Editar tarefa > Banco de dados)",
                                ["database"])
        validate_task(task)
        conflict = self._destination_conflict(task)
        if conflict:
            raise TaskError(f"Tarefa não salva: {conflict[0]}. Use outra origem, outra conexão ou ligue a pasta "
                            "da tarefa no destino (com outro nome).", conflict[1])
        blocked = self._delete_blocked(task)
        if blocked:
            raise TaskError(f"Tarefa não salva: {blocked}.", ["type", "connection"])
        if task.is_database and self._new_db_password:
            self.vault().set(task.db_secret_ref, self._new_db_password)   # a senha vai para o cofre, nunca para o JSON
        self._new_db_password = None
        if old is None:
            self.tasks.add(task)
            self.logger.info(f'Tarefa "{task.name}" ({task.id}) criada por {self.me}')
        else:
            self.tasks.update(task)
            self.logger.info(f'Tarefa "{task.name}" ({task.id}) alterada por {self.me}')
        if task.schedule_active and (old is None or not old.schedule_active or old.schedules != task.schedules):
            mark_baseline(self.paths, task.id)  # horários anteriores a agora não rodam
        print(ui.ok("Tarefa salva."))
        self._check_scheduler()
        if old is not None and old.connection_id != task.connection_id:
            self.offer_backup_on_new_destination(task)

    def offer_backup_on_new_destination(self, task: Task) -> None:
        """Depois de trocar o destino: confere se o novo lugar tem os arquivos e oferece o backup."""
        conn = self.connection_of(task)
        print(f"\nConferindo o novo destino ({conn.describe()})...")
        log = Logger(self.paths.logs_dir)
        try:
            password = self.password_for(conn)
            log.add_secret(password)
            if conn.type == "sftp" and not self._ensure_host_trusted(conn, password):
                return
            result = check_destination(task, conn, self.paths, password)
        except (Back, Cancelled):
            raise
        except Exception as exc:  # inclui erros inesperados das bibliotecas: nunca mostra traceback nem senha
            text = str(exc) if isinstance(exc, (TransportError, ConfigError)) else f"{exc.__class__.__name__}: {exc}"
            msg = escape_control(log.redact(text))
            print(ui.err(f"  Não foi possível conferir o novo destino: {msg}"))
            log.warn(f'Conferência do novo destino da tarefa "{task.name}" falhou: {msg}')
            return
        print(f"  Resultado: {result.describe()}.")
        self.logger.info(f'Novo destino da tarefa "{task.name}" conferido: {result.describe()}')
        if result.complete:
            return
        print("  A próxima execução vai enviar todos os arquivos para o novo destino.")
        if ask_yes_no("Executar o backup agora?", True):
            clear_screen()
            self.run(task)

    # -- campos da tarefa (usados na criação e na edição) ------------------- #
    def _edit_name(self, t: Task) -> None:
        while True:
            name = ask(f"Nome da tarefa ({TASK_NAME_RULES})", t.name or None)
            errors = task_name_errors(name)
            if not errors:
                t.name = name
                return
            msg = "; ".join(errors)
            print(ui.err(f"  {msg[:1].upper()}{msg[1:]}."))

    def _edit_sources(self, t: Task) -> None:
        from core.backup import top_names
        print("\n" + ui.section("Origens") + ": pastas ou arquivos a copiar, um por linha. Linha vazia termina.")
        print("  /srv/docs   copia a pasta docs inteira (no destino: docs/...)")
        print("  /srv/docs/* copia só o que está dentro de docs (sem a pasta)")
        print("  Tab completa o caminho (ex.: /ho + Tab = /home/); Tab duas vezes lista as opções.")
        if t.sources:
            print(f"  Atuais: {', '.join(ui.safe(s) for s in t.sources)} (linha vazia agora mantém as atuais)")
        sources: List[str] = []
        while True:
            with completar.paths():
                raw = ask(f"Origem {len(sources) + 1}", required=False)
            if not raw:
                if sources:
                    break
                if t.sources:
                    return
                print("  Informe ao menos uma origem.")
                continue
            typed, contents = split_source(raw.strip())
            path = os.path.abspath(os.path.expanduser(typed))
            source = path.rstrip("/") + CONTENTS_SUFFIX if contents else path
            if contents and os.path.exists(path) and not os.path.isdir(path):
                print(ui.err(f"  {ui.safe(path)} não é uma pasta: o /* só vale para pastas."))
                continue
            if not os.path.exists(path):
                print(f"  Não encontrado: {ui.safe(path)}")
                if not ask_yes_no("  Adicionar mesmo assim?", False):
                    continue
            if any(split_source(s)[0] == path for s in sources):
                print(ui.err(f"  {ui.safe(path)} já está nas origens desta tarefa."))
                continue
            # Com "pasta/*" os arquivos vão direto para o destino: não podem ter o nome de algo de outra origem.
            names = top_names(sources + [source])
            clash = sorted(names[-1] & set().union(*names[:-1])) if len(names) > 1 else []
            if clash:
                print(ui.err(f"  Não adicionada: {ui.safe(', '.join(clash[:5]))} já vem de outra origem e os "
                             "arquivos cairiam no mesmo lugar do destino."))
                print("  Use a pasta completa (sem /*) numa das origens.")
                continue
            sources.append(source)
            if contents:
                print(ui.paint(f"  Só o conteúdo de {ui.safe(path)} será copiado.", "dim"))
        t.sources = sources

    def _edit_excludes(self, t: Task) -> None:
        print("\n" + ui.section("Itens a ignorar") + " (opcional), separados por vírgula. Digite - para não ignorar nada.")
        print("  Exemplos: *.tmp, cache/, node_modules/, Downloads/videos, /home/usuario/grande.iso")
        raw = ask("Ignorar", ", ".join(t.excludes), required=False)
        t.excludes = [] if raw.strip() == "-" else [p.strip() for p in raw.split(",") if p.strip()]

    def _edit_connection(self, t: Task) -> None:
        """Escolhe a conexão da tarefa. 0.7: toda conexão escolhida é testada (mesmo já salva ou a mesma de antes);
        só fica na tarefa se o teste passar. Se falhar, a escolha é feita de novo (0 volta sem mudar nada)."""
        while True:
            # Só vale o cadastro feito nesta escolha: um valor antigo (ex.: conexão cadastrada antes, que falhou
            # e voltou com Back) faria pular o teste de uma conexão escolhida depois.
            self._just_tested = None
            conn = self.pick_connection("Conexão de destino:", allow_new=True, current=t.connection_id or None,
                                        usable_only=True)
            if conn.id == self._just_tested:
                ok = True   # acabou de ser cadastrada: o cadastro já testou e mostrou o resultado
            else:
                clear_screen()
                print(f'Testando a conexão "{conn.name}" antes de usá-la na tarefa...')
                ok = self.test_connection(conn)
            self._just_tested = None
            if ok:
                if t.connection_id and conn.id != t.connection_id:
                    print(ui.ok(f'\nTeste bem-sucedido: a tarefa passa a usar "{conn.name}" (salve as alterações para confirmar).'))
                else:
                    print(ui.ok(f'\nTeste bem-sucedido: a tarefa vai usar "{conn.name}".'))
                pause()
                t.connection_id = conn.id
                if self._delete_blocked(t):
                    self._resolve_delete_block(t)
                return
            if t.connection_id and conn.id != t.connection_id:
                print(ui.err(f'\nO teste falhou: a tarefa continua com a conexão atual ({self._connection_name(t.connection_id)}).'))
            elif t.connection_id:
                print(ui.err("\nO teste falhou: confira a conexão em Conexões > Editar. Ela ficou marcada com falha."))
            else:
                print(ui.err("\nO teste falhou: escolha outra conexão ou corrija esta em Conexões > Editar."))
            pause()
            if t.connection_id:
                return

    def _connection_name(self, conn_id: str) -> str:
        try:
            return self.conns.get(conn_id).name
        except ConfigError:
            return conn_id

    def _edit_task_folder(self, t: Task) -> None:
        print("\nOs arquivos podem ir direto para a pasta da conexão ou para uma pasta com o nome da tarefa.")
        if t.is_database:
            print("  Ex.: <pasta da conexão>/<id>_<data>_<banco>.sql.zip  ou  "
                  f"<pasta da conexão>/{t.name or '<nome da tarefa>'}/<data>_<banco>.sql.zip")
        else:
            print(f"  Ex.: <pasta da conexão>/...  ou  <pasta da conexão>/{t.name or '<nome da tarefa>'}/...")
        t.task_folder = ask_yes_no("Criar no destino uma pasta com o nome da tarefa?", t.task_folder)
        if not t.task_folder:
            others = [o.name for o in self.tasks.load()
                      if o.id != t.id and o.connection_id == t.connection_id and not o.task_folder]
            if others:
                print(ui.warn(f"  ATENÇÃO: {', '.join(others)} também grava(m) direto na pasta desta conexão. Se as origens"))
                print("  tiverem o mesmo nome, os arquivos se misturam. Nesse caso, prefira a pasta da tarefa.")

    def _edit_type(self, t: Task) -> None:
        while True:
            backup_type = choose("\nTipo de backup:", [("mirror", "Espelhado (arquivos crus)"),
                                                       ("compressed", "Compactado (.zip ou .tar.gz)")], t.backup_type)
            try:
                self._edit_type_details(t, backup_type)
                return
            except Back:
                continue   # 0.14: Voltar no formato ou no modo do espelhado volta para o Tipo de backup

    def _edit_type_details(self, t: Task, backup_type: str) -> None:
        if backup_type == "compressed":
            t.archive_format = choose("Formato do compactado:", [
                ("zip", ".zip (abre fácil no Windows e Android)"),
                ("tar.gz", ".tar.gz (guarda permissões do Linux)")], t.archive_format)
            t.delete_removed = False
        else:
            print("\n" + ui.section("Como o espelhado trata arquivos alterados"))
            print("  A) cada execução grava numa pasta nova com data e hora; nada é sobrescrito.")
            print("  B) uma única cópia é atualizada direto no destino; a versão anterior do arquivo se PERDE.")
            print("  C) uma única cópia é atualizada em Origem/; a versão anterior vai para _versoes/<data>/.")
            print()
            t.mirror_mode = choose("Modo do espelhado:", [(k, LABELS[k]) for k in ("per_run", "overwrite", "history")],
                                   t.mirror_mode)
            t.delete_removed = False
            if t.mirror_mode in ("overwrite", "history"):
                print("\nArquivos que sumirem do destino são enviados de novo automaticamente.")
                print("Arquivos apagados na origem continuam no destino, a menos que você ative a opção abaixo.")
                if t.mirror_mode == "history":
                    print("  No modo C eles são movidos para _versoes/ em vez de apagados.")
                t.delete_removed = ask_yes_no("Apagar no destino o que for apagado na origem?", False)
        t.backup_type = backup_type
        if self._delete_blocked(t):
            self._resolve_delete_block(t)   # 0.10: a conexão não consegue excluir/mover no destino

    def _edit_mode(self, t: Task) -> None:
        print("\n" + ui.section("Modo de backup"))
        print("  Incremental: envia só o que mudou desde o último backup (o 1º é completo).")
        print("  Completo: envia todos os arquivos a cada execução.")
        t.mode = choose("Modo de backup:", [("incremental", "Incremental (recomendado)"), ("full", LABELS["full"])],
                        t.mode)

    # -- banco de dados (0.8) ----------------------------------------------- #
    _DB_FIELDS = ("db_engine", "db_port", "db_user", "db_selection", "db_names")

    def _edit_kind(self, t: Task) -> None:
        t.kind = choose("O que esta tarefa vai copiar?", [
            ("files", LABELS["files"]),
            ("database", "Banco de dados (MySQL/MariaDB ou PostgreSQL)")], t.kind)
        if t.is_database:
            # banco de dados: sempre um .zip completo por banco; origens, espelhado e incremental não valem
            t.backup_type, t.archive_format, t.mode, t.mirror_mode = "compressed", "zip", "full", "per_run"
            t.delete_removed, t.sources, t.excludes = False, [], []

    def db_password_for(self, task: Task) -> str:
        try:
            return self.vault().get(task.db_secret_ref)
        except VaultError as exc:
            raise ConfigError(f"{exc}. Edite a tarefa e informe a senha do banco novamente.") from None

    def _current_db_password(self, t: Task) -> Optional[str]:
        """Senha do banco da tarefa: a digitada agora (testada, ainda não salva) ou a do cofre."""
        if self._new_db_password:
            return self._new_db_password
        if t.db_secret_ref and self.vault().has(t.db_secret_ref):
            return self.vault().get(t.db_secret_ref)
        return None

    def _edit_database(self, t: Task) -> None:
        """Banco da tarefa: tipo, porta, usuário e senha (login testado na hora) e quais bancos copiar (leitura
        conferida). Os resultados são sempre mostrados e nada muda na tarefa se o usuário cancelar."""
        cand = copy.deepcopy(t)
        info, typed = self._ask_database(cand, t)
        before = self._new_db_password
        if typed:
            self._new_db_password = typed      # a escolha dos bancos usa a senha nova (já testada)
        try:
            self._edit_db_selection(cand, info)
        except BaseException:
            self._new_db_password = before
            raise
        for name in self._DB_FIELDS:
            setattr(t, name, getattr(cand, name))

    def _ask_database(self, cand: Task, original: Task) -> Tuple["db.ServerInfo", Optional[str]]:
        """Pede tipo, porta, usuário e senha e testa o login até passar. Devolve (bancos do servidor, senha
        digitada ou None se manteve a atual). Cancelar lança Back."""
        print("\n" + ui.section("Banco de dados") + f": na própria máquina ({DB_HOST})")
        pending: Optional[str] = None
        while True:
            engine = choose("Tipo do banco:", [(k, LABELS[k]) for k in DB_ENGINES], cand.db_engine or "mysql")
            try:
                tools = db.find_tools(engine)
            except db.DatabaseError as exc:
                print(ui.err(f"  {escape_control(str(exc))}"))
                continue
            if engine != cand.db_engine:
                cand.db_engine, cand.db_port, cand.db_selection, cand.db_names = engine, 0, "all", []
                pending = None
            port = ask_int("Porta", cand.effective_db_port(), 1, 65535)
            cand.db_port = 0 if port == DB_DEFAULT_PORTS[engine] else port
            cand.db_user = ask("Usuário do banco", cand.db_user or None)
            # "Enter mantém a atual" só para o mesmo tipo de banco: a senha de um não vai para o outro.
            current = pending or (self._current_db_password(original) if engine == original.db_engine else None)
            typed = ask_password("Senha do banco" + (" (Enter mantém a atual)" if current else ""),
                                 confirm=True, allow_empty_keep=bool(current))
            password = typed or current
            if typed:
                pending = typed
            clear_screen()
            info = self._test_db_login(cand, password or "", tools)
            if info is not None:
                return info, pending
            try:
                action = choose("\nO teste falhou. Confira os dados do banco. O que deseja fazer?", [
                    ("edit", "Corrigir os dados do banco e testar de novo"),
                    ("cancel", "Cancelar (os dados do banco ficam como estavam)")], "edit")
            except Back:
                action = "cancel"
            if action == "cancel":
                raise Back()

    def _test_db_login(self, t: Task, password: str, tools: "db.Tools") -> Optional["db.ServerInfo"]:
        """Teste do banco: programas instalados, login e bancos encontrados. Mostra o resultado."""
        params = db.params_for(t, password)
        log = Logger(self.paths.logs_dir)
        log.add_secret(password)
        print(ui.section("Teste do banco") + f": {ui.safe(params.label)}")
        version = db.tool_version(tools)
        print("  Programas do banco: " + ui.ok("OK") + f" ({escape_control(version)})")
        try:
            info = db.server_info(params, tools, self.paths.tmp_dir)
            problem = db.version_problem(t.db_engine, version, info)
            if problem:
                raise db.DatabaseError(problem)
        except db.DatabaseError as exc:
            msg = escape_control(log.redact(str(exc)))
            print("  Login: " + ui.err("FALHOU") + f": {msg}")
            log.error(f"Teste do banco ({params.label}) falhou: {msg}")
            return None
        print("  Login: " + ui.ok("OK") + f" (servidor {escape_control(info.version)})")
        names = sorted(info.databases)
        print(f"  Bancos encontrados: {len(names)}"
              + (f" ({ui.safe(', '.join(names))})" if names else " (nenhum além dos internos do banco)"))
        if info.skipped:
            print(ui.warn(f"  {info.skipped} banco(s) com nome que não é UTF-8 válido não podem ser copiados."))
        log.ok(f"Teste do banco ({params.label}): login OK, {len(names)} banco(s)")
        return info

    def _edit_db_selection(self, t: Task, info: Optional["db.ServerInfo"] = None) -> None:
        """Quais bancos copiar. A leitura (só a estrutura) de cada banco escolhido é conferida na hora e o
        resultado mostrado; a escolha só fica na tarefa se passar. Cancelar lança Back."""
        password = self._current_db_password(t)
        try:
            if not password or t.db_engine not in DB_ENGINES:
                raise db.DatabaseError("informe antes os dados do banco (Banco de dados: tipo, porta, usuário e senha)")
            tools = db.find_tools(t.db_engine)
        except db.DatabaseError as exc:
            print(ui.err(f"\n{escape_control(str(exc))}"))
            pause()
            raise Back() from None
        if info is None:
            clear_screen()
            info = self._test_db_login(t, password, tools)
            if info is None:
                print(ui.err("\nNão foi possível consultar os bancos: confira os dados do banco "
                             "(Banco de dados: tipo, porta, usuário e senha)."))
                pause()
                raise Back()
        names = sorted(info.databases)
        while True:
            selection = choose("\nQuais bancos copiar?", [
                ("all", "Todos os bancos (os criados depois também entram)"),
                ("only", "Só alguns"),
                ("except", "Todos, menos alguns")], t.db_selection)
            chosen: List[str] = []
            if selection != "all":
                if not names:
                    print(ui.warn("  O servidor não tem bancos para escolher (além dos internos do banco)."))
                    continue
                picked = self._ask_db_names(names, info, t.db_names if selection == t.db_selection else [], selection)
                if picked is None:
                    continue          # 0: volta para a escolha "todos / só alguns / todos, menos alguns"
                chosen = picked
            targets, _ = db.select_databases(selection, chosen, info)
            if self._test_db_read(t, password, tools, targets):
                t.db_selection, t.db_names = selection, chosen
                print(ui.ok("\nTeste bem-sucedido: o banco está pronto para o backup."))
                pause()
                return
            try:
                action = choose("\nA leitura de algum banco falhou. O que deseja fazer?", [
                    ("pick", "Escolher os bancos de novo"),
                    ("cancel", "Cancelar (a escolha dos bancos fica como estava)")], "pick")
            except Back:
                action = "cancel"
            if action == "cancel":
                raise Back()

    @staticmethod
    def _ask_db_names(names: List[str], info: "db.ServerInfo", current: List[str],
                      selection: str) -> Optional[List[str]]:
        """Números dos bancos (separados por vírgula). 0 volta (devolve None)."""
        print("\n" + ui.section("Bancos do servidor"))
        for i, name in enumerate(names, 1):
            size = info.databases.get(name, 0)
            extra = " (sem acesso)" if size < 0 else f" ({human_size(size)})"
            print(f"  {i:>2}  {ui.safe(name)}" + ui.paint(extra, "dim"))
        default = ",".join(str(names.index(n) + 1) for n in current if n in names) or None
        print(ui.paint("   0  Voltar", "dim"))
        prompt = ("Números dos bancos a copiar" if selection == "only"
                  else "Números dos bancos que NÃO serão copiados") + " (separados por vírgula, ex.: 1,3)"
        while True:
            raw = ask(prompt, default)
            if raw.strip() == "0":
                return None
            try:
                numbers = sorted({int(x) for x in re.split(r"[,\s]+", raw.strip()) if x})
            except ValueError:
                numbers = []
            if numbers and all(1 <= n <= len(names) for n in numbers):
                return [names[n - 1] for n in numbers]
            print(f"  Use os números da lista (1 a {len(names)}), separados por vírgula.")

    def _test_db_read(self, t: Task, password: str, tools: "db.Tools", targets: List[str]) -> bool:
        """Lê só a estrutura de cada banco escolhido (confere as permissões) e mostra o resultado."""
        params = db.params_for(t, password)
        log = Logger(self.paths.logs_dir)
        log.add_secret(password)
        print("\n" + ui.section("Leitura dos bancos escolhidos") + " (só a estrutura, para conferir as permissões)")
        if not targets:
            print("  Nenhum banco para ler agora: os bancos criados depois entram automaticamente.")
            return True
        failed = []
        for name in targets:
            try:
                db.check_dump(params, tools, name, self.paths.tmp_dir)
                print(f"  {ui.safe(name)}: " + ui.ok("OK"))
            except db.DatabaseError as exc:
                failed.append(name)
                msg = escape_control(log.redact(str(exc)))
                print(f"  {ui.safe(name)}: " + ui.err("FALHOU") + f": {msg}")
                log.error(f"Teste do banco ({params.label}): leitura de {name} falhou: {msg}")
        if failed:
            print(ui.err(f"  Resultado: FALHOU ({len(failed)} de {len(targets)} banco(s))."))
            return False
        print(ui.ok(f"  Resultado: {len(targets)} banco(s) lido(s) com sucesso."))
        log.ok(f"Teste do banco ({params.label}): leitura de {len(targets)} banco(s) OK")
        return True

    def _edit_schedules(self, t: Task) -> None:
        while True:
            state = "nenhum" if not t.schedules else (ui.ok("LIGADO") if t.schedule_enabled else ui.warn("DESLIGADO"))
            print("\n" + ui.section("Agendamento") + ": " + state)
            for i, s in enumerate(t.schedules, 1):
                print(f"  {i}. {describe_schedule(s)}")
            options = [("add", "Adicionar agendamento")]
            if t.schedules:
                options.append(("toggle", "Desligar o agendamento" if t.schedule_enabled else "Ligar o agendamento"))
            options.append(("done", "Concluir"))
            if t.schedules:
                options.append(("del", "Remover agendamento"))  # excluir: sempre a penúltima (antes do Voltar)
            action = choose("O que deseja fazer?", options, "done" if t.schedules else "add")
            if action == "done":
                return
            if action == "add":
                t.schedules.append(self._new_schedule())
                t.schedule_enabled = True
            elif action == "toggle":
                t.schedule_enabled = not t.schedule_enabled
            else:
                n = ask_int("Número do agendamento a remover (0 = nenhum)", 0, 0, len(t.schedules))
                if n:
                    t.schedules.pop(n - 1)

    @staticmethod
    def _ask_start(label: str, with_time: bool) -> Optional[datetime]:
        """Início do agendamento: AGORA (padrão) ou data e depois hora. None = agora."""
        when = choose(f"{label}:", [("now", "AGORA"), ("pick", "Escolher data" + (" e hora" if with_time else ""))],
                      "now")
        if when == "now":
            return None
        day = ask_date("Data (DD/MM/AAAA)", datetime.now().strftime("%d/%m/%Y"))
        if not with_time:
            return datetime(day.year, day.month, day.day)
        hh = ask_time("Hora (HH:MM)", datetime.now().strftime("%H:%M"))
        return datetime.strptime(f"{day.isoformat()} {hh}", DT_FMT)

    def _new_schedule(self) -> Dict[str, Any]:
        now = datetime.now().replace(second=0, microsecond=0)
        kind = choose("\nAgendar por:", [
            ("once", "Data específica (uma vez)"),
            ("daily", "Todo dia num horário"),
            ("interval", "A cada quanto tempo (minutos ou horas)"),
            ("weekly", "A cada quantas semanas"),
            ("monthly", "A cada quantos meses")])
        if kind == "once":
            while True:
                day = ask_date("Data (DD/MM/AAAA)", (now + timedelta(days=1)).strftime("%d/%m/%Y"))
                hh = ask_time("Hora (HH:MM)", "22:00")
                at = datetime.strptime(f"{day.isoformat()} {hh}", DT_FMT)
                if at > now:
                    return {"type": "once", "at": at.strftime(DT_FMT)}
                print("  Essa data e hora já passaram.")
        if kind == "daily":
            return {"type": "daily", "time": ask_time("Hora (HH:MM)", "22:00")}
        if kind == "interval":
            unit = choose("Unidade:", [("min", "Minutos"), ("h", "Horas")], "h")
            n = ask_int("A cada quantos" + (" minutos" if unit == "min" else " horas"), 1 if unit == "h" else 30,
                        1, 60 * 24 * 365 if unit == "min" else 24 * 365)
            start = self._ask_start("Iniciar", with_time=True)
            # AGORA: a primeira execução acontece no próximo minuto.
            start = start or now + timedelta(minutes=1)
            return {"type": "interval", "minutes": n if unit == "min" else n * 60, "start": start.strftime(DT_FMT)}
        if kind == "weekly":
            n = ask_int("A cada quantas semanas (1 = toda semana)", 1, 1, 52)
            wd = choose("Dia da semana:", [(str(i), name.capitalize()) for i, name in enumerate(WEEKDAYS)], "4")
            hh = ask_time("Hora (HH:MM)", "23:00")
            start = self._ask_start("Começar a contar as semanas a partir de", with_time=False) or now
            return {"type": "weekly", "weeks": n, "weekday": int(wd), "time": hh, "start": start.date().isoformat()}
        n = ask_int("A cada quantos meses (1 = todo mês)", 1, 1, 120)
        day = ask_int("Dia do mês (se o mês for menor, usa o último dia)", 1, 1, 31)
        hh = ask_time("Hora (HH:MM)", "02:00")
        start = self._ask_start("Começar a contar os meses a partir de", with_time=False) or now
        return {"type": "monthly", "months": n, "day": day, "time": hh, "start": start.strftime("%Y-%m")}

    # -- editar ------------------------------------------------------------- #
    def _task_fields(self, t: Task) -> List[Tuple[str, str, Callable[[Task], None]]]:
        """Campos editáveis da tarefa: (chave usada nos erros, rótulo, função que edita)."""
        if t.is_database:
            return [
                ("name", "Nome", self._edit_name),
                ("database", "Banco de dados (tipo, porta, usuário e senha)", self._edit_database),
                ("db_selection", "Bancos copiados", self._edit_db_selection),
                ("connection", "Conexão de destino", self._edit_connection),
                ("folder", "Pasta da tarefa no destino", self._edit_task_folder),
                ("schedules", "Agendamento", self._edit_schedules),
            ]
        return [
            ("name", "Nome", self._edit_name),
            ("sources", "Origens", self._edit_sources),
            ("excludes", "Itens ignorados", self._edit_excludes),
            ("connection", "Conexão de destino", self._edit_connection),
            ("folder", "Pasta da tarefa no destino", self._edit_task_folder),
            ("type", "Tipo de backup", self._edit_type),
            ("mode", "Modo (incremental ou completo)", self._edit_mode),
            ("schedules", "Agendamento", self._edit_schedules),
        ]

    def field_editor(self, task: Task, title: str, draft: Optional[Task] = None,
                     start: Optional[str] = None) -> Optional[Task]:
        """Mostra a tarefa e pergunta o que editar. Devolve a tarefa alterada ou None (descartado).
        0.10: os campos alterados aparecem em ciano; ao escolher um campo a tela mostra só ele.
        `draft`: alterações já feitas (ex.: depois de um erro ao salvar); `start`: campo aberto logo de início."""
        draft = copy.deepcopy(draft if draft is not None else task)
        pwd0 = self._new_db_password
        if start:
            self._fix_task_field(draft, start, title)
        while True:
            clear_screen()
            self._header(title)
            print(self.describe_task(draft, compare=task))
            print()
            fields = self._task_fields(draft)
            options = [(str(i), label) for i, (_, label, _) in enumerate(fields)]
            options.append(("save", "Salvar alterações"))
            changed = draft != task or self._new_db_password != pwd0
            try:
                key = choose("O que deseja editar?", options, "save" if changed else None)
            except Back:
                if not changed or ask_yes_no("Descartar as alterações feitas?", True):
                    self._new_db_password = pwd0
                    return None
                continue
            if key == "save":
                return draft
            self._fix_task_field(draft, fields[int(key)][0], title)

    def edit_task(self) -> None:
        self.edit_this_task(self.pick_task("Qual tarefa editar?"))

    def edit_this_task(self, task: Task) -> None:
        self._new_db_password = None
        draft: Optional[Task] = None
        start: Optional[str] = None
        try:
            while True:
                edited = self.field_editor(task, "Editar tarefa", draft, start)
                if edited is None or (edited == task and not self._new_db_password):
                    print("Nada foi alterado.")
                    return
                try:
                    self._save_task(edited, task)
                    return
                except TaskError as exc:
                    # 0.10: continua na edição, com as alterações, e abre o campo a corrigir
                    draft, start = edited, self._show_save_error(edited, exc)
        finally:
            self._new_db_password = None

    # -- excluir ------------------------------------------------------------ #
    def delete_task(self) -> None:
        self.delete_this_task(self.pick_task("Qual tarefa excluir?"))

    def delete_this_task(self, task: Task, show: bool = True) -> None:
        if show:
            clear_screen()
            print(self.describe_task(task))
        print(ui.warn("\nOs arquivos já copiados no destino NÃO serão apagados."))
        if not ask_yes_no(f'Excluir a tarefa "{task.name}"?', False):
            print("Nada foi excluído.")
            return
        print(f"\nPara confirmar, digite o nome da tarefa exatamente como abaixo:\n  {task.name}")
        typed = _input("Nome da tarefa: ")
        if typed != task.name:
            print(ui.err("O nome não confere. Nada foi excluído."))
            return
        self.tasks.remove(task.id)
        if task.is_database:
            try:
                # senha do banco (0.8): sempre a desta tarefa, nunca a referência lida do JSON
                self.vault().delete(f"db:{task.id}")
            except VaultError:
                pass
        try:
            manifest_path(self.paths, task).unlink()
        except OSError:
            pass
        state = load_state(self.paths)
        if state.pop(task.id, None) is not None:
            save_state(self.paths, state)
        self.logger.info(f'Tarefa "{task.name}" ({task.id}) excluída por {self.me}')
        print(ui.ok("Tarefa excluída."))

    # -- executar ----------------------------------------------------------- #
    def run(self, task: Task, interactive: bool = True) -> int:
        conn = self.connection_of(task)
        password = self.password_for(conn)
        db_password = self.db_password_for(task) if task.is_database else None
        if conn.type == "sftp" and interactive:
            if not self._ensure_host_trusted(conn, password):
                return 1
        echo_logger = Logger(self.paths.logs_dir, echo=True, echo_style=ui.log_line)
        try:
            result = run_task(task, conn, self.paths, password, echo_logger, db_password=db_password,
                              started_by=self.me)
        except BackupError as exc:
            print(f"\n{exc}")
            return 1
        style = {"ok": "ok", "nothing": "ok", "partial": "warn"}.get(result.status, "err")
        print("\n" + ui.section("Resultado") + ": " + ui.paint(result.label, style)
              + f". Log completo em {echo_logger.current_file}")
        return 0 if result.status in ("ok", "nothing") else 1

    def run_menu(self) -> None:
        task = self.pick_task("Qual tarefa executar?")
        clear_screen()
        if os.name != "posix" or not sys.stdin.isatty():
            self.run(task)          # sem terminal (ou Windows): executa aqui mesmo, como antes
            return
        self.run_in_background(task)

    # -- execução em segundo plano (0.14) ------------------------------------ #
    def run_in_background(self, task: Task) -> None:
        """Executa a tarefa num processo próprio (continua mesmo saindo do menu) e acompanha na tela.
        Enter volta ao menu com a tarefa rodando; Ctrl+C pergunta se quer parar a tarefa."""
        self._reap()
        st = last_run_status(self.paths, task)
        if st and st[0] == "running":
            print(ui.warn(f'A tarefa "{ui.safe(task.name)}" já está em andamento (agendador ou outra execução).'))
            if ask_yes_no("Acompanhar a execução?", True):
                self.watch_run(task, None)
            return
        conn = self.connection_of(task)
        # As senhas são conferidas aqui: o processo da execução não tem tela, e um erro dele (cofre sem a senha)
        # sumiria sem aviso. O processo lê as senhas de novo do cofre (nunca pela linha de comando).
        password = self.password_for(conn)
        if task.is_database:
            self.db_password_for(task)
        if conn.type == "sftp" and not self._ensure_host_trusted(conn, password):
            return
        log_file = self.logger.current_file
        offset = log_file.stat().st_size if log_file.exists() else 0
        launched = time.time()
        proc = subprocess.Popen([sys.executable, "-I", MAIN_PY, "executar", task.id], cwd="/",
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)   # sessão própria: não morre com o terminal nem com o menu
        self._children.append(proc)
        self.logger.info(f'Tarefa "{task.name}" ({task.id}) executada em segundo plano por {self.me}')
        self.watch_run(task, proc, log_file, offset, launched)

    def _reap(self) -> None:
        """Recolhe as execuções em segundo plano que já terminaram (não deixa processos zumbis)."""
        self._children = [p for p in self._children if p.poll() is None]

    def watch_run(self, task: Task, proc: Optional["subprocess.Popen"], log_file: Optional[Path] = None,
                  offset: Optional[int] = None, launched: Optional[float] = None) -> None:
        """`launched`: quando este menu abriu o processo. Se a situação gravada for anterior, a execução não
        começou (ex.: trava com o agendador, erro antes do log) e o resultado é Erro, não a situação antiga."""
        import select
        self._header(f"Executando {task.name}")
        print(ui.paint(" Enter: voltar ao menu (a tarefa continua)  ·  Ctrl+C: parar a tarefa\n", "dim"))
        if log_file is None:
            log_file = self.logger.current_file
            offset = log_file.stat().st_size if log_file.exists() else 0
        pos, shown, last_shown = offset or 0, None, 0.0
        while True:
            try:
                if self.logger.current_file != log_file and self.logger.current_file.exists():
                    pos = self._print_log_from(log_file, pos)    # virou o dia: termina o arquivo de ontem
                    log_file, pos = self.logger.current_file, 0
                pos = self._print_log_from(log_file, pos)
                running = proc.poll() is None if proc is not None else \
                    (last_run_status(self.paths, task) or ("", 0))[0] == "running"
                if not running:
                    self._print_log_from(log_file, pos)
                    st = last_run_status(self.paths, task)
                    label = RUN_STATUS.get(st[0], "?") if st else "?"
                    if proc is not None and launched is not None and (st is None or st[1] < launched):
                        # a situação é de uma execução anterior: não mostra "Concluída" de outra vez
                        code = proc.returncode
                        why = ("a tarefa já estava em execução em outro processo" if st and st[0] == "running"
                               else f"a execução não começou (código {code})")
                        print("\n" + ui.section("Resultado") + ": " + ui.status("Erro") + f" ({why}). "
                              f"Para ver o motivo: tick-bkp executar {task.id}")
                        self._reap()
                        return
                    print("\n" + ui.section("Resultado") + ": " + ui.status(label) + f". Log completo em {log_file}")
                    self._reap()
                    return
                info = run_progress(self.paths, task)
                text = progress_label(info)
                if info and isinstance(info.get("eta"), (int, float)) and info["eta"] >= 60:
                    text += f" · termina em ~{eta_words(info['eta'])}"
                if text != shown or time.time() - last_shown > 30:
                    print(ui.paint(f"  {ui.status_plain(text)}", "dim"))
                    shown, last_shown = text, time.time()
                ready, _, _ = select.select([sys.stdin], [], [], 0.5)
                if ready:
                    sys.stdin.readline()
                    # de volta ao menu, o resumo de Tarefas já mostra "Em andamento - 42%"
                    raise Back()
            except KeyboardInterrupt:
                print()
                if proc is None:
                    print(ui.warn("Esta execução não foi aberta por este menu (ex.: agendador): ela continua."))
                    raise Back() from None
                try:
                    stop = ask_yes_no("Parar a tarefa agora? (fica registrada como Erro)", False)
                except (KeyboardInterrupt, Cancelled):
                    stop = False
                if stop and proc.poll() is None:
                    os.kill(proc.pid, signal.SIGINT)   # o processo registra a interrupção no log, como o Ctrl+C
                    print(ui.warn("Parando a tarefa..."))

    def _print_log_from(self, path: Path, pos: int) -> int:
        """Mostra as linhas novas do log a partir da posição `pos` e devolve a nova posição."""
        try:
            with open(path, "rb") as fh:
                fh.seek(pos)
                data = fh.read()
        except OSError:
            return pos
        end = data.rfind(b"\n") + 1      # só linhas completas
        for line in data[:end].decode("utf-8", "replace").splitlines():
            print(ui.log_line(line))
        return pos + end

    def tasks_menu(self) -> None:
        # 0.12 (decisão do usuário): só a ação no nome; Detalhar (antes "Listar") é a 5 e Logs a 6, depois de
        # Excluir (a regra "Excluir é a penúltima" deixou de valer em Tarefas e Conexões).
        self._submenu("Tarefas", [("Criar", self.create_task),
                                  ("Editar", self.edit_task),
                                  ("Executar", self.run_menu),
                                  ("Excluir", self.delete_task),
                                  ("Detalhar", self.list_tasks),
                                  ("Logs", self.task_logs)],
                      top=self._print_tasks_summary)

    # -- testar conexão ----------------------------------------------------- #
    def _ensure_host_trusted(self, conn: Connection, password: Optional[str]) -> bool:
        """SFTP: se o servidor for novo, mostra a impressão digital e pede confirmação."""
        transport = create_transport(conn, password, self.paths.known_hosts)
        try:
            transport.connect()
            return True
        except HostKeyUnknown as exc:
            from transport.sftp import trust_host_key
            print(f"\nPrimeira conexão com {exc.host}. Impressão digital da chave do servidor:")
            print(f"  {exc.key_type} {exc.fingerprint}")
            print("Confira com o administrador do servidor antes de aceitar.")
            if ask_yes_no("Confiar neste servidor?", False):
                trust_host_key(self.paths.known_hosts, conn.host, conn.effective_port(), exc.key)
                self.logger.info(f"Chave do servidor {exc.host} ({exc.fingerprint}) marcada como confiável por {self.me}")
                return True
            return False
        except HostKeyMismatch as exc:
            print(ui.err(f"\nPERIGO: {exc}"))
            self.logger.error(str(exc))
            return False
        except TransportError:
            return True  # outros erros aparecem na execução/teste com detalhes
        finally:
            transport.close()

    def test_connection(self, conn: Optional[Connection] = None, password: Optional[str] = None,
                        mark: bool = True) -> bool:
        """Testa login, gravação e leitura no destino e mostra o resultado. Devolve True se passou.
        `password`: senha ainda não salva (cadastro/edição). `mark`: grava o resultado na conexão salva."""
        conn = conn or self.pick_connection("Testar qual conexão?")
        ok = self._test_connection(conn, password)
        no_delete = self.last_test_no_delete if ok else conn.no_delete
        if mark and (conn.test_failed != (not ok) or conn.no_delete != no_delete):
            try:
                saved = self.conns.get(conn.id)
                saved.test_failed = conn.test_failed = not ok
                saved.no_delete = conn.no_delete = no_delete
                self.conns.update(saved)
            except ConfigError:
                pass
        return ok

    def _test_connection(self, conn: Connection, password: Optional[str]) -> bool:
        """Testa login, gravação, leitura e (0.10) exclusão e movimentação no destino, com tempo limite.
        Devolve True se o destino pode ser usado; `self.last_test_no_delete` diz se excluir/mover falhou."""
        self.last_test_no_delete = False
        if password is None and conn.needs_secret():
            try:
                password = self.password_for(conn)
            except ConfigError as exc:
                print("\n  " + ui.err("FALHOU") + f": {escape_control(str(exc))}")
                return False
        if conn.type == "sftp" and not self._ensure_host_trusted(conn, password):
            print("  " + ui.err("FALHOU") + ": o servidor SFTP não foi aceito como confiável")
            return False
        log = Logger(self.paths.logs_dir)
        log.add_secret(password)
        print("\n" + ui.section("Teste da conexão") + f": {conn.describe()}")
        transport = create_transport(conn, password, self.paths.known_hosts)
        probe, moved = ".tick-bkp-teste", ".tick-bkp-teste-movido"
        fd, local = tempfile.mkstemp(prefix="tick-teste-", dir=str(self.paths.tmp_dir))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(b"TICK-BKP teste de conexao\n")
            mtime = os.stat(local).st_mtime
            with _time_limit(TEST_TIMEOUT):
                transport.connect()
                print("  Conexão e login: " + ui.ok("OK"))
                transport.makedirs("")
                transport.upload(local, probe, mtime)
                st = transport.stat(probe)
                if st is None or st.size != os.path.getsize(local):
                    raise TransportError("o arquivo de teste não foi gravado corretamente")
                print("  Gravação e leitura: " + ui.ok("OK"))
                print("  Preserva data do arquivo: " + ("sim" if st.mtime and abs(st.mtime - mtime) <= 2 else
                                                       "não (a verificação usa a data do envio)"))
                problem = self._test_delete(transport, probe, moved)
            if problem:
                self.last_test_no_delete = True
                print("  Excluir e mover no destino: " + ui.warn("SEM PERMISSÃO") + f" ({escape_control(log.redact(problem))})")
                print(ui.warn('  Tarefas com "Apagar no destino o que for apagado na origem" não podem usar esta conexão.'))
                log.warn(f'Teste da conexão "{conn.name}": sem permissão para excluir/mover no destino ({problem})')
            else:
                print("  Excluir e mover no destino: " + ui.ok("OK"))
            log.ok(f'Teste da conexão "{conn.name}": OK')
            print(ui.ok("  Resultado: destino pronto para uso."))
            return True
        except Exception as exc:  # inclui erros inesperados das bibliotecas: nunca mostra traceback
            msg = log.redact(str(exc)) if isinstance(exc, TransportError) else log.redact(f"{exc.__class__.__name__}: {exc}")
            print("  " + ui.err("FALHOU") + f": {escape_control(msg)}")
            log.error(f'Teste da conexão "{conn.name}" falhou: {msg}')
            for name in (probe, moved):
                try:
                    with _time_limit(15):
                        transport.remove(name)  # não deixa o arquivo de teste no destino
                except Exception:
                    pass
            return False
        finally:
            transport.close()
            try:
                os.unlink(local)
            except OSError:
                pass

    @staticmethod
    def _test_delete(transport, probe: str, moved: str) -> Optional[str]:
        """0.10: move o arquivo de teste (como o modo C faz com a versão antiga) e o exclui, conferindo no destino
        que cada passo aconteceu de verdade (alguns servidores FTP respondem "não existe" ao negar a exclusão).
        Devolve o problema encontrado ou None. Se não conseguir apagar, avisa que o arquivo ficou no destino."""
        problem: Optional[str] = None
        current = probe
        try:
            try:
                transport.remove(moved)   # sobra de um teste anterior interrompido
            except TransportError:
                pass
            transport.rename(probe, moved)
            if transport.stat(moved) is None or transport.stat(probe) is not None:
                raise TransportError("o arquivo de teste não foi movido")
            current = moved
        except TransportError as exc:
            problem = f"mover: {exc}"
        try:
            transport.remove(current)
            if transport.stat(current) is not None:
                raise TransportError("o servidor não apagou o arquivo de teste")
        except TransportError as exc:
            problem = (problem + "; " if problem else "") + f"excluir: {exc}"
            print(ui.warn(f"  O arquivo de teste {current} ficou no destino: apague-o à mão."))
        return problem

    # -- logs --------------------------------------------------------------- #
    def show_logs(self) -> None:
        self._header("Logs")
        files = self.logger.recent_files()
        if not files:
            print("\nNenhum log ainda.")
            return
        key = choose("\nLogs (mais recentes primeiro):", [(str(i), f.name) for i, f in enumerate(files)], "0")
        path = files[int(key)]
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        # 0.12: como no less (setas, PgUp/PgDn, / busca, q sai), aberto no fim: o mais novo fica embaixo.
        paginar.show("\n".join(ui.log_line(line) for line in text.rstrip().split("\n")) or "(vazio)",
                     f"Log de {path.stem}", fim=True)
        raise Back()   # volta direto ao menu, sem "Pressione Enter"

    def task_logs(self) -> None:
        """0.12: Tarefas > Logs: as últimas execuções da tarefa escolhida, buscadas nos logs."""
        from core.logger import task_history
        task = self.pick_task("Ver os logs de qual tarefa?")
        lines = task_history(self.paths.logs_dir, task.id, task.name)
        if not lines:
            print(f'\nNenhum registro da tarefa "{ui.safe(task.name)}" nos logs ainda.')
            return
        paginar.show("\n".join(ui.log_line(line) for line in lines), f'Logs da tarefa {ui.safe(task.name)}',
                     fim=True)
        raise Back()

    def show_help(self) -> None:
        """0.12: menu principal > Help: o guia (README.md instalado com o programa), como no less."""
        paginar.show(help_text(), "Help", fim=False)
        raise Back()

    # -- laços dos menus ---------------------------------------------------- #
    def _run_action(self, func: Callable[[], None]) -> bool:
        """Executa a ação. Devolve False se o usuário escolheu Voltar."""
        try:
            func()
        except Back:
            return False
        except (Cancelled, KeyboardInterrupt):
            print(ui.warn("\nOperação cancelada."))
        except (ConfigError, VaultError) as exc:
            print(ui.err(f"\nErro: {escape_control(str(exc))}"))
        except Exception as exc:  # erro inesperado: registra e volta ao menu, sem traceback na tela
            text = self.logger.redact(f"{exc.__class__.__name__}: {exc}")
            self.logger.error(f"Erro inesperado no menu: {text}")
            print(ui.err(f"\nErro inesperado: {text}. Detalhes no log."))
        return True

    def _header(self, title: str) -> None:
        print(ui.header(title, self.me))

    def _submenu(self, title: str, actions: List[Tuple[str, Callable[[], None]]],
                 top: Optional[Callable[[], None]] = None) -> None:
        while True:
            clear_screen()
            self._header(title)
            if top is not None:
                top()   # 0.12: resumo das tarefas ou das conexões acima do menu
            print(ui.section("Menu"))
            for i, (label, _) in enumerate(actions, 1):
                print(ui.option(i, label))
            print(ui.option(0, "Voltar"))
            n = ask_int("Opção", None, 0, len(actions))
            if n == 0:
                return
            clear_screen()
            if self._run_action(actions[n - 1][1]):
                pause()

    def _print_recent_tasks(self, limit: int = 3) -> None:
        """Tela inicial: as últimas tarefas executadas e a situação de cada uma."""
        try:
            tasks = self.tasks.load()
        except ConfigError:
            return
        if not tasks:
            return
        rows = []
        for t in tasks:
            st = last_run_status(self.paths, t)
            rows.append((st[1] if st else -1.0, t, st))
        rows.sort(key=lambda r: r[0], reverse=True)
        width = min(30, max(len(t.name) for _, t, _ in rows[:limit])) + 2
        table, styles = [], []
        for when, t, st in rows[:limit]:
            if st is None:
                table.append((escape_control(t.name), ui.status_plain("Nunca executada"), "-"))
                styles.append("dim")
            else:
                label = self._status_label(t, st)
                table.append((escape_control(t.name), ui.status_plain(label),
                              time.strftime("%d/%m %H:%M", time.localtime(when))))
                styles.append({"Concluída": "ok"}.get(label, "warn" if st[0] == "running" else "err"))
        print(ui.section("Últimas tarefas"))
        print(ui.table([("Tarefa", max(width, 8)), ("Situação", 24), ("Horário", 12)], table,
                       row_styles=[[None, st, None] for st in styles]))
        print(ui.sep())

    def _print_tasks_summary(self) -> None:
        """0.12: resumo de todas as tarefas no topo de Tarefas."""
        try:
            tasks = self.tasks.load()
        except ConfigError:
            return
        if not tasks:
            print("\n  Nenhuma tarefa cadastrada.\n")
            return
        width = min(20, max(len(t.name) for t in tasks)) + 2   # cabe em 80 colunas
        rows, styles = [], []
        now = datetime.now()
        for t in tasks:
            st = last_run_status(self.paths, t)
            if st is None:
                label, when, style = "Nunca executada", "-", "dim"
            else:
                label = self._status_label(t, st)
                when = time.strftime("%d/%m %H:%M", time.localtime(st[1]))
                style = {"Concluída": "ok"}.get(label, "warn" if st[0] == "running" else "err")
            if not t.schedules:
                agenda = "manual"
            elif not t.schedule_enabled:
                agenda = "desligado"
            else:
                nxt = next_run(t.schedules, now)
                agenda = f"{nxt:%d/%m %H:%M}" if nxt else "sem próximo"
            rows.append((ui.safe(t.name), ui.status_plain(label), when, agenda))
            styles.append([None, style, None, None])
        print(ui.section("Tarefas"))
        print(ui.table([("Tarefa", max(width, 8)), ("Situação", 24), ("Última execução", 17), ("Agendamento", 12)],
                       rows, row_styles=styles))
        print(ui.sep())

    def _print_connections_summary(self) -> None:
        """0.12: resumo de todas as conexões no topo de Conexões."""
        try:
            conns = self.conns.load()
            tasks = self.tasks.load()
        except ConfigError:
            return
        if not conns:
            print("\n  Nenhuma conexão cadastrada.\n")
            return
        width = min(18, max(len(c.name) for c in conns)) + 2   # cabe em 80 colunas
        rows, styles = [], []
        for c in conns:
            where = c.path if c.type == "local" else f"{c.host}:{c.effective_port()}"
            if c.test_failed:
                test, style = "FALHOU", "err"
            elif c.no_delete:
                test, style = "sem excluir", "warn"   # 0.10: no_delete
            else:
                test, style = "OK", "ok"
            used = sum(1 for t in tasks if t.connection_id == c.id)
            rows.append((ui.safe(c.name), LABELS[c.type], ui.safe(where), test, str(used)))
            styles.append([None, None, None, style, None])
        print(ui.section("Conexões"))
        print(ui.table([("Conexão", max(width, 9)), ("Protocolo", 13), ("Servidor", 21), ("Teste", 13),
                        ("Tarefas", 7)], rows, row_styles=styles))
        print(ui.sep())

    def main_menu(self) -> None:
        actions: List[Tuple[str, Callable[[], None]]] = [
            ("Tarefas", self.tasks_menu),
            ("Conexões", self.connections_menu),
            ("Ver logs", self.show_logs),
            ("Help", self.show_help),       # 0.12
        ]
        while True:
            self._reap()
            clear_screen()
            self._header("Backup de arquivos")
            self._print_recent_tasks()
            print(ui.section("Menu"))
            for i, (label, _) in enumerate(actions, 1):
                print(ui.option(i, label))
            print(ui.option(0, "Sair"))
            try:
                n = ask_int("Opção", None, 0, len(actions))
            except (Cancelled, KeyboardInterrupt):
                print()
                return
            if n == 0:
                return
            clear_screen()
            func = actions[n - 1][1]
            # (métodos ligados são objetos novos a cada acesso: comparar com ==, não com is)
            if self._run_action(func) and func == self.show_logs:
                pause()


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if sys.version_info < MIN_PYTHON:
        print(f"{banner()} requer Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} ou superior.")
        return 2
    if argv and argv[0] in ("--versao", "--version", "-v"):
        print(banner())
        return 0
    # Mensagens internas das bibliotecas de rede não aparecem na tela: os erros vão para o log da ferramenta.
    for name in ("paramiko", "smbprotocol", "spnego"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    if os.name == "posix":
        os.umask(0o077)  # arquivos criados pela ferramenta ficam só para o root
        if not is_root() and not os.environ.get("TICK_BKP_DATA"):
            # 0.9: a ferramenta é de administração do servidor. O comando tick-bkp já eleva quem está no
            # grupo tick-bkp (sudo sem senha, só para o TICK-BKP); chegar aqui sem root é falta de permissão.
            print(f"Sem permissão para usar o TICK-BKP. Use: sudo tick-bkp\n"
                  f"ou peça ao administrador para incluir você no grupo {ADMIN_GROUP}: "
                  f"sudo usermod -aG {ADMIN_GROUP} <usuário> (depois saia e entre de novo).")
            return 1
    try:
        if argv and argv[0] == "agendador":
            run_scheduled(AppPaths())
            return 0
        app = App()
        if argv and argv[0] in ("executar", "editar", "excluir"):
            if len(argv) != 2:
                print(f"Uso: tick-bkp {argv[0]} <id-da-tarefa>")
                return 2
            try:
                task = app.tasks.get(argv[1])
            except ConfigError:
                print(f"Tarefa {escape_control(argv[1])} não encontrada.")
                return 1
            if argv[0] == "executar":
                return app.run(task, interactive=sys.stdin.isatty())
            action = app.edit_this_task if argv[0] == "editar" else app.delete_this_task
            app._run_action(lambda: action(task))
            return 0
        if argv:
            print(__doc__)
            return 2
        app.main_menu()
        return 0
    except (ConfigError, VaultError) as exc:
        print(f"Erro: {escape_control(str(exc))}")
        return 1
    except (Cancelled, KeyboardInterrupt):
        print("\nCancelado.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
