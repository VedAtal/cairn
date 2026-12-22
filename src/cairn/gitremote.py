# Stdlib only: the CLI's hooks use it to find which bound area a file is in.

from __future__ import annotations

import re
from pathlib import Path

_URL = re.compile(r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/]+@)?([^:/]+)(?::\d+)?[:/](.+?)(?:\.git)?/*$", re.I)
_ORIGIN = re.compile(r'^\[remote "origin"\][^\[]*?^\s*url\s*=\s*(\S+)', re.M | re.S)


def normalize(url: str) -> str:
    # A repo's SSH, scp-style and HTTPS remotes normalize to one host/path, case-folded.
    url = url.strip()
    m = _URL.match(url)
    return f"{m[1]}/{m[2]}".lower() if m else url.lower()


def remote_of(path: str | Path) -> str | None:
    # The origin of the repo holding path, read from its git config; worktrees share their repo's.
    here = Path(path).expanduser().absolute()
    for d in (here, *here.parents) if here.is_dir() else here.parents:
        git = d / ".git"
        if git.is_dir():
            return _origin(git)
        if git.is_file():
            target = Path(git.read_text().removeprefix("gitdir:").strip())
            gitdir = target if target.is_absolute() else d / target
            common = gitdir / "commondir"
            return _origin((gitdir / common.read_text().strip()).resolve() if common.exists() else gitdir)
    return None


def _origin(gitdir: Path) -> str | None:
    try:
        m = _ORIGIN.search((gitdir / "config").read_text())
    except OSError:
        return None
    return normalize(m[1]) if m else None
