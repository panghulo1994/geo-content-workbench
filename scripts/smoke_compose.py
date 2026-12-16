"""Verify a fresh community Compose stack using an isolated fixture environment."""

from __future__ import annotations

import argparse
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener

from smoke_local import request


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--fixture-env", type=Path, required=True)
    args = parser.parse_args()
    config = dict(line.split("=", 1) for line in args.fixture_env.read_text(encoding="utf-8").splitlines() if "=" in line)
    if config.get("TAX_AGENTS_MODEL_NAME") != "fixture-unused":
        parser.error("Use a fresh Compose project and the synthetic fixture .env")

    base = f"http://127.0.0.1:{args.port}"
    # Chromium permits Secure cookies on localhost. Mirror that only on this fixed origin.
    cookies = CookieJar(DefaultCookiePolicy(secure_protocols=("http",)))
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(cookies))
    with opener.open(base + "/", timeout=10) as response:
        assert response.geturl() == base + "/" and b'<div id="root">' in response.read()
    assert request(opener, base + "/health")["status"] == "ok"
    request(opener, base + "/api/tasks", status=401)
    request(opener, base + "/api/session", status=401)
    request(opener, base + "/api/session", status=401, headers={"X-API-Token": "invalid-fixture-key"})
    request(opener, base + "/api/session", status=204, headers={"X-API-Token": config["TAX_AGENTS_API_TOKEN"]})
    assert any(c.name == "tax_agents_session" and c.secure and c.has_nonstandard_attr("HttpOnly") for c in cookies)
    assert request(opener, base + "/api/tasks")["items"] == []
    assert request(opener, base + "/api/studio/assistant/status")["error_code"] == "BROWSER_EXECUTION_DISABLED"
    request(opener, base + "/api/studio/browser/ensure", status=404)
    request(opener, base + "/api/geo/browser-profiles", status=404)
    print("PASS: homepage, health, authenticated session, and disabled browser adapters")

    boundary = "geo-fixture-markdown"
    text = "# Synthetic planter\nThe planterfixture reservoir holds one litre.\n"
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="planterfixture.md"\r\n'
        f"Content-Type: text/markdown\r\n\r\n{text}\r\n--{boundary}--\r\n"
    ).encode("ascii")
    upload = request(opener, base + "/api/kb/upload", data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert upload["count"] == 1
    file_id = upload["uploaded"][0]["id"]
    request(opener, base + f"/api/kb/update/{file_id}", payload={"content": text})
    assert request(opener, base + f"/api/kb/confirm/{file_id}", payload={})["success"]
    for profile in ("general", "fixture-other"):
        query = urlencode({"profile_id": profile, "query": "planterfixture"})
        hits = request(opener, base + "/api/kb/retrieve?" + query)["results"]
        files = request(opener, base + "/api/kb/files?" + urlencode({"profile_id": profile}))["files"]
        assert any("reservoir holds one litre" in hit["content_snippet"] for hit in hits) == (profile == "general")
        assert any(item["id"] == file_id for item in files) == (profile == "general")
    print("PASS: uploaded and retrieved synthetic knowledge; profile-scoped list and retrieval")

    task = request(opener, base + "/api/tasks", status=201, payload={
        "title": "Synthetic planter guide", "user_request": "Draft a synthetic planter guide.",
        "content_type": "article", "target_platforms": ["wechat"],
    })["task"]
    assert (task["profile_id"], task["source"], task["workflow_mode"]) == ("general", "content", "community")
    workflow = request(opener, base + "/api/workflow")
    assert "media_production" not in str(workflow)
    template = request(opener, base + "/api/geo/templates", status=201, payload={
        "name": "Synthetic template", "fact_fields": [{"key": "claim", "label": "Claim"}],
    })
    project = request(opener, base + "/api/geo/projects", status=201, payload={
        "name": "Synthetic planter", "template_id": template["id"], "objective": "Fixture", "audience": "Test readers",
    })
    task_id = task["task_id"]
    project_url = base + f'/api/geo/projects/{project["id"]}'
    binding = request(opener, base + f"/api/tasks/{task_id}/geo-binding", method="PUT", payload={
        "project_id": project["id"],
    })
    assert binding["binding"]["status"] == "active"
    assert request(opener, base + f"/api/tasks/{task_id}/geo-sync")["remote"]["status"] == "confirmed"
    question = request(opener, project_url + "/records", status=201, payload={
        "kind": "question", "title": "How large is the synthetic planter reservoir?",
        "metadata": {"keyword": "planterfixture", "intent": "fixed_baseline", "priority": "medium", "target_models": ["fixture"]},
    })
    assert question["execution_mode"] == "test_fixture", "The GEO service must use GEO_TEST_FIXTURE_MODE=1"
    runs = [request(opener, project_url + "/test-runs", status=201, payload={
        "question_id": question["id"], "model_name": "fixture", "max_questions": 1,
    }) for _ in range(2)]
    assert runs[0]["id"] != runs[1]["id"] and all(question["id"] in run["relations"] for run in runs)
    assert all(run["execution_mode"] == "test_fixture" for run in runs)
    for run in runs:
        saved = request(opener, base + f'/api/geo/test-runs/{run["id"]}/evidence', method="PUT", payload={
            "answer": "Synthetic fixture answer: the reservoir holds one litre.",
            "sources": [{"title": "Synthetic fixture", "url": "https://example.org/planterfixture"}],
            "outcomes": {"query_succeeded": True, "content_retrieved": True, "cited_as_source": True},
            "manual_review": "confirmed",
        })
        assert saved["execution_mode"] == "test_fixture"
    report = request(opener, project_url + "/reports/overview")
    assert not any(report["model_citation_counts"].values()) and not report["total_works_adopted"]
    print("PASS: copy-only task, GEO project, repeated fixture question, and report with no real observations")


if __name__ == "__main__":
    main()
