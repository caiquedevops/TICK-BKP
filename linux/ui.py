"""Visual do menu no terminal (0.7): linhas simples, cabeçalhos em MAIÚSCULAS, cartões e cores.

Regras do visual (valem para toda tela nova):
- cabeçalho da tela: " TICK-BKP v<versão> · <TÍTULO>" e "USUÁRIO: <nome>" à direita, com uma linha fina embaixo;
- títulos de seção, nomes de colunas e rótulos dos cartões em MAIÚSCULAS;
- listas em cartões: "<n>. <nome>" e a situação à direita, os campos embaixo e uma linha fina separando;
- opções numeradas como "  1  Texto"; textos que o usuário digitou (nomes) aparecem como foram escritos;
- textos vindos do usuário ou de arquivos (nomes, origens, servidores, pastas) passam por `safe` antes de
  entrar num cartão (caracteres de controle viram \\xNN e não mexem no terminal nem criam linhas falsas);
- cores só num terminal de verdade (nunca em arquivo, log ou cron) e desligadas com a variável NO_COLOR.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Iterable, Optional, Sequence, Tuple

from core.logger import escape_control
from core.version import banner

WIDTH = 62          # largura das linhas e cartões
LABEL_WIDTH = 12    # coluna dos rótulos dos cartões ("USADA POR:" + espaço)

_CODES = {"ok": "32", "warn": "33", "err": "31", "bold": "1", "dim": "2", "title": "1;36", "changed": "36"}


def _encoding_ok(text: str) -> bool:
    try:
        text.encode(sys.stdout.encoding or "ascii")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def unicode_ok() -> bool:
    """O terminal mostra linhas e símbolos Unicode? Se não, usa a versão em ASCII."""
    return _encoding_ok("─✔✖⟳·")


def color_ok() -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def paint(text: str, style: str) -> str:
    """Aplica a cor/estilo (ok, warn, err, bold, dim, title) quando o terminal permite."""
    if not text or not color_ok():
        return text
    return f"\033[{_CODES[style]}m{text}\033[0m"


def sep() -> str:
    return " " + ("─" if unicode_ok() else "-") * WIDTH


def dot() -> str:
    return " · " if unicode_ok() else " - "


def _spread(left: str, right: str, width: int = WIDTH + 1) -> int:
    """Espaços entre um texto à esquerda e outro à direita (mínimo 2)."""
    return max(2, width - len(left) - len(right))


def header(title: str, user: str, admin: bool = False) -> str:
    left = f" {banner()}{dot()}{title.upper()}"
    right = f"USUÁRIO: {user}" + (" (ADMINISTRADOR)" if admin else "")
    return (paint(left, "title") + " " * _spread(left, right) + right) + "\n" + sep()


def section(title: str) -> str:
    return paint(f" {title.upper()}", "bold")


def option(n: int, label: str, mark: str = "") -> str:
    return f"  {n}  {label}{mark}"


# -- situação das tarefas e dos testes ------------------------------------- #
_STATUS = {
    "Concluída": ("✔", "[OK]", "ok"),
    "Em andamento": ("⟳", "[..]", "warn"),
    "Erro": ("✖", "[!!]", "err"),
    "Teste OK": ("✔", "[OK]", "ok"),
    "Falhou no teste": ("✖", "[!!]", "err"),
    "Nunca executada": ("·", "[  ]", "dim"),
}


def status_plain(label: str) -> str:
    # 0.14: "Em andamento - 10%" usa o símbolo e a cor de "Em andamento"
    sym, ascii_sym, _ = _STATUS.get(label.split(" - ")[0], ("", "", "bold"))
    sym = sym if unicode_ok() else ascii_sym
    return f"{sym} {label}" if sym else label


def status(label: str, suffix: str = "") -> str:
    """Situação com símbolo e cor (ex.: "✔ Concluída 15/12 10:00" em verde)."""
    style = _STATUS.get(label.split(" - ")[0], ("", "", "bold"))[2]
    return paint(status_plain(label) + (f" {suffix}" if suffix else ""), style)


def ok(text: str = "OK") -> str:
    return paint(text, "ok")


def warn(text: str) -> str:
    return paint(text, "warn")


def err(text: str) -> str:
    return paint(text, "err")


# -- tabelas e cartões ----------------------------------------------------- #
def table(columns: Sequence[Tuple[str, int]], rows: Iterable[Sequence[str]], indent: int = 3,
          row_styles: Optional[Sequence[Sequence[Optional[str]]]] = None) -> str:
    """Tabela sem bordas: cabeçalho em MAIÚSCULAS e colunas alinhadas.
    `row_styles[i][j]`: cor da célula (aplicada depois do alinhamento, para não desalinhar)."""
    pad = " " * indent
    lines = [pad + "".join(name.upper().ljust(w) for name, w in columns).rstrip()]
    for r, row in enumerate(rows):
        cells = []
        for j, ((_, w), value) in enumerate(zip(columns, row)):
            text = str(value)
            if len(text) >= w:
                text = text[: w - 2] + "…" if unicode_ok() else text[: w - 2] + "~"
            style = row_styles[r][j] if row_styles and r < len(row_styles) and j < len(row_styles[r]) else None
            cells.append((paint(text, style) if style else text) + " " * (w - len(text)))
        lines.append(pad + "".join(cells).rstrip())
    return "\n".join(lines)


TITLE = "__titulo__"   # em `changed`: o título (nome) do cartão também mudou


def card(title: str, fields: Sequence[Tuple[str, str]], right: str = "", right_plain: str = "",
         number: Optional[int] = None, changed: Optional[Iterable[str]] = None) -> str:
    """Cartão: "<n>. <título>" com a situação à direita e os campos (rótulo em MAIÚSCULAS) embaixo.
    `right` pode vir colorido; `right_plain` é o mesmo texto sem cor (para alinhar).
    `changed` (0.10): rótulos dos campos alterados na edição, pintados de ciano (sem cores, marcados com "*")."""
    marked = set(changed or ())
    colors = color_ok()
    left = f" {number}. {title}" if number is not None else f" {title}"
    if TITLE in marked and not colors:
        left = "*" + left
    plain = right_plain or right
    lines = [paint(left, "changed" if TITLE in marked else "bold") + (" " * _spread(left, plain) + right if right else "")]
    for label, value in fields:
        values = str(value).split("\n")
        if label in marked:
            lead = "    " if colors else "  * "
            lines.append(lead + paint((label.upper() + ":").ljust(LABEL_WIDTH), "changed") + paint(values[0], "changed"))
            lines += [f"    {'':{LABEL_WIDTH}}" + paint(extra, "changed") for extra in values[1:]]
            continue
        lines.append(f"    {(label.upper() + ':').ljust(LABEL_WIDTH)}{values[0]}")
        lines += [f"    {'':{LABEL_WIDTH}}{extra}" for extra in values[1:]]
    return "\n".join(lines)


def safe(text: str) -> str:
    """Texto vindo do usuário ou de arquivos pronto para a tela: caracteres de controle (inclusive quebra de
    linha e tabulação, que criariam linhas falsas ou desalinhariam o cartão) viram \\xNN."""
    return escape_control(str(text)).replace("\t", "\\x09").replace("\n", "\\x0a")


# Coluna do nível no começo da linha do log ("22:00:01 | OK    | ..."). Só ela é colorida: um nome de
# arquivo com "| OK    |" no meio da mensagem não pinta a linha nem tira o vermelho de um ERRO.
_LOG_LEVEL = re.compile(r"([0-9]{2}:[0-9]{2}:[0-9]{2} \| )(OK   |AVISO|ERRO )( \|)")
_LOG_STYLE = {"OK   ": "ok", "AVISO": "warn", "ERRO ": "err"}


def log_line(line: str) -> str:
    """Colore a coluna do nível nas linhas do log mostradas na tela (execução e Ver logs).
    Caracteres de controle são trocados por \\xNN antes (o log já é gravado assim; aqui é só uma garantia)."""
    line = escape_control(line)
    m = _LOG_LEVEL.match(line)
    if not m:
        return line
    return m.group(1) + paint(m.group(2), _LOG_STYLE[m.group(2)]) + m.group(3) + line[m.end():]
