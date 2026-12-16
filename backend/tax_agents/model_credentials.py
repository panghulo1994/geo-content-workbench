"""Dedicated persisted model secrets; no application or data-path imports."""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Mapping, MutableMapping


_MODEL_CREDENTIAL = re.compile(r"TAX_AGENTS_MODEL_(?:API_KEY|KEY_[A-Z0-9_]+)\Z")


def is_model_credential_name(name: str) -> bool:
    return _MODEL_CREDENTIAL.fullmatch(name) is not None


def resolve_model_credentials_path(
    environ: Mapping[str, str] | None = None, *, runtime_db_path: Path | None = None,
) -> Path | None:
    values = os.environ if environ is None else environ
    configured = values.get("TAX_AGENTS_MODEL_CREDENTIALS_PATH", "").strip()
    if configured:
        path = Path(configured).expanduser()
    elif values.get("TAX_AGENTS_DEPLOYMENT_MODE", "local") == "cloud":
        db = runtime_db_path or Path(values.get("TAX_AGENTS_DB_PATH", ""))
        if not db.is_absolute():
            raise ValueError("cloud model credentials require an absolute runtime DB path")
        path = db.parent / "model_credentials.env"
    else:
        return None
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("model credentials require an absolute regular file path")
    return path


def load_model_credentials(
    path: Path, environ: MutableMapping[str, str] | None = None,
) -> None:
    """Load validated model keys into empty slots; explicit process values win."""
    values = os.environ if environ is None else environ
    if path.is_symlink():
        raise ValueError("model credentials cannot use a symbolic link")
    if not path.exists():
        return
    if not path.is_file():
        raise ValueError("model credentials must be a regular file")
    parsed: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        if (not separator or not is_model_credential_name(name) or not value
                or "${" in value or "\x00" in value or name in parsed):
            raise ValueError(f"invalid dedicated model credential at line {number}")
        parsed[name] = value
    # Do not partially inject a file which fails later validation.
    for name, value in parsed.items():
        if not values.get(name):
            values[name] = value
