"""Versão da ferramenta. Fonte única usada no menu, nos logs e nos arquivos gerados."""

APP_NAME = "TICK-BKP"
VERSION = "0.14"
MIN_PYTHON = (3, 9)


def banner() -> str:
    return f"{APP_NAME} v{VERSION}"
