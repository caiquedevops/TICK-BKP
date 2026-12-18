"""Verificação do backup por tamanho e data.

Regra: o arquivo no destino está correto quando
  - o tamanho é igual ao original, E
  - a data é igual à original OU posterior ao início da execução
    (alguns servidores FTP não preservam a data do arquivo).

Tolerância de 2 segundos na comparação de datas: FAT/SMB e FTP guardam a
hora com precisão de segundos (ou 2 s), e o relógio do servidor pode estar
levemente diferente.

Contrato:
- check_file(tamanho_local, data_local, RemoteStat|None, inicio_execucao) -> (ok, motivo)
- check_archive_members(caminho_arquivo, formato, {nome: tamanho}) -> (ok, motivo)
"""

from __future__ import annotations

import tarfile
import zipfile
from typing import Dict, Optional, Tuple

MTIME_TOLERANCE = 2.0


def check_file(local_size: int, local_mtime: float, remote, run_start: float) -> Tuple[bool, str]:
    if remote is None:
        return False, "arquivo não encontrado no destino"
    if remote.size != local_size:
        return False, f"tamanho diferente (origem {local_size} bytes, destino {remote.size} bytes)"
    if remote.mtime is None:
        return False, "o destino não informou a data do arquivo"
    if abs(remote.mtime - local_mtime) <= MTIME_TOLERANCE:
        return True, "tamanho e data iguais"
    if remote.mtime >= run_start - MTIME_TOLERANCE:
        return True, "tamanho igual e data posterior ao início da execução"
    return False, "data no destino é anterior ao início da execução e diferente da original"


def check_archive_members(archive_path: str, fmt: str, expected: Dict[str, int]) -> Tuple[bool, str]:
    """Confere se todos os arquivos esperados entraram no compactado com o tamanho certo."""
    try:
        if fmt == "zip":
            with zipfile.ZipFile(archive_path) as zf:
                found = {i.filename: i.file_size for i in zf.infolist() if not i.is_dir()}
        else:
            with tarfile.open(archive_path, "r:gz") as tf:
                found = {m.name: m.size for m in tf.getmembers() if m.isfile()}
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        return False, f"não foi possível ler o compactado: {exc}"
    missing = [name for name in expected if name not in found]
    if missing:
        return False, f"{len(missing)} arquivo(s) faltando no compactado (ex.: {missing[0]})"
    wrong = [name for name, size in expected.items() if found[name] != size]
    if wrong:
        return False, f"{len(wrong)} arquivo(s) com tamanho diferente no compactado (ex.: {wrong[0]})"
    return True, f"{len(expected)} arquivo(s) conferidos no compactado"


def describe_mtime(value: Optional[float]) -> str:
    from datetime import datetime
    return "-" if value is None else datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
