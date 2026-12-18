"""Contrato comum de todos os destinos (local, SFTP, SMB, FTP/FTPS).

A lógica de backup só conversa com esta interface, nunca com a biblioteca
de cada protocolo. Assim um destino novo não muda nada em core/backup.py.

Caminhos remotos são sempre relativos à pasta base do destino e usam "/"
(ex.: "documentos/18-12-2026_11h19m/relatorio.txt").

Operações:
- connect() / close()                 abre e fecha a conexão
- makedirs(caminho)                   cria a pasta e as intermediárias (sem erro se existir)
- upload(local, remoto, mtime)        envia o arquivo de forma segura (temporário + renomear)
                                      e tenta preservar a data de modificação
- stat(remoto) -> RemoteStat | None   tamanho e data; None se não existir
- listdir(caminho) -> [RemoteEntry]   conteúdo de uma pasta
- rename(origem, destino)             move/renomeia (usado no modo histórico)
- remove(remoto)                      apaga um arquivo (só quando o usuário ativou a opção)

Erros: TransportError e subclasses abaixo. Mensagens nunca contêm senhas.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Callable, List, Optional


class TransportError(Exception):
    """Falha genérica de transferência."""


class InvalidPathError(TransportError):
    """Nome/caminho inválido. Não adianta tentar de novo."""


class ConnectError(TransportError):
    """Não foi possível conectar ao destino."""


class AuthError(ConnectError):
    """Usuário ou senha recusados pelo servidor."""


class HostKeyUnknown(ConnectError):
    """SFTP: servidor ainda não confiável. Contém a impressão digital para o usuário confirmar."""

    def __init__(self, host: str, key_type: str, fingerprint: str):
        super().__init__(f"servidor {host} ainda não é confiável ({key_type} {fingerprint})")
        self.host = host
        self.key_type = key_type
        self.fingerprint = fingerprint


class HostKeyMismatch(ConnectError):
    """SFTP: a chave do servidor mudou. Pode ser um ataque; a conexão é recusada."""


@dataclass
class RemoteStat:
    size: int
    mtime: Optional[float]  # segundos desde 1970 (UTC); None se o servidor não informar


@dataclass
class RemoteEntry:
    name: str
    is_dir: bool
    size: int = 0


def clean_remote_path(path: str) -> str:
    """Normaliza um caminho remoto relativo e bloqueia saída da pasta base."""
    path = (path or "").replace("\\", "/")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        # Quebras de linha num nome poderiam injetar comandos no FTP.
        raise InvalidPathError("caminho remoto inválido (contém caracteres de controle)")
    parts = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise InvalidPathError("caminho remoto inválido (contém '..')")
        parts.append(part)
    return "/".join(parts)


def remote_parent(path: str) -> str:
    return posixpath.dirname(clean_remote_path(path))


class CountingReader:
    """0.14: arquivo de leitura que avisa quantos bytes foram lidos (progresso do envio). Só leitura."""

    def __init__(self, fh, on_bytes: Optional[Callable[[int], None]]):
        self._fh, self._on = fh, on_bytes

    def read(self, size: int = -1) -> bytes:
        data = self._fh.read(size)
        if data and self._on is not None:
            try:
                self._on(len(data))
            except Exception:
                pass   # o progresso é só informativo: nunca derruba o envio
        return data

    def __getattr__(self, name):
        return getattr(self._fh, name)


class Transport:
    """Classe base. Cada destino implementa os métodos abaixo.

    0.14: `on_bytes` (opcional) recebe a quantidade de bytes enviada a cada pedaço, para o progresso da tarefa."""

    name = "base"
    on_bytes: Optional[Callable[[int], None]] = None

    def _counting(self, fh):
        return CountingReader(fh, self.on_bytes)

    def connect(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def makedirs(self, path: str) -> None:
        raise NotImplementedError

    def upload(self, local_path: str, remote_path: str, mtime: Optional[float] = None) -> None:
        raise NotImplementedError

    def stat(self, remote_path: str) -> Optional[RemoteStat]:
        raise NotImplementedError

    def listdir(self, path: str) -> List[RemoteEntry]:
        raise NotImplementedError

    def rename(self, src: str, dst: str) -> None:
        raise NotImplementedError

    def remove(self, remote_path: str) -> None:
        raise NotImplementedError

    # Utilitários comuns ----------------------------------------------------
    def exists(self, remote_path: str) -> bool:
        return self.stat(remote_path) is not None

    def __enter__(self) -> "Transport":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.close()
        except Exception:
            pass
