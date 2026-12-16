"""Path-independent identities for the first-party dialogue renderer closure.

These are reviewed source identities, not automatic approvals or signatures.
Runtime libraries, fonts, models and frozen render inputs have separate receipts.
"""
from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
import importlib
import json
from pathlib import Path
import re
import sys
from types import CodeType
from typing import Any

SCHEME = "dialogue-source-closure-v1"
CORE_SOURCES = ("dialogue_video_engine.py", "dialogue_alignment.py",
                "dialogue_contract.py", "dialogue_motion_safety.py")
MOTION_SOURCES = ("project_video_engine.py", "xiaohei_motion.py")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def normalize_source_identity(value: Any) -> dict[str, Any]:
    """Accept exactly the reviewed roles; never let a manifest choose its scope."""
    if not isinstance(value, Mapping) or set(value) != {"scheme", "motion", "sources"}:
        raise ValueError("invalid dialogue source identity schema")
    if value["scheme"] != SCHEME or value["motion"] not in ("none", "xiaohei"):
        raise ValueError("unsupported dialogue source identity mode")
    sources = value["sources"]
    expected = set(CORE_SOURCES + (MOTION_SOURCES if value["motion"] == "xiaohei" else ()))
    if not isinstance(sources, Mapping) or set(sources) != expected:
        raise ValueError("dialogue source identity does not cover its fixed source roles")
    if any(not isinstance(v, str) or _DIGEST.fullmatch(v) is None for v in sources.values()):
        raise ValueError("invalid dialogue source digest")
    return {"scheme": SCHEME, "motion": value["motion"],
            "sources": {name: sources[name] for name in sorted(expected)}}


def identity_digest(value: Any) -> str:
    """Hash a versioned, canonical role/hash map with no machine-specific paths."""
    canonical = json.dumps(normalize_source_identity(value), sort_keys=True,
                           separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return sha256(b"tax-agents-dialogue-source-identity-v1\0" + canonical).hexdigest()


def collect_source_identity(source_dir: Path, *, motion_script: Path | None = None) -> dict[str, Any]:
    """Read exact source bytes; absence is fatal, never substitute a version string."""
    source_dir = Path(source_dir)
    files = {name: source_dir / name for name in CORE_SOURCES}
    if motion_script is not None:
        files["project_video_engine.py"] = Path(motion_script)
        files["xiaohei_motion.py"] = Path(motion_script).with_name("xiaohei_motion.py")
    sources = {}
    for role, path in files.items():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("dialogue source is unavailable or outside the source size bound: " + role)
        sources[role] = sha256(path.read_bytes()).hexdigest()
    return normalize_source_identity({"scheme": SCHEME,
        "motion": "xiaohei" if motion_script is not None else "none", "sources": sources})


def validate_render_identity(asset: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a new dialogue result against the mandatory source protocol."""
    if asset.get("video_engine_profile") != "dialogue" or "video_engine_identity" not in asset:
        raise ValueError("VIDEO_DIALOGUE_SOURCE_IDENTITY_REQUIRED")
    try:
        identity = normalize_source_identity(asset["video_engine_identity"])
        if identity_digest(identity) != asset.get("video_engine_sha256"):
            raise ValueError("source identity digest mismatch")
    except (TypeError, ValueError) as exc:
        raise ValueError("VIDEO_DIALOGUE_SOURCE_IDENTITY_INVALID") from exc
    return identity


def verify_loaded_sources(engine_module: Any, identity: Mapping[str, Any]) -> None:
    """Refuse cached old core modules paired with a new on-disk identity.

    Check the globals of the functions actually bound into the engine, rather
    than trusting a possibly replaced alias in sys.modules. Activation still
    requires draining and starting a fresh media worker for the full closure.
    """
    sources = normalize_source_identity(identity)["sources"]
    bindings = [("dialogue_video_engine.py", vars(engine_module))]
    for name in ("align_spoken_text", "build_phrase_cues", "negation_hotwords",
                 "write_dialogue_ass", "write_srt", "write_words_srt"):
        function = getattr(engine_module, name, None)
        globals_ = getattr(function, "__globals__", {})
        if globals_.get(name) is not function:
            raise RuntimeError("VIDEO_DIALOGUE_LOADED_SOURCE_MISMATCH: superseded alignment binding")
        bindings.append(("dialogue_alignment.py", globals_))
    for name in ("dialogue_digest", "normalize_turn"):
        function = getattr(engine_module, name, None)
        globals_ = getattr(function, "__globals__", {})
        if globals_.get(name) is not function:
            raise RuntimeError("VIDEO_DIALOGUE_LOADED_SOURCE_MISMATCH: superseded contract binding")
        bindings.append(("dialogue_contract.py", globals_))
    package = getattr(engine_module, "__package__", None) or "tax_agents"
    motion = importlib.import_module(package + ".dialogue_motion_safety")
    bindings.append(("dialogue_motion_safety.py", vars(motion)))
    checked_globals: set[int] = set()
    for role, globals_ in bindings:
        if globals_.get("_LOADED_SOURCE_SHA256") != sources[role]:
            raise RuntimeError("VIDEO_DIALOGUE_LOADED_SOURCE_MISMATCH: " + role)
        if id(globals_) in checked_globals:
            continue
        actual_code = globals_.get("_LOADED_MODULE_CODE")
        if not isinstance(actual_code, CodeType):
            raise RuntimeError("VIDEO_DIALOGUE_LOADED_SOURCE_MISMATCH: missing module code " + role)
        try:
            data = Path(globals_["__file__"]).read_bytes()
            if sha256(data).hexdigest() != sources[role]:
                raise ValueError("module source bytes changed")
            current_code = compile(data, actual_code.co_filename, "exec",
                dont_inherit=True, optimize=sys.flags.optimize)
        except (KeyError, OSError, SyntaxError, TypeError, ValueError) as error:
            raise RuntimeError("VIDEO_DIALOGUE_LOADED_SOURCE_MISMATCH: " + role) from error
        # CodeType structural equality is stable for normal source/pyc imports;
        # marshal byte equality is not. This includes module constants and
        # nested function code, not only a function's co_code instruction bytes.
        if actual_code != current_code:
            raise RuntimeError("VIDEO_DIALOGUE_LOADED_SOURCE_MISMATCH: stale module code " + role)
        checked_globals.add(id(globals_))
