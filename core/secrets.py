"""Cofre de senhas das conexões (FTP, FTPS, SFTP e SMB).

Desde a 0.2 não existe senha mestra (decisão do usuário): uma chave aleatória
de 256 bits fica em privado/secrets.key (permissão 600) e criptografa cada senha
com AES-256-GCM em privado/secrets.vault. Desde a 0.9 o cofre é um só, em
/var/lib/tick-bkp/privado (só o root lê), usado por todos que têm acesso à ferramenta.
Assim a execução manual e o agendamento abrem as senhas sem ninguém digitar nada.

Protege contra: cópia do tasks.json/connections.json/secrets.vault sem a chave,
senha aparecendo em arquivos de configuração ou logs, troca de uma senha por outra
dentro do cofre (a referência entra como dado associado).
Não protege contra: quem já tem acesso de root (sudo ou grupo tick-bkp), que consegue ler a chave.

Contrato:
- Vault.load(paths) -> Vault      cria chave e cofre na primeira vez
- vault.set(ref, senha) / vault.get(ref) / vault.has(ref) / vault.delete(ref) / vault.refs()
Erros: VaultError.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Dict, List

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import AppPaths, read_json, restrict_permissions, write_json_atomic
from .version import VERSION

VAULT_FORMAT = 2


class VaultError(Exception):
    """Chave ausente, cofre corrompido ou senha não encontrada."""


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _write_key(path: Path) -> bytes:
    key = AESGCM.generate_key(bit_length=256)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(_b64(key) + "\n")
    restrict_permissions(path)
    return key


def _read_key(path: Path) -> bytes:
    if os.name == "posix" and path.stat().st_mode & 0o077:
        restrict_permissions(path)  # corrige permissão aberta demais
    try:
        key = _unb64(path.read_text().strip())
    except (ValueError, OSError) as exc:
        raise VaultError("a chave do cofre (privado/secrets.key) está ilegível") from exc
    if len(key) != 32:
        raise VaultError("a chave do cofre (privado/secrets.key) é inválida")
    return key


class Vault:
    def __init__(self, path: Path, key: bytes, data: Dict):
        self._path = Path(path)
        self._key = key
        self._data = data

    @classmethod
    def load(cls, paths: AppPaths) -> "Vault":
        vault_file, key_file = paths.vault_file, paths.key_file
        data = None
        if vault_file.exists():
            try:
                data = read_json(vault_file)
            except Exception as exc:
                raise VaultError("o cofre (privado/secrets.vault) está corrompido") from exc
            if not isinstance(data, dict) or (data.get("format") == VAULT_FORMAT
                                              and not isinstance(data.get("entries"), dict)):
                raise VaultError("o cofre (privado/secrets.vault) está corrompido")
            if data.get("format") != VAULT_FORMAT:
                # Cofre da 0.1 (com senha mestra): guardado à parte, sem conversão.
                os.replace(vault_file, vault_file.with_name("secrets-0.1.vault.bak"))
                data = None
        if key_file.exists():
            key = _read_key(key_file)
        elif data is not None and data.get("entries"):
            raise VaultError("a chave do cofre (privado/secrets.key) sumiu e as senhas salvas não podem ser abertas. "
                             "Renomeie privado/secrets.vault (ex.: secrets.vault.antigo) e informe de novo a senha "
                             "de cada conexão em Conexões > Editar")
        else:
            key = _write_key(key_file)
        if data is None:
            data = {"format": VAULT_FORMAT, "app_version": VERSION, "entries": {}}
        return cls(vault_file, key, data)

    # -- operações --------------------------------------------------------- #
    def set(self, ref: str, secret: str) -> None:
        if not ref:
            raise VaultError("referência inválida")
        nonce = os.urandom(12)
        ct = AESGCM(self._key).encrypt(nonce, secret.encode("utf-8"), ref.encode("utf-8"))
        self._data["entries"][ref] = {"nonce": _b64(nonce), "data": _b64(ct)}
        self._save()

    def get(self, ref: str) -> str:
        entry = self._data["entries"].get(ref)
        if entry is None:
            raise VaultError(f"senha não encontrada no cofre ({ref})")
        try:
            plain = AESGCM(self._key).decrypt(_unb64(entry["nonce"]), _unb64(entry["data"]), ref.encode("utf-8"))
        except (InvalidTag, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise VaultError(f"a senha de {ref} não pode ser aberta (cofre ou chave alterados)") from exc
        return plain.decode("utf-8")

    def has(self, ref: str) -> bool:
        return ref in self._data["entries"]

    def delete(self, ref: str) -> None:
        if self._data["entries"].pop(ref, None) is not None:
            self._save()

    def refs(self) -> List[str]:
        return sorted(self._data["entries"])

    def _save(self) -> None:
        self._data["app_version"] = VERSION
        write_json_atomic(self._path, self._data)
