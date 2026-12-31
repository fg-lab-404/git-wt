# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""git-wt's temp directory: its log, project and task folder locks, and cd files."""

import contextlib
import errno
import os
import stat
from pathlib import Path
from typing import TextIO

_TEMP_DIR_PATH = Path(f"/tmp/git-wt-{os.getuid()}")  # noqa: S108
# 700: read, write, and enter for the owner; nothing for group and others.
DIR_MODE = 0o700
# 600: read and write for the owner; nothing for group and others.
FILE_MODE = 0o600


class TempDir:
    """A directory under /tmp that belongs to the current user and no one else.

    Files in it are created readable by their owner only and are never opened
    through a symlink. Every method raises ``OSError`` when the directory or the
    file cannot be used.
    """

    def __init__(self, path: Path) -> None:
        """Manage the directory at ``path``; it is created on first use."""
        self.path = path

    def ensure(self) -> Path:
        """Create the directory if needed, and make sure only this user can use it."""
        with contextlib.suppress(FileExistsError):
            self.path.mkdir(mode=DIR_MODE)
        info = self.path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            msg = f"{self.path} is not a directory owned by you"
            raise PermissionError(errno.EPERM, msg)
        if stat.S_IMODE(info.st_mode) != DIR_MODE:
            self.path.chmod(DIR_MODE)
        return self.path

    def open(self, name: str) -> TextIO:
        """Open the file ``name`` for appending, creating it if it is missing."""
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        fd = os.open(self.ensure() / name, flags, FILE_MODE)
        return os.fdopen(fd, "a", encoding="utf-8")

    def overwrite(self, path: Path, data: bytes) -> None:
        """Replace the contents of ``path``, an existing file in this directory."""
        if path.parent != self.path:
            msg = f"{path} is not in {self.path}"
            raise PermissionError(errno.EPERM, msg)
        flags = os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW
        fd = os.open(self.ensure() / path.name, flags)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)


TEMP_DIR = TempDir(_TEMP_DIR_PATH)
