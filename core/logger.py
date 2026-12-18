"""Logs legíveis da ferramenta, sem credenciais.

Formato (um arquivo por dia em logs/AAAA-MM-DD.log):

    ============================================================
    TICK-BKP v0.1 | Execução da tarefa "Documentos"
    Início: 2026-12-14 22:00:00
    ============================================================
    22:00:00 | INFO  | Destino: SFTP: backup@servidor:22/backups
    22:00:01 | OK    | relatorio.txt enviado e verificado (12,3 KB)
    22:00:02 | ERRO  | foto.jpg: falha ao enviar (conexão perdida)
    ------------------------------------------------------------
    Resultado: CONCLUÍDO COM FALHAS | 1 ok, 1 com erro | 00:00:02
    ============================================================

Contrato: Logger.info/ok/warn/error/section/start/finish e `redact`; `task_history` (0.12) junta as
execuções de uma tarefa (e as linhas de criação/alteração/exclusão) dos logs mais recentes.
Tudo que passa pelo logger é filtrado: valores registrados com `add_secret`
e padrões como "senha=..." são trocados por "****".
"""

from __future__ import annotations

import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Set

from .config import restrict_permissions
from .version import banner

MASK = "****"
_LINE = "=" * 60
_THIN = "-" * 60

# Padrões genéricos de credenciais em texto livre (ex.: mensagens de erro de bibliotecas).
_PATTERNS = [
    re.compile(r"(?i)\b(senha|password|passwd|pwd|secret|token)\b(\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)(\w+://[^/\s:@]+:)([^@\s/]+)(@)"),  # usuario:senha@host
]


def redact(text: str, secrets: Optional[Set[str]] = None) -> str:
    """Remove credenciais de um texto antes de exibir ou gravar."""
    if secrets:
        for s in sorted(secrets, key=len, reverse=True):
            if s:
                text = text.replace(s, MASK)
    text = _PATTERNS[0].sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    text = _PATTERNS[1].sub(lambda m: f"{m.group(1)}{MASK}{m.group(3)}", text)
    return text


_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def escape_control(text: str) -> str:
    """Troca caracteres de controle (ex.: ESC de sequências ANSI, C1 e controles de direção do texto)
    por \\xNN ou \\uNNNN, para não afetar o terminal nem disfarçar o que é exibido.
    Surrogates (nomes que não são UTF-8 válido, ex.: \\udcff) também: não podem ser gravados em UTF-8."""
    return _CTRL.sub(lambda m: f"\\x{ord(m.group()):02x}" if ord(m.group()) <= 0xff
                     else f"\\u{ord(m.group()):04x}", text)


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(num)} B"
            return f"{num:.1f} {unit}".replace(".", ",")
        num /= 1024
    return f"{num} B"


def human_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


class Logger:
    """Grava no arquivo do dia e, opcionalmente, mostra na tela."""

    LEVELS = {"info": "INFO ", "ok": "OK   ", "warn": "AVISO", "error": "ERRO "}

    def __init__(self, logs_dir: Path, echo: bool = False, echo_style: Optional[Callable[[str], str]] = None):
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.echo = echo
        self.echo_style = echo_style  # só para a tela (ex.: cores); o arquivo fica sempre sem formatação
        self._secrets: Set[str] = set()
        self._lock = threading.Lock()
        self._started: Optional[datetime] = None

    # -- segurança --------------------------------------------------------- #
    def add_secret(self, value: Optional[str]) -> None:
        """Registra um valor que nunca pode aparecer no log (ex.: senha)."""
        # Valores muito curtos (1-2 caracteres) apagariam letras comuns do log inteiro.
        if value and len(value) >= 3:
            self._secrets.add(value)

    def redact(self, text: str) -> str:
        return redact(text, self._secrets)

    # -- escrita ----------------------------------------------------------- #
    @property
    def current_file(self) -> Path:
        return self.logs_dir / f"{datetime.now():%Y-%m-%d}.log"

    def _write(self, lines: List[str]) -> None:
        clean = [escape_control(self.redact(line)) for line in lines]
        with self._lock:
            path = self.current_file
            new = not path.exists()
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("\n".join(clean) + "\n")
            if new:
                restrict_permissions(path)
        if self.echo:
            for line in clean:
                if self.echo_style is not None:
                    line = self.echo_style(line)
                try:
                    print(line)
                except UnicodeEncodeError:
                    # Terminal que não codifica o caractere (ex.: Latin-1): troca por "?". Decodifica com a
                    # mesma codificação (decode() em UTF-8 falhava com "é" e derrubava a execução).
                    enc = sys.stdout.encoding or "ascii"
                    print(line.encode(enc, "replace").decode(enc, "replace"))

    def _event(self, level: str, message: str) -> None:
        tag = self.LEVELS[level]
        lines = str(message).splitlines() or [""]
        out = [f"{datetime.now():%H:%M:%S} | {tag} | {lines[0]}"]
        out += [f"{'':8} | {'':5} | {extra}" for extra in lines[1:]]
        self._write(out)

    def info(self, message: str) -> None:
        self._event("info", message)

    def ok(self, message: str) -> None:
        self._event("ok", message)

    def warn(self, message: str) -> None:
        self._event("warn", message)

    def error(self, message: str) -> None:
        self._event("error", message)

    def section(self, title: str) -> None:
        self._write([_THIN, title])

    def start(self, title: str) -> None:
        self._started = datetime.now()
        self._write(["", _LINE, f"{banner()} | {title}", f"Início: {self._started:%Y-%m-%d %H:%M:%S}", _LINE])

    def finish(self, summary: str) -> None:
        elapsed = (datetime.now() - self._started).total_seconds() if self._started else 0
        self._write([_THIN, f"Resultado: {summary} | duração {human_duration(elapsed)}", _LINE])
        self._started = None

    # -- leitura ----------------------------------------------------------- #
    def recent_files(self, limit: int = 10) -> List[Path]:
        files = sorted(self.logs_dir.glob("*.log"), reverse=True)
        return files[:limit]


def task_history(logs_dir: Path, task_id: str, task_name: str, max_runs: int = 20,
                 max_files: int = 400) -> List[str]:
    """0.12 (Tarefas > Logs): as últimas execuções da tarefa (cerca de `max_runs`), em ordem de data (a mais
    nova no fim), com uma linha com a data de cada arquivo do dia.

    Uma execução vai da linha "====" antes de "TICK-BKP vX | Execução da tarefa ..." até a linha "====" depois de
    "Resultado: ..." (ou até o fim do arquivo / a próxima execução, se foi interrompida). Vale a execução com
    "(id <id>)" no título ou no começo (0.12 e "Tarefa: <nome> (id <id>)" das versões antigas) ou, em logs
    antigos, com o mesmo nome no título. Linhas soltas com "(<id>)" (criada/alterada/excluída) também entram."""
    name_title = f'Execução da tarefa "{escape_control(task_name)}"'
    id_mark = f"(id {task_id})"
    loose_mark = f"({task_id})"

    def mine(block: List[str]) -> bool:
        return id_mark in block[1] or block[1].endswith(name_title) or any(id_mark in b for b in block[2:12])

    days: List[List[str]] = []
    runs = 0
    for path in sorted(logs_dir.glob("*.log"), reverse=True)[:max_files]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        found: List[List[str]] = []
        block: Optional[List[str]] = None
        for i, line in enumerate(lines):
            starts = "| Execução da tarefa " in line and i > 0 and lines[i - 1] == _LINE
            if starts:
                if block is not None and mine(block):
                    found.append(block)          # a anterior não terminou (interrompida)
                block = [_LINE, line]
            elif block is not None:
                block.append(line)
                if line == _LINE and block[-2].startswith("Resultado:"):
                    if mine(block):
                        found.append(block)
                    block = None
            elif id_mark in line or loose_mark in line:
                found.append([line])
        if block is not None and mine(block):
            found.append(block)                  # em andamento ou interrompida no fim do arquivo
        if found:
            day = [f"########## {path.stem} ##########"]
            for item in found:
                day.extend(item)
            days.append(day)
            runs += sum(1 for item in found if len(item) > 1)
            if runs >= max_runs:
                break
    out: List[str] = []
    for day in reversed(days):
        out.extend(day)
        out.append("")
    return out
