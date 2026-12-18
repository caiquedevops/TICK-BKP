"""Passos do install.sh feitos em Python (0.9), rodados como root depois de copiar o programa.

1. Remove os dados da 0.3 a 0.8, por decisão do usuário (as tarefas e conexões são cadastradas de novo):
   - /var/lib/tick-bkp/usuarios/ (tarefas, conexões, estado e logs de cada usuário);
   - a pasta ~/.tick-bkp de cada um desses usuários (cofre antigo, chave, known_hosts e temporários);
   - a linha do TICK-BKP no crontab de cada um.
   Os backups já enviados aos destinos não são tocados.
2. Grava o agendador no cron do sistema (/etc/cron.d/tick-bkp).

Uso (pelo install.sh): python -I linux/instalar.py [pasta de dados]
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional

if __name__ == "__main__":
    _SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path[:] = [_SRC] + [p for p in sys.path if p and os.path.abspath(p) != os.path.dirname(os.path.abspath(__file__))]

from core.config import DATA_ROOT, valid_user_name  # noqa: E402
from linux import cron  # noqa: E402


def _home_of(user: str) -> Optional[Path]:
    import pwd
    try:
        home = pwd.getpwnam(user).pw_dir
    except KeyError:
        return None
    return Path(home) if home and os.path.isabs(home) and home != "/" else None


def _uid_of(user: str) -> Optional[int]:
    """UID do usuário no Linux (None fora do Linux ou se ele não existir)."""
    if os.name != "posix":
        return None
    import pwd
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return None


def _owned_by(path: Path, user: str) -> bool:
    """A pasta usuarios/<nome> é mesmo desse usuário (no Linux)."""
    if os.name != "posix":
        return True
    uid = _uid_of(user)
    try:
        return uid is not None and os.lstat(path).st_uid == uid
    except OSError:
        return False


class _NotOwned(Exception):
    """A pasta ~/.tick-bkp é de outro usuário: não é apagada."""


def _remove_tree(path: Path, owner_uid: Optional[int] = None) -> bool:
    """Apaga a pasta sem seguir links (um link no lugar dela não é seguido nem apagado o destino).
    `owner_uid`: só apaga se a pasta (ou o link) for desse usuário (pasta pessoal compartilhada ou de sistema)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if owner_uid is not None and st.st_uid != owner_uid:
        raise _NotOwned()
    import stat
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(path)          # só o link (ou arquivo) some; o que ele aponta fica intacto
        return True
    # No Linux o rmtree trabalha pelos descritores (rmtree.avoids_symlink_attacks): um usuário que troque
    # uma subpasta por um link durante a remoção não consegue fazer o root apagar arquivos de fora.
    shutil.rmtree(path)
    return True


def _crontab_remove_line(user: str) -> bool:
    """Tira a linha antiga do TICK-BKP do crontab do usuário. Devolve True se mudou algo."""
    crontab = shutil.which("crontab")
    if not crontab:
        return False
    # Em bytes: o crontab é do usuário e pode ter qualquer conteúdo (texto que não é UTF-8 derrubava a
    # instalação no meio, sem o agendador nem a regra do sudo); as outras linhas voltam idênticas.
    proc = subprocess.run([crontab, "-u", user, "-l"], capture_output=True, timeout=60)
    if proc.returncode != 0:
        return False      # usuário sem crontab
    mark = cron.MARK.encode("utf-8")
    lines = proc.stdout.split(b"\n")
    kept = [line for line in lines if mark not in line]
    if kept == lines:
        return False
    content = b"\n".join(kept)
    if content.strip() and not content.endswith(b"\n"):
        content += b"\n"
    subprocess.run([crontab, "-u", user, "-"], input=content if content.strip() else b"", check=True,
                   capture_output=True, timeout=60)
    return True


def remove_old_data(data_root: Path, home_of: Callable[[str], Optional[Path]] = _home_of,
                    crontab_remove: Callable[[str], bool] = _crontab_remove_line) -> List[str]:
    """Remove os dados da 0.3 a 0.8 (ver o topo do arquivo). Devolve as mensagens para a tela."""
    users_dir = Path(data_root) / "usuarios"
    try:
        st = os.lstat(users_dir)
    except FileNotFoundError:
        return []
    import stat
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(users_dir)
        return []
    messages: List[str] = []
    for name in sorted(os.listdir(users_dir)):
        if not valid_user_name(name) or not _owned_by(users_dir / name, name):
            continue      # pasta com o nome de outro usuário, criada por terceiros: não mexe nas coisas dele
        done = []
        # Nenhum erro de um usuário (crontab estranho, pasta presa, sistema de arquivos FUSE dele) pode
        # interromper a instalação: o agendador e a regra do sudo são gravados depois deste passo.
        try:
            if crontab_remove(name):
                done.append("linha do crontab")
        except Exception as exc:
            messages.append(f"  {name}: não foi possível limpar o crontab ({exc.__class__.__name__})")
        home = home_of(name)
        if home is not None:
            try:
                if _remove_tree(home / ".tick-bkp", _uid_of(name)):
                    done.append(f"{home}/.tick-bkp")
            except _NotOwned:
                messages.append(f"  {name}: {home}/.tick-bkp não é deste usuário e não foi apagada")
            except OSError as exc:
                messages.append(f"  {name}: não foi possível apagar {home}/.tick-bkp ({exc.strerror or exc})")
        messages.append(f"  {name}: tarefas e conexões" + (", " + ", ".join(done) if done else ""))
    try:
        shutil.rmtree(users_dir)
    except OSError as exc:
        # A pasta central já está fechada (700, root): o que sobrar dentro dela não fica acessível a ninguém.
        messages.append(f"  Aviso: não foi possível apagar tudo em {users_dir} ({exc.strerror or exc}); "
                        "apague à mão depois")
    return ["Dados da versão anterior removidos (cadastre as tarefas e conexões de novo):"] + messages


def main(argv: List[str]) -> int:
    data_root = Path(argv[0] if argv else DATA_ROOT)
    for line in remove_old_data(data_root):
        print(line)
    try:
        # Sem o cron instalado a pasta pode não existir: criada agora, o agendador já vale quando o cron chegar.
        os.makedirs(os.path.dirname(cron.CRON_FILE), mode=0o755, exist_ok=True)
        cron.write_file()
    except (OSError, cron.CronError) as exc:
        print(f"Aviso: não foi possível gravar {cron.CRON_FILE}: {exc}. Os agendamentos não vão rodar.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
