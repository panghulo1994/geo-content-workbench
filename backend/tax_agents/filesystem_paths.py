"""Filesystem spelling for backend I/O; logical asset identities stay unchanged."""
import os
from pathlib import Path


def _filesystem_path(path: Path) -> Path:
    """Use extended Windows paths, including UNC, without changing global policy.

    Matches runtime/unified_backup.py's restore boundary. Runtime backup tools
    ship separately from this backend and cannot be its deployed dependency.
    Call only at filesystem I/O, after the caller's root/link/path checks.
    """
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)