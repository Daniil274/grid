"""Надёжная атомарная запись файлов конфигурации.

Замена всегда идёт через временный файл в той же директории: читатель видит
старое содержимое целиком либо новое, но не частично записанное. Перед
заменой содержимое сбрасывается на диск (``fsync``), после — по возможности
синхронизируется директория. При любой ошибке до замены старый файл остаётся
нетронутым, а временный удаляется.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, os.PathLike]


def _default_file_mode() -> int:
    """Права нового файла с учётом текущей umask, как у обычного создания."""
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def _existing_mode(path: Path) -> Optional[int]:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return None


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync каталога: на некоторых платформах он недоступен."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)


def atomic_write_bytes(path: PathLike, data: bytes, *, mode: Optional[int] = None) -> None:
    """Атомарно заменить *path* байтами *data*.

    Права существующего файла сохраняются; для нового используется *mode*,
    а без него — обычные права с учётом umask. Ошибка записи, сброса или
    замены пробрасывается, временный файл убирается, старый файл цел.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    permissions = mode if mode is not None else _existing_mode(target)
    if permissions is None:
        permissions = _default_file_mode()

    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temporary = Path(temporary_name)
    replaced = False
    try:
        try:
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        os.chmod(temporary, permissions)
        os.replace(temporary, target)
        replaced = True
    except BaseException:
        if not replaced:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    _fsync_directory(target.parent)


def atomic_write_text(
    path: PathLike,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: Optional[int] = None,
) -> None:
    """Атомарно заменить *path* текстом *text* в кодировке *encoding*."""
    atomic_write_bytes(path, text.encode(encoding), mode=mode)


def atomic_write(
    path: PathLike,
    content: Union[str, bytes],
    *,
    encoding: str = "utf-8",
    mode: Optional[int] = None,
) -> None:
    """Атомарно записать *content*: текст кодируется, байты пишутся как есть."""
    if isinstance(content, bytes):
        atomic_write_bytes(path, content, mode=mode)
    else:
        atomic_write_text(path, content, encoding=encoding, mode=mode)
