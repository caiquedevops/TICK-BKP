"""Completar caminhos com Tab ao digitar (0.11).

Ex.: "/ho" + Tab vira "/home/"; com mais de uma opção, o segundo Tab lista as possibilidades (como no bash).
Usa o `readline` da biblioteca padrão; onde ele não existe (Windows) ou fora de um terminal, nada muda e a
pergunta funciona como antes. O completar vale só durante o `with paths():` e depois volta ao que era.

Contrato: `candidates(texto)` devolve os caminhos que começam com o texto (pastas terminam com "/"); `~` é
expandido; arquivos e pastas ocultos só aparecem quando o nome digitado começa com "."; nomes com caracteres de
controle nunca aparecem. Nunca levanta exceção.
"""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from typing import Iterator, List, Optional

from core.logger import escape_control

try:
    import readline as _readline
except ImportError:  # Windows: sem readline, sem completar
    _readline = None

MAX_CANDIDATES = 500   # pasta enorme: não trava o terminal listando milhares de nomes


def candidates(text: str) -> List[str]:
    """Caminhos que completam `text`, em ordem alfabética; pastas com "/" no fim."""
    try:
        typed_home = text.startswith("~")
        first = text.split("/", 1)[0] if typed_home else ""
        home = os.path.expanduser(first) if typed_home else ""
        expanded = home + text[len(first):] if typed_home else text
        folder, prefix = os.path.split(expanded)
        # Nomes com caracteres de controle (ESC, C1, quebra de linha, controles de direção...) ficam de fora: a
        # ferramenta roda como root e qualquer usuário cria um arquivo assim em /tmp; listado pelo readline, o
        # nome mexeria no terminal ou disfarçaria o caminho. Ainda pode ser digitado à mão.
        names = sorted(n for n in os.listdir(folder or ".") if n.startswith(prefix)
                       and (prefix.startswith(".") or not n.startswith("."))
                       and "\t" not in n and "\n" not in n and escape_control(n) == n)
    except (OSError, ValueError):
        return []
    result = []
    for name in names[:MAX_CANDIDATES]:
        full = (folder if folder.endswith("/") else folder + "/") + name if folder else name
        # Link para pasta também ganha "/": o usuário está só escolhendo um caminho (o backup não segue links).
        shown = full + "/" if os.path.isdir(full) else full
        if typed_home and home != first and shown.startswith(home):
            shown = first + shown[len(home):]   # mantém o "~" que o usuário digitou
        result.append(shown)
    return result


class _Completer:
    def __init__(self) -> None:
        self._matches: List[str] = []

    def __call__(self, text: str, state: int) -> Optional[str]:
        try:
            if state == 0:
                self._matches = candidates(text)
            return self._matches[state] if state < len(self._matches) else None
        except Exception:  # um erro aqui nunca pode derrubar a pergunta
            return None


@contextmanager
def paths() -> Iterator[None]:
    """Liga o completar de caminhos com Tab durante o bloco (só num terminal com readline)."""
    if _readline is None or not sys.stdin.isatty():
        yield
        return
    old_completer = _readline.get_completer()
    old_delims = _readline.get_completer_delims()
    libedit = "libedit" in (getattr(_readline, "__doc__", "") or "")
    try:
        # A linha inteira é um caminho: espaço não separa palavras (pastas como "Meus Documentos").
        _readline.set_completer_delims("\t\n")
        _readline.set_completer(_Completer())
        _readline.parse_and_bind("bind ^I rl_complete" if libedit else "tab: complete")
        yield
    finally:
        # Fora daqui o Tab volta a ser só um caractere (padrão do Python), como nas outras perguntas.
        _readline.parse_and_bind("bind ^I ed-insert" if libedit else "tab: tab-insert")
        _readline.set_completer(old_completer)
        _readline.set_completer_delims(old_delims)
