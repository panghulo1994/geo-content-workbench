"""Collect version-specific registry evidence and notices for a staged community candidate."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import tarfile
import zipfile
from urllib.parse import quote, urlsplit
from urllib.request import urlopen


PYTHON_LOCKS = ("backend/requirements.lock.txt", "geo-engine/requirements.lock.txt")
NPM_LOCK = "frontend/package-lock.json"
NOTICE_FILE = re.compile(r"^(licen[sc]es?|copying|notice|copyright|attribution|third[ _-]party)([ ._-].*)?$", re.I)
UPSTREAM_LICENSES = {
    ("@esbuild", "0.25.12"): "evanw/esbuild/208f539945b145e7c9d6d844290f81c3fe5af320/LICENSE.md",
    ("@esbuild", "0.28.2"): "evanw/esbuild/609683d892977362a0f99026cb74b96263d728a9/LICENSE.md",
    ("@rollup", "4.62.3"): "rollup/rollup/a80a1974c584bfa8b694fb5d1a20f3fa75ebaf0a/LICENSE.md",
    ("@polka/url", "1.0.0-next.29"): "lukeed/polka/02cbdb529ddca0a9f3d225e2abb2931924219cc3/license",
    ("sirv", "3.0.2"): "lukeed/sirv/1135207e92c40354543cbd15c763c7a61d79d432/license",
    ("langchain-community", "0.4.2"): "langchain-ai/langchain-community/7c10a5fa327f6aaaf7c932822a9e5d144891406e/LICENSE",
    ("opentelemetry-util-http", "0.67b1"): "open-telemetry/opentelemetry-python-contrib/42742a16c6197289c4f679caddc771c644187dc1/LICENSE",
}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def download(url, host, limit=32 * 1024 * 1024):
    def check(value):
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.netloc != host:
            raise ValueError(f"Unexpected registry origin: {parts.netloc}")

    check(url)
    with urlopen(url, timeout=30) as response:
        check(response.geturl())
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Registry response exceeds size limit")
    return data


def audit_inputs(root):
    packages = {}
    for path in PYTHON_LOCKS:
        text = (root / path).read_text(encoding="utf-8")
        entries = list(re.finditer(r"(?m)^([\w.-]+)==([^\s;\\]+)([^\n]*)", text))
        if not entries:
            raise ValueError(f"No pins found in {path}")
        for index, pin in enumerate(entries):
            name, version, marker = pin.groups()
            name = re.sub(r"[-_.]+", "-", name.lower())
            hashes = re.findall(r"--hash=sha256:([a-f0-9]{64})", text[pin.start():entries[index+1].start() if index+1 < len(entries) else len(text)])
            if not hashes:
                raise ValueError(f"Missing hashes for {name}=={version}")
            package = packages.setdefault(("pypi", name, version), {"ecosystem": "pypi", "name": name, "version": version, "pins": []})
            package["pins"].append({"lock": path, "marker": marker.strip().rstrip("\\").strip(), "sha256": hashes})
    lock = json.loads((root / NPM_LOCK).read_text(encoding="utf-8"))["packages"]
    for path, entry in lock.items():
        if not path:
            continue
        name = path.rsplit("node_modules/", 1)[-1]
        version = entry["version"]
        package = packages.setdefault(("npm", name, version), {"ecosystem": "npm", "name": name, "version": version, "pins": []})
        package["pins"].append({"lock": NPM_LOCK, "path": path, "license": entry.get("license"), "integrity": entry.get("integrity"), "dev": bool(entry.get("dev"))})
    return [packages[key] for key in sorted(packages)]


def archive_notices(data, destination):
    entries = []
    if data.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in archive.infolist():
                path = PurePosixPath(member.filename)
                if member.is_dir() or not (NOTICE_FILE.fullmatch(path.name) or any(part.lower() == "licenses" for part in path.parts[:-1])):
                    continue
                if member.file_size > 2 * 1024 * 1024:
                    raise ValueError("Notice exceeds size limit")
                entries.append((member.filename, archive.read(member)))
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive:
                name = PurePosixPath(member.name)
                if len(name.parts) > 5 or not member.isfile() or not NOTICE_FILE.fullmatch(name.name):
                    continue
                if member.size > 2 * 1024 * 1024:
                    raise ValueError("Notice exceeds size limit")
                entries.append((member.name, archive.extractfile(member).read()))
    notices = []
    for index, (name, body) in enumerate(entries, start=1):
        target = destination / f"{index}.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        notices.append({"archive_path": name, "file": target.as_posix(), "sha256": sha256(body)})
    return notices


def collect(package, output, built_filenames):
    ecosystem, name, version = (package[key] for key in ("ecosystem", "name", "version"))
    folder = output / ecosystem / quote(name, safe="") / quote(version, safe="")
    package["purl"] = f"pkg:{ecosystem}/{quote(name, safe='/')}@{version}"
    try:
        if ecosystem == "pypi":
            url = f"https://pypi.org/pypi/{quote(name)}/{quote(version)}/json"
            raw = download(url, "pypi.org")
            metadata = json.loads(raw)
            info = metadata["info"]
            package.update(declared_expression=info.get("license_expression"), declared_text=info.get("license"),
                           classifiers=[value for value in info.get("classifiers", []) if value.startswith("License ::")],
                           license_files=info.get("license_files") or [])
            allowed = {value for pin in package["pins"] for value in pin["sha256"]}
            records = [item for item in metadata["urls"] if item["digests"]["sha256"] in allowed]
            if not records:
                raise ValueError("Registry has no artifact matching the locked hashes")
            package["matched_artifacts"] = [{"filename": item["filename"], "url": item["url"], "sha256": item["digests"]["sha256"]} for item in records]
            package["review"] = "distribution_notice_pending"
            if not any((package["declared_expression"], package["declared_text"], package["classifiers"])):
                source = next((item for item in records if item["packagetype"] == "sdist" and item["filename"].endswith(".tar.gz")), None)
                if source is not None:
                    body = download(source["url"], "files.pythonhosted.org")
                    if sha256(body) != source["digests"]["sha256"]:
                        raise ValueError("Source does not match the SHA-256 lock")
                    package["notices"] = archive_notices(body, folder / "notices")
                    if (name, version) == ("chroma-hnswlib", "0.7.6") and any(
                        b"Apache License" in Path(item["file"]).read_bytes() and b"Version 2.0" in Path(item["file"]).read_bytes()
                        for item in package["notices"]
                    ):
                        package["source_license"] = "Apache-2.0"
                if not package.get("source_license"):
                    package["review"] = "license_unresolved"
            selected = [item for item in records if item["filename"] in built_filenames]
            if not selected:
                archives = [item for item in records if item["filename"].endswith((".whl", ".tar.gz"))]
                selected = sorted(archives, key=lambda item: (item["size"], item["filename"]))[:1]
            package["checked_distributions"] = []
            for index, artifact in enumerate(selected):
                body = download(artifact["url"], "files.pythonhosted.org", limit=128 * 1024 * 1024)
                if sha256(body) != artifact["digests"]["sha256"]:
                    raise ValueError("Python artifact does not match the SHA-256 lock")
                notices = archive_notices(body, folder / f"distribution-{index + 1}")
                package["checked_distributions"].append({
                    "filename": artifact["filename"], "sha256": sha256(body),
                    "evidence": "docker-build-log" if artifact["filename"] in built_filenames else "locked-alternate",
                    "notices": notices,
                })
        else:
            host = "registry.npmjs.org"
            url = f"https://{host}/{quote(name, safe='@')}/{quote(version)}"
            raw = download(url, host)
            metadata = json.loads(raw)
            if (metadata.get("name"), metadata.get("version")) != (name, version):
                raise ValueError("Registry response does not match requested package")
            dist = metadata["dist"]
            integrity = dist["integrity"]
            declared = metadata.get("license")
            package.update(declared_expression=declared if isinstance(declared, str) else None,
                           artifact=dist["tarball"], registry_integrity=integrity)
            if any(pin["integrity"] and pin["integrity"] != integrity for pin in package["pins"]):
                raise ValueError("Registry integrity conflicts with the lock")
            if any(pin["license"] != declared for pin in package["pins"]):
                raise ValueError("Registry license conflicts with the lock")
            algo, digest = integrity.split("-", 1)
            if algo not in {"sha512", "sha384", "sha256", "sha1"}:
                raise ValueError("Unsupported npm integrity digest")
            body = download(dist["tarball"], host, limit=128 * 1024 * 1024)
            if hashlib.new(algo, body).digest() != base64.b64decode(digest, validate=True):
                raise ValueError("npm archive does not match registry integrity")
            package["checked_distributions"] = [{"url": dist["tarball"], "sha256": sha256(body),
                "evidence": "npm-registry-integrity", "notices": archive_notices(body, folder / "distribution-1")}]
            package["review"] = "distribution_notice_pending" if declared else "license_unresolved"
        folder.mkdir(parents=True, exist_ok=True)
        receipt = folder / "registry.json"
        receipt.write_bytes(raw)
        package["registry_receipt"] = {"url": url, "sha256": sha256(raw), "file": receipt.relative_to(output).as_posix()}
        notice_groups = [package.get("notices", [])] + [item["notices"] for item in package.get("checked_distributions", [])]
        if not any(notice_groups) and ecosystem == "pypi":
            source = next((item for item in records if item["packagetype"] == "sdist" and item["filename"].endswith(".tar.gz")), None)
            if source and source["filename"] not in {item["filename"] for item in selected}:
                body = download(source["url"], "files.pythonhosted.org", limit=128 * 1024 * 1024)
                if sha256(body) != source["digests"]["sha256"]:
                    raise ValueError("Source does not match the SHA-256 lock")
                notices = archive_notices(body, folder / "source-notices")
                package["checked_distributions"].append({
                    "filename": source["filename"], "sha256": sha256(body),
                    "evidence": "locked-source-distribution", "notices": notices,
                })
                notice_groups.append(notices)
        for group in notice_groups:
            for item in group:
                item["file"] = Path(item["file"]).relative_to(output).as_posix()
        if package["review"] == "distribution_notice_pending":
            package["review"] = "notice_evidence_collected" if any(notice_groups) else "notice_text_missing"
    except (OSError, KeyError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
        package["review"] = "evidence_error"
        package["error"] = str(exc)
    return package


def collect_upstream(packages, output):
    """Record source evidence separately so it is not confused with archive evidence."""
    by_url = {}
    for package in packages:
        if package["review"] != "notice_text_missing":
            continue
        name = package["name"]
        group = name.split("/", 1)[0] if name.startswith(("@esbuild/", "@rollup/")) else name
        path = UPSTREAM_LICENSES.get((group, package["version"]))
        if not path:
            continue
        url = f"https://raw.githubusercontent.com/{path}"
        if url not in by_url:
            try:
                text = download(url, "raw.githubusercontent.com", limit=2 * 1024 * 1024)
                if not text.strip():
                    raise ValueError("Empty upstream notice")
                target = output / "upstream" / f"{sha256(text)}.txt"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(text)
                by_url[url] = {"url": url, "sha256": sha256(text), "file": target.relative_to(output).as_posix()}
            except (OSError, ValueError) as exc:
                by_url[url] = {"url": url, "error": str(exc)}
        package["upstream_notice"] = by_url[url]
        if "file" in by_url[url]:
            package["review"] = "upstream_notice_collected"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--docker-build-log", type=Path)
    args = parser.parse_args()
    packages = audit_inputs(args.candidate)
    args.output.mkdir(parents=True, exist_ok=False)
    filenames = set()
    if args.docker_build_log:
        log = args.docker_build_log.read_text(encoding="utf-8", errors="replace")
        filenames.update(re.findall(r"Downloading (\S+(?:\.whl|\.tar\.gz))(?=\s|$)", log))
    with ThreadPoolExecutor(max_workers=10) as executor:
        packages = list(executor.map(lambda pkg: collect(pkg, args.output, filenames), packages))
    collect_upstream(packages, args.output)
    fingerprints = {path: sha256((args.candidate / path).read_bytes()) for path in (*PYTHON_LOCKS, NPM_LOCK)}
    result = {"schema": "geo-community-dependency-audit-v1", "redistribution_status": "pending",
              "lock_sha256": fingerprints, "scope": "application lockfiles; OS and bundled native code require separate review",
              "packages": packages}
    def write(name, data):
        (args.output / name).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    write("DEPENDENCY_AUDIT.json", result)
    write("dependencies.cdx.json", {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
          "components": [{"type": "library", "name": p["name"], "version": p["version"], "purl": p["purl"]} for p in packages]})
    notices = ["# Third-party attribution evidence", "", "Local candidate only. Artifact evidence below is subject to redistribution review; base images and bundled native code are separate.", ""]
    for package in packages:
        license_evidence = package.get("declared_expression") or package.get("source_license") or "; ".join(package.get("classifiers", [])) or "See registry receipt"
        notices.extend([f"## {package['ecosystem']}: {package['name']} {package['version']}", "", f"Declared license: {license_evidence}", ""])
        for item in package.get("notices", []) + [notice for artifact in package.get("checked_distributions", []) for notice in artifact["notices"]]:
            notices.append(f"- [{item['archive_path']}]({item['file'].replace('%', '%25')})")
        upstream = package.get("upstream_notice", {})
        if "file" in upstream:
            notices.append(f"- [License from the corresponding upstream source]({upstream['file']})")
        if package["review"] not in {"notice_evidence_collected", "upstream_notice_collected"}:
            notices.append(f"- Requires review: {package['review']}")
        notices.append("")
    (args.output / "THIRD_PARTY_NOTICES.md").write_text("\n".join(notices), encoding="utf-8")
    print(f"Inventoried {len(packages)} unique package versions; registry receipts: {sum('registry_receipt' in p for p in packages)}; "
          f"with archive or upstream notice text: {sum(p['review'] in {'notice_evidence_collected', 'upstream_notice_collected'} for p in packages)}")


if __name__ == "__main__":
    main()
