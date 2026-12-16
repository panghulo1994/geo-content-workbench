"""Stage and verify a local community candidate from exact reviewed paths."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re


ROOT = Path(__file__).resolve().parents[1]
INVENTORY = "release/community-files.txt"
MANIFEST = "RELEASE_MANIFEST.json"
STUB = "frontend/src/CommunityUnavailable.tsx"
CONTEXT_INPUTS = {
    "control": ("backend/", "workflow/", "data/profiles/general/profile.json", "containers/control-entrypoint.sh", "scripts/smoke_community_flow.py"),
    "geo": ("geo-engine/", "backend/tax_agents/evidence_relocation.py"),
    "frontend": ("frontend/", "containers/frontend.nginx.conf"),
}
FRONTEND_EXCLUSIONS = {
    ("frontend/src/App.tsx", "./components/layout/Layout"),
    ("frontend/src/components/layout/Topbar.tsx", "../tasks/LocalImportDialog"),
    ("frontend/src/components/tasks/EmptyStage.tsx", "./LocalImportDialog"),
    *(("frontend/src/components/tasks/TaskMainStage.tsx", "./" + name) for name in (
        "PlatformDeliveryBoard", "FirstCommentExecutionPanel", "DialogueReviewPanel", "MediaRecoveryPlan",
    )),
}
# These hash-locked stanzas belong to tools that are outside the candidate.
LOCK_EXCLUSIONS = {
    # aiohttp-retry is still required by the locked kubernetes dependency of Chroma.
    "backend/requirements.lock.txt": {"edge-tts"},
    "geo-engine/requirements.lock.txt": {"playwright", "greenlet", "coverage", "pillow", "psutil"},
}


def safe_path(root, relative):
    path = PurePosixPath(relative)
    if path.as_posix() != relative or path.is_absolute() or any(
        part == ".." or ":" in part or "\\" in part for part in path.parts
    ):
        raise ValueError(f"Invalid candidate path: {relative}")
    target = root.joinpath(*path.parts)
    for parent in (target, *target.parents):
        if parent == root:
            break
        if parent.is_symlink() or getattr(parent.lstat(), "st_file_attributes", 0) & 0x400:
            raise ValueError(f"Links are not accepted: {relative}")
    return target


def lock_subset(text, excluded):
    starts = list(re.finditer(r"(?m)^([a-zA-Z0-9_.-]+)==", text))
    present = {match[1].lower() for match in starts}
    if not excluded <= present:
        raise ValueError(f"Review changed lockfile; expected entries missing: {sorted(excluded - present)}")
    return "# Community subset of the SHA-256 lock. Excluded: " + ", ".join(sorted(excluded)) + "\n" + "".join(
        text[entry.start():starts[index + 1].start() if index + 1 < len(starts) else len(text)]
        for index, entry in enumerate(starts) if entry[1].lower() not in excluded
    )


def stage_contents(root, relative):
    source = safe_path(root, relative)
    data = source.read_bytes()
    if relative in LOCK_EXCLUSIONS:
        text = data.decode().replace("\r\n", "\n")
        if not text.startswith("# Community subset of the SHA-256 lock."):
            data = lock_subset(text, LOCK_EXCLUSIONS[relative]).encode()
    for importer, excluded in sorted(FRONTEND_EXCLUSIONS):
        if importer == relative:
            old = f"import('{excluded}')".encode()
            prefix = "../" * (len(PurePosixPath(relative).parts) - 3) or "./"
            replacement = f"import('{prefix}CommunityUnavailable')".encode()
            if old not in data and replacement in data:
                continue
            if data.count(old) != 1:
                raise ValueError(f"Review changed optional frontend import: {relative}: {excluded}")
            data = data.replace(old, replacement)
    return data


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(root, output):
    paths = (root / INVENTORY).read_text(encoding="utf-8").splitlines()
    if not paths or paths != sorted(set(paths)):
        raise ValueError("Candidate inventory must contain sorted unique paths")
    output.mkdir(parents=True, exist_ok=False)
    for relative in paths:
        data = stage_contents(root, relative)
        destination = output / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    # TypeScript must still resolve dead standard-edition import branches.
    (output / STUB).write_text(
        "export default function Unavailable(_props: Record<string, unknown>) { return null; }\n",
        encoding="utf-8",
    )
    context_policies = []
    for service, inputs in CONTEXT_INPUTS.items():
        policy = f"containers/{service}.Dockerfile.dockerignore"
        files = [path for path in [*paths, STUB] if any(
            path.startswith(item) if item.endswith("/") else path == item for item in inputs
        )]
        (output / policy).write_text("**\n" + "".join(f"!{path}\n" for path in sorted(files)), encoding="utf-8")
        context_policies.append(policy)
    (output / MANIFEST).write_text(json.dumps({
        "schema": "geo-community-source-v1",
        "public_release": False,
        "files": {path: digest(output / path) for path in sorted([*paths, STUB, *context_policies])},
    }, indent=2) + "\n", encoding="utf-8")


def verify(output):
    expected = json.loads((output / MANIFEST).read_text(encoding="utf-8"))["files"]
    actual = {p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()} - {MANIFEST}
    if actual != set(expected):
        raise ValueError(f"Candidate paths differ: unexpected={sorted(actual - set(expected))}, missing={sorted(set(expected) - actual)}")
    for relative, value in expected.items():
        if digest(safe_path(output, relative)) != value:
            raise ValueError(f"Candidate digest differs: {relative}")
    return len(expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    if not args.verify:
        build(ROOT, output)
    print(f"Verified {verify(output)} candidate files: {output}")


if __name__ == "__main__":
    main()
