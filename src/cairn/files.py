# Stdlib only: the local server and `cairn attach` both read files to attach through here.
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

MAX_FILE = 25 * 1024 * 1024
# Never readable through attach, whatever the path: where keys, tokens and app data live.
_DENY_NAMES = re.compile(r"(?i)(^\.|^id_[a-z0-9]+(\.pub)?$|\.(pem|key|p12|pfx|kdbx|keystore|env|tfstate(\.backup)?)$"
                         r"|keychain|credential|secret|token|passw|kubeconfig|service.?account|^auth\.json$"
                         r"|^cookies$|^login data$)")


class Refused(ValueError):
    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def read(path: str) -> tuple[Path, bytes]:
    try:
        file = Path(path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise Refused(f"can't read {path}: {exc.strerror or exc}") from exc
    if any(_DENY_NAMES.search(part) for part in file.parts[1:]) or file.is_relative_to(Path.home() / "Library"):
        raise Refused("refused: attach never reads hidden files, app data, or anything named like a key, token, "
                      "credential or environment file", "refused_path")
    try:  # one open, no symlink swapped in after the check; a hard link could alias a denied file
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise Refused(f"can't read {path}: {exc.strerror or exc}") from exc
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise Refused(f"{path} is not a plain file", "refused_path")
        if st.st_size > MAX_FILE:
            raise Refused(f"files over {MAX_FILE // 1024 // 1024} MB aren't attached; attach a link instead")
        return file, f.read(MAX_FILE + 1)[:MAX_FILE]
