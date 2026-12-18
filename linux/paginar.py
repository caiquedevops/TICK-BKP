"""Mostrar textos longos como no `less` (0.12): logs e Help.

Num terminal, usa o `less` do sistema: setas e PgUp/PgDn sobem e descem, "/" busca, "q" sai.
A ferramenta roda como root e quem está no grupo tick-bkp a usa sem senha, então o `less` roda em modo seguro
(`LESSSECURE=1`: sem "!" para abrir um shell, sem "v" para abrir um editor, sem gravar arquivos nem abrir outros)
e com um ambiente limpo (sem LESSOPEN, LESSKEY, EDITOR...). O texto vai pela entrada padrão, nunca por arquivo.
Sem `less` ou fora de um terminal, o texto aparece página por página (Enter avança, q sai) ou inteiro.

Contrato: `show(texto, titulo, fim=False)`; `fim=True` abre no fim (logs: o mais novo embaixo). Nunca levanta
exceção por causa do terminal.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import List, Optional

LESS_PATHS = ("/usr/bin/less", "/bin/less")   # caminho fixo: nada de procurar no PATH como root
HELP = "setas/PgUp/PgDn sobem e descem, / busca, q sai"


def _less() -> Optional[str]:
    if os.name != "posix":
        return None
    return next((p for p in LESS_PATHS if os.path.isfile(p) and os.access(p, os.X_OK)), None)


def _prompt(title: str) -> str:
    """Linha de baixo do less. No título (pode ter o nome de uma tarefa) os caracteres especiais do prompt
    (%, ?, :, ., \\) são escapados com "\\"."""
    def esc(text: str) -> str:
        return "".join("\\" + ch if ch in "%?:.\\" else ch for ch in text)
    return f"TICK-BKP · {esc(title)} · {esc(HELP)} · linha %lb?L/%L."   # total só quando já se sabe


def _env() -> dict:
    env = {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "TERM": os.environ.get("TERM", "xterm"),
        "LESSSECURE": "1",
        "LESSHISTFILE": "-",
        "LESSCHARSET": "utf-8",
    }
    # Sem HOME nem XDG_CONFIG_HOME: o less leria o ~/.lesskey (atalhos e variáveis, inclusive LESSOPEN) da pasta de
    # quem chamou (o sudo pode manter o HOME do usuário).
    for key in ("LANG", "LC_ALL", "LC_CTYPE", "COLUMNS", "LINES"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _simple(lines: List[str], title: str) -> None:
    """Sem less: página por página (Enter avança, q sai)."""
    rows = max(5, shutil.get_terminal_size((80, 24)).lines - 2)
    print(f" {title}")
    for start in range(0, len(lines), rows):
        print("\n".join(lines[start:start + rows]))
        if start + rows >= len(lines):
            break
        try:
            answer = input("-- Enter: próxima página · q: sair -- ")
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if answer.strip().lower() == "q":
            return


def show(text: str, title: str, fim: bool = False) -> None:
    lines = text.rstrip("\n").split("\n")
    if not sys.stdout.isatty() or not sys.stdin.isatty():
        print("\n".join(lines))
        return
    less = _less()
    if less is None:
        _simple(lines, title)
        return
    args = [less, "-R", "-K", "-P", _prompt(title)]
    if fim:
        args.append("+G")
    try:
        subprocess.run(args, input=text.encode("utf-8", "replace"), env=_env(), check=False)
    except (OSError, KeyboardInterrupt):
        _simple(lines, title)
