"""The P3-04 command boundary must fail before credential or model access."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from benchmarks.import_retrieval_queries import import_review
from benchmarks.render_retrieval_review_packet import render
from benchmarks.run_retrieval_agent import _spent, run
from benchmarks.run_retrieval_experiment import (
    REVISIONS,
    _refresh_pending_review_template,
    _verify_repository_revisions,
    agent_report,
    verify_manifest_lock,
)
from patchloop.evaluation.retrieval_lock import (
    verify_agent_budget_revision,
    verify_gold_review,
    verify_holdout_overlap,
    verify_offline_development,
    verify_offline_holdout,
    verify_query_provenance,
)


def test_agent_budget_revision_preserves_offline_source_and_other_settings(tmp_path, monkeypatch):
    from patchloop.evaluation import retrieval_lock

    allowed = tmp_path / "src/patchloop/evaluation/retrieval_agent.py"
    offline = tmp_path / "src/patchloop/intelligence/search.py"
    for path in (allowed, offline):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original source\n")
    paths = sorted((allowed, offline))
    monkeypatch.setattr(retrieval_lock, "_source_paths", lambda _root: paths)
    original_sha = retrieval_lock.source_digest(tmp_path)
    private = tmp_path / "private"
    archive = private / "archive"
    archived_source = archive / "source-v1" / allowed.relative_to(tmp_path)
    archived_source.parent.mkdir(parents=True)
    archived_source.write_bytes(allowed.read_bytes())
    inventory_path = archive / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "source_sha256": original_sha,
                "files": {
                    p.relative_to(tmp_path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in paths
                },
            }
        )
    )
    manifest = {"source_sha256": original_sha}
    manifest_path = tmp_path / "benchmarks/retrieval_experiment/manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps(manifest))
    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    baseline = {
        "source_sha256": original_sha,
        "manifest_sha256": manifest_sha,
        "task_budget": {"max_context_tokens": 24000, "max_input_tokens": 250000, "max_steps": 16},
        "provider": {"model": "locked-model"},
        "limits_usd": {"total": 100},
    }
    preflight_path = archive / "preflight.json"
    preflight_path.write_text(json.dumps(baseline))
    allowed.write_text("budget parameter support\n")
    record = {
        "protocol": "patchloop.retrieval-agent-budget-revision.v1",
        "revision_id": "budget-v2",
        "created_at": "2026-09-28",
        "reason": "development context budget failures",
        "baseline_source_sha256": original_sha,
        "baseline_manifest_sha256": manifest_sha,
        "source_sha256": retrieval_lock.source_digest(tmp_path),
        "baseline_inventory_path": "archive/inventory.json",
        "baseline_inventory_sha256": hashlib.sha256(inventory_path.read_bytes()).hexdigest(),
        "baseline_preflight_path": "archive/preflight.json",
        "baseline_preflight_sha256": hashlib.sha256(preflight_path.read_bytes()).hexdigest(),
        "task_budget": {
            **baseline["task_budget"],
            "max_context_tokens": 64000,
            "max_input_tokens": 1100000,
        },
        "provider": baseline["provider"],
        "limits_usd": baseline["limits_usd"],
    }
    record_path = private / "agent-budget-revision.json"
    record_path.write_text(json.dumps(record))
    assert verify_agent_budget_revision(tmp_path, private, manifest) == record
    offline.write_text("ranking changed\n")
    record["source_sha256"] = retrieval_lock.source_digest(tmp_path)
    record_path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="changed offline code"):
        verify_agent_budget_revision(tmp_path, private, manifest)
    offline.write_text("original source\n")
    record["source_sha256"] = retrieval_lock.source_digest(tmp_path)
    record["task_budget"]["max_steps"] = 32
    record_path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="frozen setting"):
        verify_agent_budget_revision(tmp_path, private, manifest)
    record["task_budget"]["max_steps"] = 16
    record_path.write_text(json.dumps(record))
    archived_source.write_text("different original source\n")
    with pytest.raises(ValueError, match="archived source"):
        verify_agent_budget_revision(tmp_path, private, manifest)


def test_review_packet_preserves_backticks_multiline_source_and_ambiguity_meaning(tmp_path):
    public = tmp_path / "benchmarks" / "retrieval_experiment"
    private = tmp_path / ".patchloop" / "retrieval_experiment"
    public.mkdir(parents=True)
    (private / "gold").mkdir(parents=True)
    original = "    ``timeout`` is not total download time;\n    literal ``` stays unchanged"
    tasks = [
        {
            "id": f"task-{i}",
            "repository_id": "fixture",
            "revision": "fixed",
            "split": "development",
            "category": "no_result_or_ambiguity",
            "language": "en",
            "family_id": f"family-{i}",
            "prompt": "Locate both",
            "queries": ["lookup"],
        }
        for i in range(78)
    ]
    gold = [
        {
            "id": row["id"],
            "expected_behavior": "ambiguous",
            "review_record": "pending",
            "required_evidence_groups": [
                {
                    "alternatives": [
                        {
                            "path": "source.rst",
                            "start_line": 1,
                            "end_line": 2,
                            "content_sha256": "fixture",
                            "text": original,
                        }
                    ]
                }
            ],
        }
        for row in tasks
    ]
    for name, data in (("offline_tasks.json", tasks), ("agent_tasks.json", [])):
        (public / name).write_text(json.dumps(data), encoding="utf-8")
    for name, data in (("offline_gold.json", gold), ("agent_gold.json", [])):
        (private / "gold" / name).write_text(json.dumps(data), encoding="utf-8")
    packet = render(tmp_path).read_text(encoding="utf-8")
    assert f"````text\n{original}\n````" in packet
    assert "''timeout''" not in packet
    assert "不是题意仍未确定" in packet


@pytest.mark.parametrize(
    ("approved", "billing_evidence", "message"),
    [
        (False, "verified invoice", "batch authorization"),
        (True, "", "billing evidence"),
    ],
)
def test_agent_runner_rejects_missing_gate_before_credentials(
    tmp_path, monkeypatch, approved, billing_evidence, message
):
    private = tmp_path / ".patchloop" / "retrieval_experiment"
    private.mkdir(parents=True)
    preflight = {"source_sha256": "fixed", "manifest_sha256": "manifest", "schedule": {}}
    (private / "agent-preflight.json").write_text(
        json.dumps(preflight),
        encoding="utf-8",
    )
    (private / "protocol-lock.json").write_text(
        json.dumps({key: preflight[key] for key in ("source_sha256", "manifest_sha256")}),
        encoding="utf-8",
    )
    (private / "schedule.json").write_text("{}", encoding="utf-8")
    authorization = tmp_path / "authorization.json"
    authorization.write_text(
        json.dumps(
            {
                "experiment": "P3-04",
                "approved": approved,
                "manifest_sha256": "manifest",
                "source_sha256": "fixed",
                "limit_usd": 100,
                "authorized_by": "fixture",
                "authorized_at": "fixture",
                "billing_evidence": billing_evidence,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("benchmarks.run_retrieval_agent.source_digest", lambda _root: "fixed")

    def forbidden_credentials(*_args, **_kwargs):
        raise AssertionError("credential resolution reached before authorization")

    monkeypatch.setattr(
        "benchmarks.run_retrieval_agent.CredentialResolver.resolve", forbidden_credentials
    )
    with pytest.raises(ValueError, match=message):
        run(
            tmp_path,
            stage="development",
            authorization_path=authorization,
            profile_id="local-openai",
            model="gpt-5.6-luna",
            per_trial_cap_usd=1.5,
            stage_cap_usd=27,
            total_cap_usd=100,
        )


def test_agent_report_marks_partial_batch_without_scoring(tmp_path):
    (tmp_path / "configuration.json").write_text(
        json.dumps(
            {
                "stage": "development",
                "schedule": [{"arms": ["A", "B"]}, {"arms": ["A", "B"]}],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "results.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "agent-1",
                    "repeat": 1,
                    "arm": "A",
                    "usage_known": True,
                    "cost_usd": 0.2,
                }
            ]
        ),
        encoding="utf-8",
    )
    path = agent_report(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["batch_status"] == "incomplete"
    assert payload["expected_attempts"] == 4
    assert payload["completed_attempts"] == 1
    assert payload["known_cost_usd"] == 0.2
    assert payload["scoring_status"] == "pending blinded Agent review"


def test_manifest_requires_exact_protocol_revisions():
    manifest = {
        "repositories": [
            {"repository_id": name, "revision": revision} for name, revision in REVISIONS.items()
        ]
    }
    _verify_repository_revisions(manifest)
    duplicate = {"repositories": [*manifest["repositories"], manifest["repositories"][0]]}
    with pytest.raises(ValueError, match="repository revisions"):
        _verify_repository_revisions(duplicate)
    manifest["repositories"][0]["revision"] = "new-head"
    with pytest.raises(ValueError, match="repository revisions"):
        _verify_repository_revisions(manifest)


def test_development_lock_does_not_open_holdout_gold(tmp_path, monkeypatch):
    public = tmp_path / "benchmarks" / "retrieval_experiment"
    private = tmp_path / "private"
    public.mkdir(parents=True)
    (private / "gold").mkdir(parents=True)
    files = {
        "offline_tasks": public / "offline_tasks.json",
        "agent_tasks": public / "agent_tasks.json",
        "offline_gold_development": private / "gold" / "offline_gold_development.json",
        "agent_gold_development": private / "gold" / "agent_gold_development.json",
    }
    for path in files.values():
        path.write_text("[]", encoding="utf-8")
    hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()}
    hashes.update(offline_gold="holdout-sealed", agent_gold="holdout-sealed")
    (public / "manifest.json").write_text(
        json.dumps(
            {
                "repositories": [
                    {"repository_id": name, "revision": revision}
                    for name, revision in REVISIONS.items()
                ],
                "artifact_sha256": hashes,
                "source_sha256": "fixed",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("benchmarks.run_retrieval_experiment.source_digest", lambda _root: "fixed")
    verify_manifest_lock(tmp_path, private, development_only=True)
    with pytest.raises(FileNotFoundError):
        verify_manifest_lock(tmp_path, private)


def test_unknown_usage_ledger_blocks_resume(tmp_path):
    ledger = tmp_path / "evaluation-budget.json"
    ledger.write_text(
        json.dumps(
            {
                "limit_usd": "100",
                "entries": {
                    "development:agent-1:1:A": {
                        "state": "unknown",
                        "cap_usd": "1.5",
                        "cost_usd": "0",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown usage"):
        _spent(ledger)


def test_holdout_overlap_requires_matching_independent_record(tmp_path):
    source_path = tmp_path / "legacy-metadata.json"
    source_path.write_text("[]", encoding="utf-8")
    path = tmp_path / "overlap-review.json"
    record = {
        "status": "pending",
        "reviewer": "",
        "checked_at": "",
        "manifest_sha256": "manifest",
        "offline_tasks_sha256": "offline",
        "agent_tasks_sha256": "agent",
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="overlap check"):
        verify_holdout_overlap(tmp_path, "manifest", "offline", "agent")
    record.update(
        status="agent_checked_no_overlap",
        reviewer="agent:overlap",
        reviewer_session="fresh-overlap",
        checked_at="2026-09-27",
        scope="id_and_repository_metadata_only",
        conflicts=[],
        source_holdout_metadata_path=str(source_path),
        source_holdout_metadata_sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
    )
    path.write_text(json.dumps(record), encoding="utf-8")
    assert verify_holdout_overlap(tmp_path, "manifest", "offline", "agent") == record
    with pytest.raises(ValueError, match="overlap check"):
        verify_holdout_overlap(tmp_path, "changed", "offline", "agent")


def test_query_provenance_requires_matching_blind_rewrite(tmp_path):
    packet_path = tmp_path / "p3-04-stage1-blind-query-review.zip"
    packet_path.write_bytes(b"blind packet fixture")
    tasks_path = tmp_path / "offline_tasks.json"
    rows = [
        {"id": f"task-{number}", "prompt": f"prompt {number}", "queries": [f"query {number}"]}
        for number in range(60)
    ]
    tasks_path.write_text(json.dumps(rows), encoding="utf-8")
    tasks_hash = hashlib.sha256(tasks_path.read_bytes()).hexdigest()
    reviewed_path = tmp_path / "query-rewrite-reviewed.json"
    reviewed = [
        {
            **row,
            "reviewer": "agent:reviewer",
            "reviewed_at": "2026-09-27",
            "prompt_sha256": hashlib.sha256(row["prompt"].encode()).hexdigest(),
        }
        for row in rows
    ]
    reviewed_path.write_text(json.dumps(reviewed), encoding="utf-8")
    reviewed_hash = hashlib.sha256(reviewed_path.read_bytes()).hexdigest()
    (tmp_path / "query-import.json").write_text(
        json.dumps(
            {
                "protocol": "patchloop.retrieval-blind-query-import.v1",
                "source_tasks_sha256": "old-tasks",
                "offline_tasks_sha256": tasks_hash,
                "reviewed_packet_sha256": reviewed_hash,
                "task_count": 60,
            }
        ),
        encoding="utf-8",
    )
    path = tmp_path / "query-provenance.json"
    record = {
        "status": "pending",
        "reviewer": "",
        "reviewed_at": "",
        "manifest_sha256": "manifest",
        "offline_tasks_sha256": tasks_hash,
        "reviewed_packet_sha256": reviewed_hash,
        "source_tasks_sha256": "old-tasks",
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="query provenance"):
        verify_query_provenance(tmp_path, "manifest", tasks_hash, tasks_path)
    record.update(
        status="agent_blind_rewritten",
        reviewer="agent:reviewer",
        reviewer_session="fresh-query",
        isolation="fresh_context_packet_only",
        input_packet_sha256=hashlib.sha256(packet_path.read_bytes()).hexdigest(),
        access_audit="self_reported",
        reviewed_at="2026-09-27",
    )
    path.write_text(json.dumps(record), encoding="utf-8")
    assert verify_query_provenance(tmp_path, "manifest", tasks_hash, tasks_path) == record
    with pytest.raises(ValueError, match="query provenance"):
        verify_query_provenance(tmp_path, "manifest", "changed", tasks_path)
    reviewed[0]["reviewer"] = "agent:revision-reviewer"
    reviewed_path.write_text(json.dumps(reviewed), encoding="utf-8")
    imported = json.loads((tmp_path / "query-import.json").read_text())
    imported["reviewed_packet_sha256"] = hashlib.sha256(reviewed_path.read_bytes()).hexdigest()
    (tmp_path / "query-import.json").write_text(json.dumps(imported))
    record["reviewed_packet_sha256"] = imported["reviewed_packet_sha256"]
    batches = []
    for label, items in (("original", reviewed[1:]), ("revision", reviewed[:1])):
        source_path = tmp_path / f"{label}-review.json"
        source_path.write_text(json.dumps(items))
        batches.append(
            {
                "task_ids": [item["id"] for item in items],
                "reviewer": items[0]["reviewer"],
                "reviewer_session": f"session-{label}",
                "isolation": "fresh_context_packet_only",
                "access_audit": "self_reported",
                "input_packet_path": packet_path.name,
                "input_packet_sha256": hashlib.sha256(packet_path.read_bytes()).hexdigest(),
                "reviewed_packet_path": source_path.name,
                "reviewed_packet_sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
            }
        )
    record["review_batches"] = batches
    path.write_text(json.dumps(record))
    assert verify_query_provenance(tmp_path, "manifest", tasks_hash, tasks_path) == record
    batches[1]["task_ids"].append("task-1")
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="batch rows differ"):
        verify_query_provenance(tmp_path, "manifest", tasks_hash, tasks_path)
    batches[1]["task_ids"].pop()
    path.write_text(json.dumps(record))
    (tmp_path / "revision-review.json").write_text("[]")
    with pytest.raises(ValueError, match="batch evidence is stale"):
        verify_query_provenance(tmp_path, "manifest", tasks_hash, tasks_path)
    (tmp_path / "revision-review.json").write_text(json.dumps(reviewed[:1]))
    reviewed[0]["queries"] = ["a different query"]
    reviewed_path.write_text(json.dumps(reviewed), encoding="utf-8")
    with pytest.raises(ValueError, match="query provenance"):
        verify_query_provenance(tmp_path, "manifest", tasks_hash, tasks_path)


def test_gold_review_requires_78_resolved_agent_verdicts_and_current_hashes(tmp_path):
    paths = [
        tmp_path / name
        for name in (
            "offline_tasks.json",
            "agent_tasks.json",
            "offline_gold.json",
            "agent_gold.json",
        )
    ]
    paths[0].write_text(json.dumps([{"id": f"offline-{i}"} for i in range(60)]))
    paths[1].write_text(json.dumps([{"id": f"agent-{i}"} for i in range(18)]))
    paths[2].write_text("[]")
    paths[3].write_text("[]")
    items = [
        {
            "id": f"{kind}-{i}",
            "verdict": "accepted",
            "reviewer": "agent:judge",
            "reviewer_session": "fresh-gold",
            "reviewed_at": "2026-09-27",
            "evidence_checked": True,
            "task_checked": True,
            "rubric_checked": True,
            "notes": "Checked frozen source and rubric.",
        }
        for kind, count in (("offline", 60), ("agent", 18))
        for i in range(count)
    ]
    record = {
        "protocol": "patchloop.retrieval-agent-gold-review.v1",
        "status": "agent_reviewed",
        "items": items,
        "manifest_sha256": "manifest",
        **{
            key: hashlib.sha256(path.read_bytes()).hexdigest()
            for key, path in zip(
                (
                    "offline_tasks_sha256",
                    "agent_tasks_sha256",
                    "offline_gold_sha256",
                    "agent_gold_sha256",
                ),
                paths,
                strict=True,
            )
        },
    }
    packet = tmp_path / "review-packet.md"
    packet.write_text("source packet", encoding="utf-8")
    record["review_packet_sha256"] = hashlib.sha256(packet.read_bytes()).hexdigest()
    bindings = {key: value for key, value in record.items() if key.endswith("_sha256")}
    record["source_reviews"] = []
    for index, repository_id in enumerate(("patchloop", "requests", "django")):
        source_path = tmp_path / f"gold-review-{repository_id}.json"
        source_path.write_text(
            json.dumps(
                {
                    "repository_id": repository_id,
                    "input_sha256": bindings,
                    "access_audit": "self_reported",
                    "reviewer": "agent:judge",
                    "reviewer_session": "fresh-gold",
                    "reviewed_at": "2026-09-27",
                    "items": [
                        {
                            key: value
                            for key, value in item.items()
                            if key not in {"reviewer", "reviewer_session", "reviewed_at"}
                        }
                        for item in items[index * 26 : (index + 1) * 26]
                    ],
                }
            ),
            encoding="utf-8",
        )
        record["source_reviews"].append(
            {
                "repository_id": repository_id,
                "sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
            }
        )
    review_path = tmp_path / "gold-review.json"
    review_path.write_text(json.dumps(record))
    assert verify_gold_review(tmp_path, "manifest", *paths) == record
    items[0]["verdict"] = "uncertain"
    review_path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="Agent gold review"):
        verify_gold_review(tmp_path, "manifest", *paths)
    items[0]["verdict"] = "accepted"
    review_path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="Agent gold review"):
        verify_gold_review(tmp_path, "changed", *paths)
    items[0]["notes"] = "Changed by the maintainer after review."
    review_path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="differs from independent"):
        verify_gold_review(tmp_path, "manifest", *paths)


def test_real_agent_requires_complete_locked_offline_holdout(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    with pytest.raises(ValueError, match="offline holdout run"):
        verify_offline_holdout(tmp_path, "manifest", "source", "tasks", "gold")
    path = runs / "offline-holdout-fixture.json"
    run = {
        "split": "holdout",
        "manifest_sha256": "manifest",
        "source_sha256": "source",
        "tasks_sha256": "tasks",
        "gold_sha256": "gold",
        "results": [],
    }
    path.write_text(json.dumps(run), encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete"):
        verify_offline_holdout(tmp_path, "manifest", "source", "tasks", "gold")
    run["results"] = [
        {"task_id": f"task-{number}", "arm": arm, "query_mode": mode}
        for number in range(24)
        for arm, mode in (("A", "controlled"), ("B", "controlled"), ("B", "raw"))
    ]
    path.write_text(json.dumps(run), encoding="utf-8")
    report = runs / "offline-holdout-fixture-report.json"
    report.write_text(
        json.dumps(
            {
                "split": "holdout",
                "review_status": "agent_reviewed_holdout",
                "source_run": str(path),
            }
        ),
        encoding="utf-8",
    )
    assert verify_offline_holdout(tmp_path, "manifest", "source", "tasks", "gold") == report
    with pytest.raises(ValueError, match="offline holdout run"):
        verify_offline_holdout(tmp_path, "wrong", "source", "tasks", "gold")


def test_offline_holdout_requires_locked_development_report(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    path = runs / "offline-development-fixture.json"
    run = {
        "split": "development",
        "manifest_sha256": "manifest",
        "source_sha256": "source",
        "tasks_sha256": "tasks",
        "gold_sha256": "gold",
        "results": [
            {"task_id": f"task-{number}", "arm": arm, "query_mode": mode}
            for number in range(36)
            for arm, mode in (("A", "controlled"), ("B", "controlled"), ("B", "raw"))
        ],
    }
    path.write_text(json.dumps(run), encoding="utf-8")
    with pytest.raises(ValueError, match="development report"):
        verify_offline_development(tmp_path, "manifest", "source", "tasks", "gold")
    report = runs / "offline-development-fixture-report.json"
    report.write_text(
        json.dumps(
            {
                "split": "development",
                "review_status": "development_diagnostic",
                "source_run": str(path),
            }
        ),
        encoding="utf-8",
    )
    assert verify_offline_development(tmp_path, "manifest", "source", "tasks", "gold") == report


def test_pending_review_template_refresh_preserves_completed_review(tmp_path):
    path = tmp_path / "review.json"
    _refresh_pending_review_template(path, {"status": "pending", "hash": "old"})
    _refresh_pending_review_template(path, {"status": "pending", "hash": "new"})
    assert json.loads(path.read_text(encoding="utf-8"))["hash"] == "new"
    path.write_text(json.dumps({"status": "reviewed", "hash": "signed"}), encoding="utf-8")
    _refresh_pending_review_template(path, {"status": "pending", "hash": "new"})
    assert json.loads(path.read_text(encoding="utf-8"))["hash"] == "signed"


def test_blind_query_import_matches_prompts_and_records_source(tmp_path):
    public = tmp_path / "benchmarks" / "retrieval_experiment"
    private = tmp_path / ".patchloop" / "retrieval_experiment"
    public.mkdir(parents=True)
    private.mkdir(parents=True)
    packet_path = private / "p3-04-stage1-blind-query-review.zip"
    packet_path.write_bytes(b"blind packet fixture")
    tasks = [
        {
            "id": f"task-{number}",
            "repository_id": "patchloop",
            "revision": "fixed",
            "family_id": f"family-{number}",
            "split": "development",
            "category": "exact_symbol",
            "language": "en",
            "prompt": f"Locate item {number}",
            "queries": ["draft"],
        }
        for number in range(60)
    ]
    task_path = public / "offline_tasks.json"
    task_path.write_text(json.dumps(tasks), encoding="utf-8")
    reviewed = [
        {
            "id": task["id"],
            "queries": [f"independent {number}"],
            "reviewer": "agent:reviewer",
            "reviewed_at": "2026-09-27",
            "prompt_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(),
        }
        for number, task in enumerate(tasks)
    ]
    reviewed_path = private / "query-rewrite-reviewed.json"
    reviewed_path.write_text(json.dumps(reviewed), encoding="utf-8")
    reviewed[0]["prompt_sha256"] = "wrong"
    reviewed_path.write_text(json.dumps(reviewed), encoding="utf-8")
    with pytest.raises(ValueError, match="prompt changed"):
        import_review(tmp_path, reviewed_path)
    reviewed[0]["prompt_sha256"] = hashlib.sha256(tasks[0]["prompt"].encode()).hexdigest()
    reviewed_path.write_text(json.dumps(reviewed), encoding="utf-8")
    evidence_path = import_review(tmp_path, reviewed_path)
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["changed_query_lists"] == 60
    assert (
        evidence["reviewed_packet_sha256"] == hashlib.sha256(reviewed_path.read_bytes()).hexdigest()
    )
    assert json.loads(task_path.read_text(encoding="utf-8"))[0]["queries"] == ["independent 0"]
    provenance = {
        "status": "agent_blind_rewritten",
        "reviewer": "agent:reviewer",
        "reviewer_session": "fresh-query",
        "isolation": "fresh_context_packet_only",
        "input_packet_sha256": hashlib.sha256(packet_path.read_bytes()).hexdigest(),
        "access_audit": "self_reported",
        "reviewed_at": "2026-09-27",
        "manifest_sha256": "manifest",
        "offline_tasks_sha256": evidence["offline_tasks_sha256"],
        "reviewed_packet_sha256": evidence["reviewed_packet_sha256"],
        "source_tasks_sha256": evidence["source_tasks_sha256"],
    }
    (private / "query-provenance.json").write_text(json.dumps(provenance), encoding="utf-8")
    assert (
        verify_query_provenance(private, "manifest", evidence["offline_tasks_sha256"], task_path)
        == provenance
    )
    with pytest.raises(FileExistsError, match="already been recorded"):
        import_review(tmp_path, reviewed_path)
    replacement = import_review(tmp_path, reviewed_path, replace_prior_review=True)
    receipt = json.loads(replacement.read_text())
    previous = receipt["previous_import"]
    assert hashlib.sha256(Path(previous["path"]).read_bytes()).hexdigest() == previous["sha256"]
    runs = private / "runs"
    runs.mkdir()
    (runs / "offline-holdout-fixture.json").write_text("{}")
    with pytest.raises(ValueError, match="after holdout"):
        import_review(tmp_path, reviewed_path, replace_prior_review=True)


def test_compression_diagnostics_counts_failed_attempt_not_unsent_intent(tmp_path):
    import sqlite3

    from benchmarks.run_retrieval_improvement_agent import compression_diagnostics
    from patchloop.events import Event, EventLogger

    with sqlite3.connect(tmp_path / "state.sqlite") as conn:
        conn.execute(
            "CREATE TABLE provider_requests (id TEXT, compression_part TEXT, purpose TEXT)"
        )
        conn.executemany(
            "INSERT INTO provider_requests VALUES (?, ?, ?)",
            [
                ("failed", "repair", "epoch_compression"),
                ("prepared", "repair", "epoch_compression"),
            ],
        )
    trace = tmp_path / "trace.jsonl"
    EventLogger(trace).emit(
        Event(type="provider.attempt.started", task_id="fixture", data={"request_id": "failed"})
    )
    result = compression_diagnostics(trace)
    assert result["repair"] == 1
    assert result["repair_prepared"] == 2
    assert result["repair_attempted"] == 1
    assert result["repair_published"] == 0
    assert result["repair_committed"] == 0
    assert result["repair_without_committed_usage"] == 1


@pytest.mark.parametrize("stage", ["E1a", "E1b"])
def test_v2_offline_check_freezes_scope_and_parent(tmp_path, monkeypatch, stage):
    from benchmarks import run_retrieval_improvement_agent as runner
    from patchloop.domain import TaskBudget
    from patchloop.evaluation.retrieval_cny import CNY_RATES
    from patchloop.evaluation.retrieval_improvement import draft_schedule
    from patchloop.providers.config import ProfileResolver

    root = Path(__file__).parents[2]
    binding = ProfileResolver().resolve("deepseek", config_path=root / "providers.toml")
    tasks = [
        {"id": f"agent-{repo}0{i}", "split": "development", "repository_id": repo}
        for repo in ("d", "p", "r")
        for i in (1, 2)
    ]
    public = tmp_path / "benchmarks/retrieval_experiment"
    public.mkdir(parents=True)
    (public / "agent_tasks.json").write_text(json.dumps(tasks))
    (public / "manifest.json").write_text(
        json.dumps(
            {
                "repositories": [
                    {"repository_id": r, "corpus_sha256": "frozen"} for r in ("d", "p", "r")
                ]
            }
        )
    )
    parent = tmp_path / "parent.json"
    parent.write_text(
        json.dumps(
            {
                "limit_cny": "25",
                "entries": {
                    "v1": {"state": "settled", "cost_cny": "0.49045772", "cap_cny": "2.75"}
                },
            }
        )
    )
    regression = tmp_path / "regression.xml"
    regression.write_text('<testsuites><testsuite tests="1" failures="0" errors="0"/></testsuites>')
    auth = dict(
        revision="retrieval-improvement-deepseek-cny-v2",
        stage=stage,
        authorization="not_granted",
        compression_policy="summary_repair_v1",
        currency="CNY",
        batch_cap_cny="25",
        per_trial_cap_cny="2.75",
        concurrency=1,
        rates_per_million=CNY_RATES,
        binding=binding.model_dump(mode="json"),
        budget=TaskBudget(
            max_steps=16,
            max_seconds=600,
            max_logical_tool_calls=40,
            max_context_tokens=64000,
            max_input_tokens=1100000,
            max_output_tokens=32000,
            max_tool_output_chars=16000,
            max_cost_usd=1.5,
        ).model_dump(mode="json"),
        protocol=runner.compression_protocol(),
        source_sha256="new-source",
        parent_ledger={
            "path": "parent.json",
            "sha256": hashlib.sha256(parent.read_bytes()).hexdigest(),
        },
        regression={
            "path": "regression.xml",
            "sha256": hashlib.sha256(regression.read_bytes()).hexdigest(),
        },
        input_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in public.iterdir()},
        trials=[t for t in draft_schedule(tasks)["schedule"] if t["stage"] == stage],
    )
    if stage == "E1b":
        prev = tmp_path / ".patchloop/retrieval-improvement-deepseek-cny-v2/E1a/summary.json"
        prev.parent.mkdir(parents=True)
        prev.write_text('{"stage_gate":true}')
        auth["E1a_summary_sha256"] = hashlib.sha256(prev.read_bytes()).hexdigest()
    monkeypatch.setattr(runner.ProfileResolver, "resolve", lambda *a, **kw: binding)
    monkeypatch.setattr(runner, "source_digest", lambda _: "new-source")
    monkeypatch.setattr(runner, "repository_tree_sha256", lambda _: "frozen")
    monkeypatch.setattr(runner.ProviderFactory, "create", lambda *a, **kw: pytest.fail("network"))
    runner.verify(tmp_path, auth, check_only=True)
    with pytest.raises(ValueError, match="authorization"):
        runner.verify(tmp_path, auth)
    auth["trials"].append(auth["trials"][0])
    with pytest.raises(ValueError, match="schedule"):
        runner.verify(tmp_path, auth, check_only=True)
    auth["trials"].pop()
    parent.write_text("{}")
    with pytest.raises(ValueError, match="parent ledger"):
        runner.verify(tmp_path, auth, check_only=True)
