"""Destinos de backup. `create_transport` escolhe a implementação pelo tipo do destino.

As bibliotecas de cada protocolo só são importadas quando usadas, assim um
problema em uma delas não impede o uso dos outros destinos.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .base import Transport, TransportError


def create_transport(conn, password: Optional[str], known_hosts: Path) -> Transport:
    """`conn` é uma core.config.Connection."""
    t = conn.type
    if t == "local":
        from .local import LocalTransport
        return LocalTransport(conn.path)
    if t == "sftp":
        from .sftp import SftpTransport
        return SftpTransport(conn.host, conn.effective_port(), conn.username,
                             password or "", conn.remote_path(), known_hosts)
    if t == "smb":
        from .smb import SmbTransport
        return SmbTransport(conn.host, conn.effective_port(), conn.username,
                            password or "", conn.smb_share, conn.smb_folder, conn.smb_encrypt)
    if t in ("ftp", "ftps"):
        from .ftp import FtpTransport
        return FtpTransport(conn.host, conn.effective_port(), conn.username,
                            password or "", conn.remote_path(), tls=(t == "ftps"),
                            implicit=conn.ftps_implicit, verify_cert=conn.verify_cert)
    raise TransportError(f"tipo de destino desconhecido: {t}")
