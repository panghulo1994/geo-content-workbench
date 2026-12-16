"""Exercise community manual handoff, publication, self-review, and GEO sync."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from tax_agents.config import load_project_config
from tax_agents.control_service import ControlService
from tax_agents.agent_runner import build_agent_executors
from tax_agents.auto_approval import build_auto_approval_executors
from tax_agents.geo_client import GeoClient
from tax_agents.geo_sync import GeoSyncDispatcher, GeoSyncOutbox, build_geo_sync_event
from tax_agents.manual_handoff import ManualHandoffExecutor
from tax_agents.orchestrator import Orchestrator
from tax_agents.state_store import ActorAuthority, StateStore
from tax_agents.workflow_runtime import build_workflow_runtime
from tax_agents.workflow_snapshot import compile_workflow_snapshot


class SyntheticFixtureGateway:
    """Deterministic, offline outputs for workflow contract acceptance only."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, request: dict, **kwargs: object) -> dict:
        stage_id = request["stage_id"]
        self.calls.append(stage_id)
        return {"artifacts": self._artifacts(stage_id, request)}

    @staticmethod
    def _artifacts(stage_id: str, request: dict) -> dict:
        if stage_id == "intake":
            return {"task_brief": {
                "objective": "Explain the synthetic planter setup",
                "audience": "People caring for a sample planter",
                "reference_document_summary": {
                    "document": "synthetic-planter.md",
                    "potential_audiences": ["planter owners"],
                    "available_fact_leads": [{
                        "claim": "The sample guide says to check the reservoir before refilling.",
                        "sources": ["synthetic-planter.md, line 1"],
                    }],
                },
            }}
        if stage_id == "topic_research":
            long_form = [
                _topic_candidate(index, "long", f"Planter reservoir check {index}")
                for index in range(6)
            ]
            micro = [
                _topic_candidate(index, "micro", f"Planter refill question {index}")
                for index in range(6)
            ]
            return {
                "topic_brief": {
                    "long_form_candidates": long_form,
                    "micro_headline_candidates": micro,
                },
                "source_candidates": [{
                    "id": "synthetic-planter-guide-v1",
                    "source": "synthetic-planter.md, line 1",
                    "related_candidates": [item["id"] for item in long_form + micro],
                }],
            }
        if stage_id == "fact_check":
            fact_pack = [
                _fixture_fact("long_form"),
                _fixture_fact("micro_headline"),
            ]
            return {
                "fact_pack": fact_pack,
                "high_risk_flags": [],
            }
        if stage_id == "outline":
            return {"outline": {
                "sections": [
                    {"heading": "Check the reservoir", "fact_indices": [0]},
                    {"heading": "Refill carefully", "fact_indices": [0]},
                ],
            }}
        if stage_id == "draft":
            return {"draft_copy": {
                "long_form": {
                    "title": "Planter reservoir check",
                    "body_markdown": (
                        "Planter reservoir check: the synthetic planter guide says to inspect "
                        "the visible water level before refilling. This example guide is the "
                        "source for this simple check. Look at the reservoir, compare the "
                        "visible level with the planter's own markings, and add water only "
                        "as the sample guide describes. The guide does not establish a "
                        "universal amount or schedule."
                    ),
                },
            }}
        if stage_id == "platform_adaptation":
            platform_plan = _content(request["inputs"]["platform_plan"])
            copy_kind = platform_plan["platforms"]["wechat"]["copy_kind"]
            return {"platform_copy": {
                "platform_versions": {
                    "wechat": {
                        "title": "Planter reservoir check",
                        "body": (
                            "Planter reservoir check: the synthetic sample guide recommends "
                            "checking the visible water level before refilling. Inspect the "
                            "reservoir and use the planter's own markings. This guide is only "
                            "a synthetic example and does not set a universal refill amount "
                            "or schedule."
                        ),
                        "tags": [],
                        "first_comment": "Synthetic operator review follows the manual record.",
                    },
                },
                "copy_kinds": {"wechat": copy_kind},
            }}
        if stage_id == "copy_review":
            return {"reviewed_copy": {
                "status": "passed",
                "blocked_issues": [],
                "grounding_reviews": [
                    {
                        "surface": "draft",
                        "slot_reviews": {
                            "long_form": {
                                "policy_status": "no_policy_claims",
                                "policy_fact_indices": [],
                                "narrative_status": "no_personal_story",
                                "narrative_evidence_quotes": [],
                            },
                        },
                    },
                    {
                        "surface": "wechat",
                        "policy_status": "no_policy_claims",
                        "narrative_status": "no_personal_story",
                    },
                ],
            }}
        raise ValueError(f"Unexpected synthetic fixture stage: {stage_id}")


def _topic_candidate(index: int, group: str, topic: str) -> dict:
    keyword = f"sample {group} {index}"
    return {
        "id": f"{group}-{index}",
        "title": keyword,
        "topic": topic,
        "entry_angle": f"A synthetic guide to {topic.lower()}",
        "content_role": f"{group} role {index}",
        "search_keywords": [keyword, f"guide {group} {index}"],
        "primary_keyword": keyword,
    }


def _fixture_fact(topic_slot: str) -> dict:
    return {
        "claim": "The supplied synthetic guide instructs readers to inspect the reservoir before refilling.",
        "conclusion": "This instruction appears in the supplied synthetic guide; it is not an independently verified recommendation.",
        "source": "synthetic-planter.md, line 1",
        "publication_date": "not supplied",
        "applicable_subject": "synthetic guide readers",
        "applicable_time": "not specified",
        "limitations": "Synthetic fixture only; does not establish a universal refill amount or schedule.",
        "topic_slot": topic_slot,
        "document_number": "none",
        "article_clause": "none",
        "effective_date": "none",
        "validity_status": "未核实",
        "superseded_by": "none",
        "quantitative_threshold": "none",
        "source_kind": "data",
        "verification_basis": "provided_material",
        "source_quote": "Check the planter's reservoir level before adding water.",
    }


def _content(artifact: dict) -> dict:
    return artifact.get("content", artifact)


def run_synthetic_content_pipeline(
    state_root: Path, *, compose_project_id: int | None = None
) -> dict:
    """Run one offline synthetic task through manual handoff and GEO sync."""
    state_root.mkdir(parents=True, exist_ok=True)
    config = load_project_config(ROOT / "backend", workflow_variant="community")
    formal_workflow = compile_workflow_snapshot(
        ROOT / "workflow" / "COMMUNITY_CONTENT_WORKFLOW.md",
        config["workflow"]["section_map"],
    )
    runtime = build_workflow_runtime(config, formal_workflow)
    authority = ActorAuthority(b"synthetic-upstream-pipeline-authority")
    store = StateStore(state_root / "upstream-state.db", actor_authority=authority)
    gateway = SyntheticFixtureGateway()
    try:
        executors = build_agent_executors(runtime, gateway)
        executors.update(build_auto_approval_executors(state_root))
        executors["manual_handoff"] = ManualHandoffExecutor()
        service = ControlService(
            store,
            runtime,
            executors,
            actor_authority=authority,
            user_actor_id="synthetic-operator",
        )
        task_view = service.create_task(
            title="Synthetic planter content workflow",
            user_request="Explain how to check the sample planter reservoir before refilling.",
            content_type="article",
            target_platforms=["wechat"],
            initial_inputs={
                "reference_document": {
                    "filename": "synthetic-planter.md",
                    "content": "Check the planter's reservoir level before adding water.",
                },
            },
            profile_id="general",
            set_current=False,
        )
        task_id = task_view["task"]["task_id"]
        run_result = service.run_task(task_id, max_steps=24)["run"]
        expected_calls = [
            "intake", "topic_research", "fact_check", "outline", "draft",
            "platform_adaptation", "copy_review",
        ]
        if run_result.get("status") != "waiting_human" or run_result.get("stage_id") != "prefill_gate":
            raise RuntimeError(f"Synthetic pipeline did not reach human delivery approval: {run_result!r}")
        if gateway.calls != expected_calls:
            raise RuntimeError(f"Synthetic fixture stages differ: {gateway.calls!r}")
        review = store.get_active_artifact(task_id, "reviewed_copy")
        if not isinstance(review, dict) or _content(review).get("status") != "passed":
            raise RuntimeError("Synthetic copy review did not pass")
        orchestrator = Orchestrator(store, executors)
        delivery_gate = orchestrator.step(task_id)
        if delivery_gate.get("status") != "waiting_human" or delivery_gate.get("stage_id") != "prefill_gate":
            raise RuntimeError("Human delivery approval gate did not open")
        delivered = service.decide_gate(
            task_id,
            delivery_gate["gate_instance"]["gate_instance_id"],
            decision="approve",
            evidence=["Synthetic copy reviewed before manual handoff."],
        )["approved_artifact"]
        if delivered["content"].get("reviews") != {"copy_artifact_id": review["artifact_id"]}:
            raise RuntimeError("Delivery package did not retain the reviewed-copy identity")

        handoff = orchestrator.step(task_id)
        if handoff.get("status") != "advanced" or handoff.get("stage_id") != "manual_handoff":
            raise RuntimeError(f"Manual handoff did not execute: {handoff!r}")
        handoff_artifact = store.get_active_artifact(task_id, "manual_handoff_package")
        if not isinstance(handoff_artifact, dict) or _content(handoff_artifact).get("platform_login_performed") is not False:
            raise RuntimeError("Manual handoff did not preserve its no-login contract")

        publish_gate = orchestrator.step(task_id)
        if publish_gate.get("status") != "waiting_human" or publish_gate.get("stage_id") != "manual_publish_gate":
            raise RuntimeError("Manual publication record gate did not open")
        service.decide_gate(
            task_id,
            publish_gate["gate_instance"]["gate_instance_id"],
            decision="confirm_manual_action",
            evidence=["Synthetic publication record only; no external post was made."],
            approved_content={
                "published_works": {
                    "wechat": {
                        "work_url": "https://example.org/synthetic/planter-1",
                        "work_id": "synthetic-planter-1",
                        "published_at": "2026-12-16T10:00:00+08:00",
                    },
                },
            },
        )
        self_review_gate = orchestrator.step(task_id)
        if self_review_gate.get("status") != "waiting_human" or self_review_gate.get("stage_id") != "self_review_gate":
            raise RuntimeError("Manual self-review gate did not open")
        service.decide_gate(
            task_id,
            self_review_gate["gate_instance"]["gate_instance_id"],
            decision="approve",
            evidence=["Synthetic operator attestation; not a real publication."],
            approved_content={
                "platform_results": {"wechat": {"status": "posted_manually"}},
            },
        )
        if store.get_task(task_id)["current_stage"] != "data_review":
            raise RuntimeError("Task did not advance after synthetic self-review")
        final_view = {
            "task": store.get_task(task_id),
            "active_artifacts": store.list_artifacts(task_id),
        }
        event = build_geo_sync_event(
            final_view,
            project_id=compose_project_id or 1,
            source_execution_mode="test_fixture",
            generated_at="2026-12-16T10:05:00+08:00",
            daily_root=state_root / "daily",
        )
        source_keys = {record["source_key"] for record in event["records"]}
        if not {"publish:wechat", "action:self_review:wechat"}.issubset(source_keys):
            raise RuntimeError("Synthetic GEO event is missing publication or self-review")

        if compose_project_id is not None:
            remote = f"/api/projects/{compose_project_id}"
            with GeoClient("http://127.0.0.1:8013", os.environ["TAX_AGENTS_GEO_INTERNAL_TOKEN"]) as client:
                binding = client.request(
                    "PUT", f"{remote}/integrations/content/bindings/{task_id}",
                    body=b'{"source_system":"content-workbench"}',
                    content_type="application/json",
                )
                if binding.status_code not in {200, 201}:
                    raise RuntimeError(f"GEO binding failed: {binding.status_code}")
                outbox = GeoSyncOutbox(
                    state_root / "upstream-state.db",
                    default_source_execution_mode="test_fixture",
                )
                try:
                    outbox.bind_task(task_id, compose_project_id)
                    queued = outbox.enqueue_task_view(final_view)
                    delivery_result = GeoSyncDispatcher(
                        outbox, client, owner="compose-fixture"
                    ).dispatch_message(queued["message_id"])
                    if delivery_result["status"] != "delivered":
                        raise RuntimeError("Synthetic GEO event was not delivered")
                finally:
                    outbox.close()
                response = client.request("GET", f"{remote}/records")
                if response.status_code != 200:
                    raise RuntimeError("Synthetic GEO records could not be read back")
                imported = {
                    item["metadata"].get("source_key"): item
                    for item in json.loads(response.body)
                    if item["metadata"].get("source_task_id") == task_id
                }
                for key in ("publish:wechat", "action:self_review:wechat"):
                    if imported[key]["execution_mode"] != "test_fixture":
                        raise RuntimeError("Synthetic GEO records lost their fixture marker")

        if len(store.list_gate_instances(task_id, "open")) != 0:
            raise RuntimeError("Expected only the human delivery approval gate")
        return {
            "task_id": task_id,
            "stage_id": "data_review",
            "agent_stages": expected_calls,
            "fixture_gateway_calls": list(gateway.calls),
            "review_status": _content(review)["status"],
            "human_gates_completed": [
                "prefill_gate", "manual_publish_gate", "self_review_gate",
            ],
            "geo_source_keys": sorted(source_keys),
            "compose_geo_imported": compose_project_id is not None,
        }
    finally:
        store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path)
    parser.add_argument("--compose-project-id", type=int, help="Deliver to the isolated Compose fixture's GEO API from within control")
    args = parser.parse_args()
    if args.compose_project_id is not None and (
        os.environ.get("TAX_AGENTS_GEO_SYNC_EXECUTION_MODE") != "test_fixture"
        or os.environ.get("TAX_AGENTS_MODEL_NAME") != "fixture-unused"
    ):
        parser.error("Delivery is only enabled inside the synthetic Compose fixture")
    state_root = args.state_root or Path(tempfile.mkdtemp(prefix="geo-community-flow-"))
    state_root.mkdir(parents=True, exist_ok=True)

    upstream = run_synthetic_content_pipeline(
        state_root / "upstream-pipeline",
        compose_project_id=args.compose_project_id,
    )
    print(
        "PASS: synthetic fixture gateway ran intake -> topic -> fact check -> outline -> "
        f"draft -> platform adaptation -> copy review; stopped at {upstream['stage_id']}"
    )
    print("INFO: all seven model stages used offline synthetic fixtures; no model service was called")
    print("PASS: same task passed content QA, manual handoff, publication/self-review records, and GEO sync")
    if upstream["compose_geo_imported"]:
        print("PASS: Compose GEO API imported the same task's synthetic publication and self-review")
    print(f"Synthetic workflow task: {upstream['task_id']}")
    print(f"State and synthetic artifacts: {state_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
