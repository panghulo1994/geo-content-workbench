"""Run a loopback smoke test using only fresh SQLite state and synthetic input."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
COMMUNITY_IMPORT_GUARD = r'''
import builtins
original = builtins.__import__
banned = (
    "tax_agents.safe_fill", "tax_agents.first_comment", "tax_agents.assistant_",
    "tax_agents.studio_", "tax_agents.execution_node", "tax_agents.operations",
    "tax_agents.outbound_adapter", "tax_agents.cloud_runtime",
    "tax_agents.cloud_write_gate", "tax_agents.platform_fill_keys",
)
def guarded(name, *args, **kwargs):
    if any(name == prefix or name.startswith(prefix) for prefix in banned):
        raise RuntimeError("community runtime imported optional platform module: " + name)
    return original(name, *args, **kwargs)
builtins.__import__ = guarded
import tax_agents.server
print("PASS: community server imports without optional platform modules")
'''


def free_ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]


@contextmanager
def service(command, cwd, environ, log_path):
    with log_path.open("wb") as log:
        child = subprocess.Popen(command, cwd=cwd, env=environ, stdout=log, stderr=subprocess.STDOUT)
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def wait_for_http(opener, url, child):
    deadline = time.monotonic() + 60
    while child.poll() is None and time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=2) as response:
                if response.status == 200:
                    return
        except (URLError, TimeoutError):
            time.sleep(0.25)
    raise RuntimeError(f"Service failed to become ready at {url}, exit={child.poll()}")


def request(opener, url, *, status=200, payload=None, data=None, headers=None, method=None):
    headers = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        response = opener.open(Request(url, data=data, headers=headers, method=method), timeout=10)
    except HTTPError as error:
        response = error
    with response:
        body = response.read()
        if response.status != status:
            raise RuntimeError(f"{url} returned {response.status}: {body[:450]!r}")
        return json.loads(body) if body else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control-python", default=sys.executable)
    parser.add_argument("--geo-python", default=sys.executable)
    parser.add_argument("--control-deps", type=Path, help="Optional pip --target directory")
    parser.add_argument("--geo-deps", type=Path, help="Optional pip --target directory")
    parser.add_argument("--frontend", action="store_true", help="Exercise the built Vite preview proxy")
    args = parser.parse_args()

    sandbox = Path(tempfile.mkdtemp(prefix="geo-workbench-smoke-"))
    print(f"Smoke-test state and logs: {sandbox}", flush=True)
    project = sandbox / "backend"
    shutil.copytree(ROOT / "backend/config", project / "config")
    shutil.copytree(ROOT / "workflow", sandbox / "workflow")
    profiles = sandbox / "profiles"
    (profiles / "general").mkdir(parents=True)
    shutil.copyfile(ROOT / "data/profiles/general/profile.json", profiles / "general/profile.json")
    control_port, geo_port, frontend_port = free_ports(3)
    control_url = f"http://127.0.0.1:{control_port}"
    geo_url = f"http://127.0.0.1:{geo_port}"
    token = secrets.token_urlsafe(48)
    inherited = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR") if key in os.environ}
    common = {**inherited, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    control_env = {
        **common,
        "PYTHONPATH": os.pathsep.join(str(path.resolve()) for path in (ROOT / "backend", args.control_deps) if path is not None),
        "TAX_AGENTS_PROJECT_ROOT": str(project),
        "TAX_AGENTS_DB_PATH": str(sandbox / "control/state.db"),
        "TAX_AGENTS_DATA_ROOT": str(sandbox / "control"),
        "TAX_AGENTS_PROFILES_ROOT": str(profiles),
        "TAX_AGENTS_API_TOKEN": secrets.token_urlsafe(48),
        "TAX_AGENTS_MCP_API_TOKEN": secrets.token_urlsafe(48),
        "TAX_AGENTS_AUTHORITY_SECRET": secrets.token_urlsafe(48),
        "TAX_AGENTS_PORT": str(control_port),
        "TAX_AGENTS_BROWSER_EXECUTION_ENABLED": "0",
        "TAX_AGENTS_WORKFLOW_VARIANT": "community",
        "TAX_AGENTS_GEO_BASE_URL": geo_url,
        "TAX_AGENTS_GEO_INTERNAL_TOKEN": token,
        "TAX_AGENTS_GEO_SYNC_EXECUTION_MODE": "test_fixture",
        "TAX_AGENTS_MODEL_BASE_URL": "http://127.0.0.1:1/v1",
        "TAX_AGENTS_MODEL_API_KEY": "local-smoke-placeholder",
        "TAX_AGENTS_MODEL_NAME": "fixture-unused",
        "ANONYMIZED_TELEMETRY": "False",
    }
    geo_env = {
        **common,
        "PYTHONPATH": os.pathsep.join(str(path.resolve()) for path in (ROOT / "geo-engine", ROOT / "backend", args.geo_deps) if path is not None),
        "GEO_DATABASE_PATH": str(sandbox / "geo/geo.db"),
        "GEO_BRAND_PROFILE_PATH": str(profiles / "general/profile.json"),
        "GEO_BRIDGE_API_TOKEN": token,
        "GEO_TEST_FIXTURE_MODE": "1",
        "GEO_WORKFLOW_VARIANT": "community",
    }
    http = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    import_probe = subprocess.run(
        [args.control_python, "-c", COMMUNITY_IMPORT_GUARD],
        cwd=ROOT,
        env=control_env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if import_probe.returncode != 0:
        raise RuntimeError(f"Community import boundary failed: {import_probe.stderr[-1200:]}")
    print(import_probe.stdout.strip(), flush=True)
    community_flow = subprocess.run(
        [args.control_python, str(ROOT / "scripts" / "smoke_community_flow.py")],
        cwd=ROOT,
        env=control_env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if community_flow.returncode != 0:
        raise RuntimeError(
            f"Community publication flow failed: {community_flow.stdout[-1200:]}\n"
            f"{community_flow.stderr[-1600:]}"
        )
    print(community_flow.stdout.strip(), flush=True)

    with ExitStack() as stack:
        geo = stack.enter_context(service(
            [args.geo_python, "-s", "-m", "uvicorn", "app.main:create_app", "--factory", "--port", str(geo_port)],
            sandbox, geo_env, sandbox / "geo.log",
        ))
        wait_for_http(http, geo_url, geo)
        request(http, geo_url + "/api/projects", status=401)
        control = stack.enter_context(service(
            [args.control_python, "-s", "-m", "tax_agents.server"],
            sandbox, control_env, sandbox / "control.log",
        ))
        wait_for_http(http, control_url + "/health", control)
        base = control_url
        if args.frontend:
            frontend = ROOT / "frontend"
            base = f"http://127.0.0.1:{frontend_port}"
            preview = stack.enter_context(service(
                ["node", "node_modules/vite/bin/vite.js", "preview", "--host", "127.0.0.1", "--port", str(frontend_port), "--strictPort"],
                frontend, {**inherited, "VITE_BACKEND_TARGET": control_url}, sandbox / "frontend.log",
            ))
            wait_for_http(http, base, preview)

        request(http, base + "/api/tasks", status=401)
        request(http, base + "/api/session", status=204)
        if request(http, base + "/api/tasks")["items"] != []:
            raise RuntimeError("Expected a clean workspace")
        browser = request(http, base + "/api/studio/assistant/status")
        if browser.get("error_code") != "BROWSER_EXECUTION_DISABLED":
            raise RuntimeError(f"Expected disabled browser execution, got {browser!r}")
        request(http, base + "/api/studio/browser/ensure", status=404)
        harvest = request(
            http,
            base + "/api/tasks/synthetic-task/harvest-urls",
            status=409,
            payload={},
        )
        if harvest.get("error", {}).get("code") != "BROWSER_EXECUTION_DISABLED":
            raise RuntimeError(f"Expected platform harvesting to be disabled, got {harvest!r}")

        boundary = "community-smoke-document"
        document = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"sample.md\"\r\n"
            "Content-Type: text/markdown\r\n\r\n# Synthetic reference\nA sample planter includes a 1 L reservoir.\r\n"
            f"--{boundary}--\r\n"
        ).encode("ascii")
        upload = request(http, base + "/api/kb/upload", data=document, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        if upload["count"] != 1:
            raise RuntimeError("Synthetic reference was not uploaded")

        task = request(http, base + "/api/tasks", status=201, payload={
            "title": "Synthetic planter guide", "user_request": "Write a planter setup guide.",
            "content_type": "article", "target_platforms": ["wechat"],
        })["task"]
        if (task["profile_id"], task["source"], task["workflow_mode"]) != (
            "general", "content", "community"
        ):
            raise RuntimeError("Unexpected starter-task scope")
        template = request(http, base + "/api/geo/templates", status=201, payload={
            "name": "Synthetic template", "fact_fields": [{"key": "claim", "label": "Claim"}],
        })
        geo_project = request(http, base + "/api/geo/projects", status=201, payload={
            "name": "Synthetic planter project", "template_id": template["id"],
            "objective": "Verify report rendering for a fresh project", "audience": "Test readers",
        })
        report = request(http, base + f"/api/geo/projects/{geo_project['id']}/reports/overview")
        if any(report["model_citation_counts"].values()) or report["total_works_adopted"]:
            raise RuntimeError("A new fixture project unexpectedly has observed results")

    print("PASS: local session, disabled platform automation, synthetic upload/task and empty GEO report")


if __name__ == "__main__":
    main()
