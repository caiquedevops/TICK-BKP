"""Agendador automático no cron do sistema (0.9).

O install.sh grava /etc/cron.d/tick-bkp, que chama `tick-bkp agendador` como root a cada minuto;
quem decide se alguma tarefa está na hora é core/schedule.py (o ligar/desligar continua por tarefa).
Até a 0.8 cada usuário tinha uma linha no próprio crontab, marcada com MARK; o instalador da 0.9
remove essas linhas (linux/instalar.py).
"""

from __future__ import annotations

import os
import shlex
from typing import List, Optional, Tuple

CRON_FILE = "/etc/cron.d/tick-bkp"
MARK = "# TICK-BKP agendador"          # linha antiga no crontab de cada usuário (0.2 a 0.8)


class CronError(Exception):
    pass


def entry_point() -> str:
    """Caminho do comando tick-bkp desta instalação."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "tick-bkp")


def cron_line(command: Optional[str] = None) -> str:
    """Linha do /etc/cron.d (com o campo do usuário: root)."""
    path = command or entry_point()
    # shlex.quote não protege contra o próprio cron: uma quebra de linha no caminho criaria
    # outra linha no cron (comando extra a cada minuto, como root) e "%" vira quebra de linha no cron.
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path) or "%" in path:
        raise CronError("o caminho da instalação contém caracteres que o cron não aceita "
                        "(quebra de linha, controle ou %): instale o TICK-BKP em outra pasta")
    return f"* * * * * root {shlex.quote(path)} agendador >/dev/null 2>&1"


def file_content(command: Optional[str] = None) -> str:
    return ("# TICK-BKP: agendador (instalado pelo install.sh; não edite).\n"
            "# Roda a cada minuto e executa as tarefas agendadas que estiverem na hora.\n"
            "SHELL=/bin/sh\n"
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            f"{cron_line(command)}\n")


def write_file(path: str = CRON_FILE, command: Optional[str] = None) -> None:
    """Grava o arquivo do cron de forma atômica (644, como o cron exige para /etc/cron.d)."""
    content = file_content(command)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def status(path: str = CRON_FILE) -> Tuple[bool, str]:
    """(pronto?, mensagem)."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return False, f"o arquivo {path} não existe (reinstale com sudo sh install.sh)"
    except OSError as exc:
        return False, f"não foi possível ler {path}: {exc.strerror}"
    try:
        expected = cron_line()
    except CronError as exc:
        return False, str(exc)
    if expected not in lines:
        return False, f"o arquivo {path} aponta para outra instalação (reinstale com sudo sh install.sh)"
    return True, "ligado"


def remove_old_line(lines: List[str]) -> List[str]:
    """Tira do crontab de um usuário a linha antiga do TICK-BKP (0.2 a 0.8). Mantém as demais."""
    return [line for line in lines if MARK not in line]


def cron_daemon_running() -> Optional[bool]:
    """Confere se o serviço cron está rodando (None se não der para saber)."""
    if not os.path.isdir("/proc"):
        return None
    try:
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    with open(f"/proc/{pid}/comm") as fh:
                        if fh.read().strip() in ("cron", "crond"):
                            return True
                except OSError:
                    continue
    except OSError:
        return None
    return False
