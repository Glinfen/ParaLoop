"""P3-04 retrieval experiment entry point."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import platform
import random
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_corpus import EXCLUDED_PARTS, freeze_corpus, write_manifest
from patchloop.evaluation.retrieval_experiment import (
    OFFLINE_DISTRIBUTION,
    AgentGold,
    AgentTask,
    OfflineGold,
    OfflineResult,
    OfflineTask,
    load_snapshot,
    run_offline_task,
    summarize_offline_results,
    validate_task_sets,
    verify_gold,
)
from patchloop.evaluation.retrieval_lock import (
    source_digest,
    verify_agent_budget_revision,
    verify_gold_review,
    verify_holdout_overlap,
    verify_offline_development,
    verify_offline_holdout,
    verify_query_provenance,
)
from patchloop.intelligence.search import RepositorySearch
from patchloop.providers import ProfileResolver

REVISIONS = {
    "patchloop": "6cf045d0539e985816c66922b600c11e9fb6ef74",
    "requests": "0e322af87745eff34caffe4df68456ebc20d9068",
    "django": "bc833e8883db4a333a6485d91637b78c85e2b13b",
}


def _verify_repository_revisions(manifest: dict) -> None:
    records = manifest.get("repositories", [])
    actual = {record["repository_id"]: record["revision"] for record in records}
    if len(records) != len(REVISIONS) or actual != REVISIONS:
        raise ValueError("manifest repository revisions differ from the P3-04 protocol")


def _refresh_pending_review_template(path: Path, template: dict) -> None:
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("status") != "pending":
            return
    path.write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_development_gold(public: Path, output_root: Path, revisions: dict[str, str]) -> None:
    """Prepare a locked development slice without exposing holdout answers to its runner."""
    offline_tasks = TypeAdapter(list[OfflineTask]).validate_json(
        (public / "offline_tasks.json").read_text(encoding="utf-8")
    )
    agent_tasks = TypeAdapter(list[AgentTask]).validate_json(
        (public / "agent_tasks.json").read_text(encoding="utf-8")
    )
    gold_root = output_root / "gold"
    offline_raw = json.loads((gold_root / "offline_gold.json").read_text(encoding="utf-8"))
    agent_raw = json.loads((gold_root / "agent_gold.json").read_text(encoding="utf-8"))
    offline_gold = TypeAdapter(list[OfflineGold]).validate_python(offline_raw)
    agent_gold = TypeAdapter(list[AgentGold]).validate_python(agent_raw)
    validate_task_sets(offline_tasks, agent_tasks, offline_gold, agent_gold, revisions)
    for tasks, gold, name in (
        (offline_tasks, offline_raw, "offline_gold_development.json"),
        (agent_tasks, agent_raw, "agent_gold_development.json"),
    ):
        ids = {task.id for task in tasks if task.split == "development"}
        selected = [item for item in gold if item["id"] in ids]
        (gold_root / name).write_text(
            json.dumps(selected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def lock_manifest(project_root: Path, output_root: Path, *, refresh: bool = False) -> Path:
    """Lock task and gold identities separately from the frozen source revision."""
    public = project_root / "benchmarks" / "retrieval_experiment"
    manifest_path = public / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    _verify_repository_revisions(manifest)
    if refresh and list((output_root / "runs").glob("offline-holdout-*.json")):
        raise ValueError("cannot refresh manifest after offline holdout execution")
    _write_development_gold(
        public,
        output_root,
        {record["repository_id"]: record["revision"] for record in manifest["repositories"]},
    )
    files = {
        "offline_tasks": public / "offline_tasks.json",
        "agent_tasks": public / "agent_tasks.json",
        "offline_gold": output_root / "gold" / "offline_gold.json",
        "agent_gold": output_root / "gold" / "agent_gold.json",
        "offline_gold_development": output_root / "gold" / "offline_gold_development.json",
        "agent_gold_development": output_root / "gold" / "agent_gold_development.json",
    }
    locked = {
        "artifact_sha256": {
            name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()
        },
        "code_revision": subprocess.check_output(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"], text=True
        ).strip(),
        "source_sha256": source_digest(project_root),
        "seed": 304,
        "groups": {
            "A": ["list_files", "search_text", "read_file"],
            "B": ["list_files", "search_text", "read_file", "search_code"],
            "C": ["list_files", "search_text", "read_file", "search_code", "get_repo_map"],
        },
        "offline_distribution": OFFLINE_DISTRIBUTION,
        "corpus_exclusions": {
            "directory_parts": sorted(EXCLUDED_PARTS),
            "hidden_paths": True,
            "certificates_and_keys": True,
            "patchloop_benchmarks_and_nonpublic_documents": True,
        },
        "environment": {
            "python": sys.version.split()[0],
            "system": platform.system(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
        },
    }
    for name, value in locked.items():
        if name in manifest and manifest[name] != value and not refresh:
            raise ValueError(f"manifest lock drift: {name}; explicit --refresh-lock required")
    manifest.update(locked)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest_path


def verify_manifest_lock(
    project_root: Path,
    output_root: Path,
    *,
    development_only: bool = False,
    allow_agent_budget_revision: bool = False,
) -> dict:
    public = project_root / "benchmarks" / "retrieval_experiment"
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    _verify_repository_revisions(manifest)
    files = {
        "offline_tasks": public / "offline_tasks.json",
        "agent_tasks": public / "agent_tasks.json",
        "offline_gold": output_root / "gold" / "offline_gold.json",
        "agent_gold": output_root / "gold" / "agent_gold.json",
        "offline_gold_development": output_root / "gold" / "offline_gold_development.json",
        "agent_gold_development": output_root / "gold" / "agent_gold_development.json",
    }
    if set(manifest.get("artifact_sha256", {})) != set(files):
        raise ValueError("manifest task and gold hashes are not locked")
    checked = (
        files
        if not development_only
        else {
            name: path for name, path in files.items() if name not in {"offline_gold", "agent_gold"}
        }
    )
    for name, path in checked.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["artifact_sha256"][name]:
            raise ValueError(f"manifest artifact drift: {name}")
    if manifest.get("source_sha256") != source_digest(project_root):
        if not allow_agent_budget_revision:
            raise ValueError("manifest code version drift")
        verify_agent_budget_revision(project_root, output_root, manifest)
    return manifest


def prepare(project_root: Path, output_root: Path) -> None:
    source_root = output_root / "source"
    corpus_root = output_root / "corpora"
    records = []
    for repository_id, source, revision in (
        ("patchloop", project_root, REVISIONS["patchloop"]),
        ("requests", source_root / "requests", REVISIONS["requests"]),
        ("django", source_root / "django", REVISIONS["django"]),
    ):
        record = freeze_corpus(
            repository_id, source, corpus_root / repository_id, expected_revision=revision
        )
        records.append(record)
        print(
            f"{repository_id}: {record['file_count']} files, "
            f"{record['python_file_count']} Python files, {record['corpus_sha256']}"
        )
    write_manifest(records, project_root / "benchmarks" / "retrieval_experiment" / "manifest.json")


def offline(project_root: Path, output_root: Path, split: str) -> Path:
    public = project_root / "benchmarks" / "retrieval_experiment"
    development_only = split == "development"
    manifest = verify_manifest_lock(project_root, output_root, development_only=development_only)
    frozen_source_sha256 = manifest["source_sha256"]
    if manifest["protocol"] != "patchloop.retrieval-experiment.v1":
        raise ValueError("protocol mismatch")
    repositories = {record["repository_id"]: record for record in manifest["repositories"]}
    if set(repositories) != {"patchloop", "requests", "django"}:
        raise ValueError("repository set mismatch")
    corpus_root = output_root / "corpora"
    for repository_id, record in repositories.items():
        actual = repository_tree_sha256(corpus_root / repository_id)
        if actual != record["corpus_sha256"]:
            raise ValueError(f"corpus drift: {repository_id}")
    offline_path = public / "offline_tasks.json"
    agent_path = public / "agent_tasks.json"
    suffix = "_development" if development_only else ""
    gold_path = output_root / "gold" / f"offline_gold{suffix}.json"
    agent_gold_path = output_root / "gold" / f"agent_gold{suffix}.json"
    if gold_path.resolve().is_relative_to(corpus_root.resolve()):
        raise ValueError("gold must be outside the corpus")
    tasks = TypeAdapter(list[OfflineTask]).validate_json(offline_path.read_text(encoding="utf-8"))
    agent_tasks = TypeAdapter(list[AgentTask]).validate_json(agent_path.read_text(encoding="utf-8"))
    gold = TypeAdapter(list[OfflineGold]).validate_json(gold_path.read_text(encoding="utf-8"))
    agent_gold = TypeAdapter(list[AgentGold]).validate_json(
        agent_gold_path.read_text(encoding="utf-8")
    )
    validate_task_sets(
        tasks,
        agent_tasks,
        gold,
        agent_gold,
        {key: value["revision"] for key, value in repositories.items()},
        development_only=development_only,
    )
    if split == "holdout":
        verify_gold_review(
            output_root,
            hashlib.sha256((public / "manifest.json").read_bytes()).hexdigest(),
            offline_path,
            agent_path,
            output_root / "gold" / "offline_gold.json",
            output_root / "gold" / "agent_gold.json",
        )
        verify_offline_development(
            output_root,
            hashlib.sha256((public / "manifest.json").read_bytes()).hexdigest(),
            manifest["source_sha256"],
            hashlib.sha256(offline_path.read_bytes()).hexdigest(),
            manifest["artifact_sha256"]["offline_gold_development"],
        )
        verify_query_provenance(
            output_root,
            hashlib.sha256((public / "manifest.json").read_bytes()).hexdigest(),
            hashlib.sha256(offline_path.read_bytes()).hexdigest(),
            offline_path,
        )
        verify_holdout_overlap(
            output_root,
            hashlib.sha256((public / "manifest.json").read_bytes()).hexdigest(),
            hashlib.sha256(offline_path.read_bytes()).hexdigest(),
            hashlib.sha256(agent_path.read_bytes()).hexdigest(),
        )
    by_gold = {item.id: item for item in gold}
    selected = [task for task in tasks if task.split == split]
    for task in selected:
        verify_gold(corpus_root / task.repository_id, by_gold[task.id])
    if split == "holdout" and list((output_root / "runs").glob("offline-holdout-*.json")):
        raise FileExistsError("offline holdout has already been run")

    reports = []
    for repository_id in repositories:
        repository_tasks = [task for task in selected if task.repository_id == repository_id]
        if not repository_tasks:
            continue
        corpus = corpus_root / repository_id
        record = repositories[repository_id]
        snapshot = load_snapshot(corpus, record["corpus_sha256"], output_root / "index")
        search = RepositorySearch(corpus, snapshot)
        for task in repository_tasks:
            reference = by_gold[task.id]
            for arm, mode in (("A", "controlled"), ("B", "controlled"), ("B", "raw")):
                reports.append(
                    run_offline_task(
                        task,
                        reference,
                        corpus,
                        arm=arm,
                        query_mode=mode,
                        search=search if arm == "B" else None,
                    ).model_dump(mode="json")
                )
                print(f"{task.id} {arm}/{mode}", flush=True)

    run_directory = output_root / "runs"
    if source_digest(project_root) != frozen_source_sha256:
        raise ValueError("experiment source changed during offline run")
    for repository_id, record in repositories.items():
        if repository_tree_sha256(corpus_root / repository_id) != record["corpus_sha256"]:
            raise ValueError(f"corpus changed during offline run: {repository_id}")
    run_directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = run_directory / f"offline-{split}-{stamp}.json"
    payload = {
        "protocol": manifest["protocol"],
        "split": split,
        "manifest_sha256": hashlib.sha256((public / "manifest.json").read_bytes()).hexdigest(),
        "source_sha256": frozen_source_sha256,
        "tasks_sha256": hashlib.sha256(offline_path.read_bytes()).hexdigest(),
        "gold_sha256": hashlib.sha256(gold_path.read_bytes()).hexdigest(),
        "results": reports,
    }
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
    return path


def report(project_root: Path, output_root: Path, run_path: Path | None) -> Path:
    if run_path is None:
        candidates = sorted((output_root / "runs").glob("offline-*.json"))
        candidates = [path for path in candidates if not path.stem.endswith("-report")]
        if not candidates:
            raise FileNotFoundError("no offline run to report")
        run_path = candidates[-1]
    if run_path.is_dir():
        return agent_report(run_path)
    run = json.loads(run_path.read_text(encoding="utf-8"))
    public = project_root / "benchmarks" / "retrieval_experiment"
    manifest_hash = hashlib.sha256((public / "manifest.json").read_bytes()).hexdigest()
    if manifest_hash != run["manifest_sha256"]:
        raise ValueError("manifest changed after offline run")
    if run.get("source_sha256") and run["source_sha256"] != source_digest(project_root):
        raise ValueError("source changed after offline run")
    suffix = "_development" if run["split"] == "development" else ""
    gold_path = output_root / "gold" / f"offline_gold{suffix}.json"
    if hashlib.sha256(gold_path.read_bytes()).hexdigest() != run["gold_sha256"]:
        raise ValueError("gold changed after offline run")
    tasks_path = public / "offline_tasks.json"
    if hashlib.sha256(tasks_path.read_bytes()).hexdigest() != run["tasks_sha256"]:
        raise ValueError("task list changed after offline run")
    if run["split"] == "holdout":
        verify_gold_review(
            output_root,
            manifest_hash,
            tasks_path,
            public / "agent_tasks.json",
            output_root / "gold" / "offline_gold.json",
            output_root / "gold" / "agent_gold.json",
        )
    tasks = TypeAdapter(list[OfflineTask]).validate_json(tasks_path.read_text(encoding="utf-8"))
    results = TypeAdapter(list[OfflineResult]).validate_python(run["results"])
    selected = [task for task in tasks if task.split == run["split"]]
    expected = {
        (task.id, arm, mode)
        for task in selected
        for arm, mode in (("A", "controlled"), ("B", "controlled"), ("B", "raw"))
    }
    actual = [(result.task_id, result.arm, result.query_mode) for result in results]
    if len(actual) != len(expected) or set(actual) != expected:
        raise ValueError("offline run is incomplete or contains duplicate results")
    summary = summarize_offline_results(results, tasks)
    summary.update(
        split=run["split"],
        source_run=str(run_path.resolve()),
        review_status=(
            "development_diagnostic" if run["split"] == "development" else "agent_reviewed_holdout"
        ),
    )
    path = run_path.with_name(run_path.stem + "-report.json")
    with path.open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, ensure_ascii=False, indent=2)
    return path


def agent_report(run_directory: Path) -> Path:
    """Summarize saved Agent attempts without scoring claims or model requests."""
    configuration = json.loads((run_directory / "configuration.json").read_text(encoding="utf-8"))
    attempts = json.loads((run_directory / "results.json").read_text(encoding="utf-8"))
    expected = sum(len(block["arms"]) for block in configuration["schedule"])
    identities = [(row["task_id"], row["repeat"], row["arm"]) for row in attempts]
    if len(identities) != len(set(identities)):
        raise ValueError("duplicate Agent attempt identities")
    if len(attempts) > expected:
        raise ValueError("Agent attempts exceed frozen schedule")
    known = [row for row in attempts if row["usage_known"]]
    payload = {
        "protocol": "patchloop.retrieval-agent.v1",
        "stage": configuration["stage"],
        "source_run": str(run_directory),
        "expected_attempts": expected,
        "completed_attempts": len(attempts),
        "batch_status": "complete" if len(attempts) == expected else "incomplete",
        "usage_known_attempts": len(known),
        "unknown_usage_attempts": len(attempts) - len(known),
        "known_cost_usd": sum(row["cost_usd"] for row in known),
        "scoring_status": "pending blinded Agent review",
        "attempts": attempts,
    }
    path = run_directory / "agent-report.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def preflight(project_root: Path, output_root: Path) -> Path:
    """Freeze a model-call schedule and expose unmet prerequisites without credentials."""
    public = project_root / "benchmarks" / "retrieval_experiment"
    manifest_path = public / "manifest.json"
    manifest = verify_manifest_lock(project_root, output_root, allow_agent_budget_revision=True)
    revision = (
        verify_agent_budget_revision(project_root, output_root, manifest)
        if manifest["source_sha256"] != source_digest(project_root)
        else None
    )
    repositories = {r["repository_id"]: r for r in manifest["repositories"]}
    offline_path = public / "offline_tasks.json"
    agent_path = public / "agent_tasks.json"
    offline_gold_path = output_root / "gold" / "offline_gold.json"
    agent_gold_path = output_root / "gold" / "agent_gold.json"
    offline_tasks = TypeAdapter(list[OfflineTask]).validate_json(
        offline_path.read_text(encoding="utf-8")
    )
    agent_tasks = TypeAdapter(list[AgentTask]).validate_json(agent_path.read_text(encoding="utf-8"))
    offline_gold = TypeAdapter(list[OfflineGold]).validate_json(
        offline_gold_path.read_text(encoding="utf-8")
    )
    agent_gold = TypeAdapter(list[AgentGold]).validate_json(
        agent_gold_path.read_text(encoding="utf-8")
    )
    validate_task_sets(
        offline_tasks,
        agent_tasks,
        offline_gold,
        agent_gold,
        {key: item["revision"] for key, item in repositories.items()},
    )
    for key, record in repositories.items():
        corpus = output_root / "corpora" / key
        if repository_tree_sha256(corpus) != record["corpus_sha256"]:
            raise ValueError(f"corpus drift: {key}")
    for item in [*offline_gold, *agent_gold]:
        task = next(task for task in [*offline_tasks, *agent_tasks] if task.id == item.id)
        verify_gold(output_root / "corpora" / task.repository_id, item)

    # The profile resolver reads the checked-in TOML and selected environment
    # overrides. It does not resolve a credential or open the local .env file.
    binding = ProfileResolver().resolve("local-openai", config_path=project_root / "providers.toml")
    development = sorted((t for t in agent_tasks if t.split == "development"), key=lambda t: t.id)
    holdout = sorted((t for t in agent_tasks if t.split == "holdout"), key=lambda t: t.id)
    orders = list(itertools.permutations(("A", "B", "C")))
    random.Random(304).shuffle(orders)
    schedule = {
        "development": [
            {"task_id": task.id, "arms": list(orders[index])}
            for index, task in enumerate(development)
        ],
        "holdout_A_B": [
            {
                "task_id": task.id,
                "repeat": repeat,
                "arms": ["A", "B"] if (index + repeat) % 2 == 0 else ["B", "A"],
            }
            for index, task in enumerate(holdout)
            for repeat in (1, 2)
        ],
        "holdout_B_C": [
            {
                "task_id": task.id,
                "repeat": repeat,
                "arms": ["B", "C"] if (index + repeat) % 2 == 0 else ["C", "B"],
            }
            for index, task in enumerate(holdout)
            for repeat in (1, 2)
        ],
    }
    manifest_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    offline_tasks_sha256 = hashlib.sha256(offline_path.read_bytes()).hexdigest()
    query_provenance_path = output_root / "query-provenance.json"
    _refresh_pending_review_template(
        query_provenance_path,
        {
            "status": "pending",
            "reviewer": "",
            "reviewer_session": "",
            "isolation": "",
            "input_packet_sha256": "",
            "access_audit": "",
            "reviewed_at": "",
            "manifest_sha256": manifest_sha256,
            "offline_tasks_sha256": offline_tasks_sha256,
            "reviewed_packet_sha256": "",
            "source_tasks_sha256": "",
        },
    )
    output = {
        "protocol": manifest["protocol"],
        "created_at": datetime.now(UTC).isoformat(),
        "manifest_sha256": manifest_sha256,
        "source_sha256": source_digest(project_root),
        "offline_source_sha256": manifest["source_sha256"],
        "protocol_revision": revision["revision_id"] if revision else "v1",
        "offline_tasks_sha256": offline_tasks_sha256,
        "agent_tasks_sha256": hashlib.sha256(agent_path.read_bytes()).hexdigest(),
        "offline_gold_sha256": hashlib.sha256(offline_gold_path.read_bytes()).hexdigest(),
        "agent_gold_sha256": hashlib.sha256(agent_gold_path.read_bytes()).hexdigest(),
        "offline_gold_development_sha256": manifest["artifact_sha256"]["offline_gold_development"],
        "agent_gold_development_sha256": manifest["artifact_sha256"]["agent_gold_development"],
        "append_only_optimization": "layered_v1",
        "tool_contract_version": "recovery_v1",
        "context_features": {
            "message_timestamps": True,
            "tool_call_counter": True,
            "todo_reminders": True,
            "detailed_errors": True,
            "execution_environment": True,
        },
        "task_budget": {
            "max_steps": 16,
            "max_seconds": 600,
            "max_context_tokens": 24000,
            "max_input_tokens": 250000,
            "max_output_tokens": 32000,
            "max_tool_calls": 40,
            "max_tool_result_tokens": 4000,
            "max_tool_result_chars": 16000,
            "max_map_calls": 2,
            "max_map_result_tokens": 2000,
        },
        "seed": 304,
        "schedule": schedule,
        "provider": {
            "profile_id": binding.profile_id,
            "model": binding.model,
            "base_url": binding.base_url,
            "protocol": binding.protocol.value,
            "generation": binding.generation.model_dump(mode="json"),
            "pricing": (binding.pricing.model_dump(mode="json") if binding.pricing else None),
        },
        "limits_usd": {"per_trial": 1.5, "development": 27, "holdout": 72, "total": 100},
        "blockers": {
            "agent_gold_review": "pending 78-item independent Agent record",
            "offline_query_provenance": "pending independent blind rewrite",
            "holdout_overlap_check": "pending independent Agent metadata check",
            "offline_development": "pending locked development report",
            "offline_holdout": "pending reviewed holdout report",
            "batch_authorization": "pending",
            "proxy_billing_verification": "pending",
            "map_offline_correctness_gate": "pending; C will be skipped until passed",
        },
        "model_requests_sent": 0,
    }
    if revision is not None:
        if output["provider"] != revision["provider"]:
            raise ValueError("Provider changed during Agent budget revision")
        output["task_budget"] = revision["task_budget"]
    overlap_path = output_root / "overlap-review.json"
    _refresh_pending_review_template(
        overlap_path,
        {
            "status": "pending",
            "reviewer": "",
            "reviewer_session": "",
            "scope": "id_and_repository_metadata_only",
            "conflicts": [],
            "source_holdout_metadata_path": "",
            "source_holdout_metadata_sha256": "",
            "checked_at": "",
            "manifest_sha256": output["manifest_sha256"],
            "offline_tasks_sha256": output["offline_tasks_sha256"],
            "agent_tasks_sha256": output["agent_tasks_sha256"],
        },
    )
    try:
        verify_holdout_overlap(
            output_root,
            output["manifest_sha256"],
            output["offline_tasks_sha256"],
            output["agent_tasks_sha256"],
        )
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    else:
        output["blockers"]["holdout_overlap_check"] = "agent_checked_no_overlap"
    try:
        verify_query_provenance(
            output_root,
            output["manifest_sha256"],
            output["offline_tasks_sha256"],
            offline_path,
        )
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    else:
        output["blockers"]["offline_query_provenance"] = "agent_blind_rewritten"
    try:
        verify_gold_review(
            output_root,
            output["manifest_sha256"],
            offline_path,
            agent_path,
            offline_gold_path,
            agent_gold_path,
        )
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    else:
        output["blockers"]["agent_gold_review"] = "agent_reviewed"
    try:
        verify_offline_development(
            output_root,
            output["manifest_sha256"],
            output["offline_source_sha256"],
            output["offline_tasks_sha256"],
            output["offline_gold_development_sha256"],
        )
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    else:
        output["blockers"]["offline_development"] = "complete"
    try:
        verify_offline_holdout(
            output_root,
            output["manifest_sha256"],
            output["offline_source_sha256"],
            output["offline_tasks_sha256"],
            output["offline_gold_sha256"],
        )
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    else:
        output["blockers"]["offline_holdout"] = "complete"
    authorization_path = output_root / "authorization.json"
    if authorization_path.is_file():
        authorization = json.loads(authorization_path.read_text(encoding="utf-8"))
        if (
            authorization.get("experiment") == "P3-04"
            and authorization.get("approved") is True
            and authorization.get("authorized_by")
            and authorization.get("authorized_at")
            and authorization.get("manifest_sha256") == output["manifest_sha256"]
            and authorization.get("source_sha256") == output["source_sha256"]
            and authorization.get("limit_usd") == 100
        ):
            output["blockers"]["batch_authorization"] = "authorized"
    path = output_root / "agent-preflight.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    frozen = {
        key: output[key]
        for key in (
            "protocol",
            "manifest_sha256",
            "source_sha256",
            "offline_tasks_sha256",
            "offline_source_sha256",
            "protocol_revision",
            "agent_tasks_sha256",
            "offline_gold_sha256",
            "agent_gold_sha256",
            "offline_gold_development_sha256",
            "agent_gold_development_sha256",
            "append_only_optimization",
            "tool_contract_version",
            "context_features",
            "task_budget",
            "seed",
            "provider",
            "limits_usd",
        )
    }
    for target, value in (
        (output_root / "protocol-lock.json", frozen),
        (output_root / "schedule.json", schedule),
    ):
        encoded = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
        if (
            target.is_file()
            and target.read_text(encoding="utf-8") != encoded
            and any(path.is_dir() for path in (output_root / "runs").glob("development-*"))
            and revision is None
        ):
            raise ValueError(f"cannot change frozen Agent protocol after development: {target}")
        target.write_text(encoded, encoding="utf-8")
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["prepare", "lock", "offline", "agent", "report", "preflight"]
    )
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--split", choices=["development", "holdout"])
    parser.add_argument("--run", type=Path)
    parser.add_argument("--stage", choices=["development", "holdout"])
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--authorization", type=Path)
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--per-trial-cap-usd", type=float)
    parser.add_argument("--stage-cap-usd", type=float)
    parser.add_argument("--total-cap-usd", type=float)
    parser.add_argument("--refresh-lock", action="store_true")
    args = parser.parse_args()
    root = args.project_root.resolve(strict=True)
    output = args.output_root or root / ".patchloop" / "retrieval_experiment"
    if args.action == "prepare":
        prepare(root, output)
    elif args.action == "lock":
        print(lock_manifest(root, output, refresh=args.refresh_lock))
    elif args.action == "offline":
        if args.split is None:
            parser.error("offline requires --split")
        print(offline(root, output, args.split))
    elif args.action == "report":
        print(report(root, output, args.run))
    elif args.action == "agent":
        if not args.real:
            print(preflight(root, output))
        else:
            if output != root / ".patchloop" / "retrieval_experiment":
                parser.error("real Agent runs require the frozen default output root")
            if (
                args.stage is None
                or args.authorization is None
                or args.provider is None
                or args.model is None
                or args.per_trial_cap_usd is None
                or args.stage_cap_usd is None
                or args.total_cap_usd is None
            ):
                parser.error(
                    "real Agent runs require stage, authorization, provider, model and caps"
                )
            from run_retrieval_agent import run

            print(
                run(
                    root,
                    stage=args.stage,
                    authorization_path=args.authorization.resolve(strict=True),
                    profile_id=args.provider,
                    model=args.model,
                    per_trial_cap_usd=args.per_trial_cap_usd,
                    stage_cap_usd=args.stage_cap_usd,
                    total_cap_usd=args.total_cap_usd,
                )
            )
    elif args.action == "preflight":
        print(preflight(root, output))


if __name__ == "__main__":
    main()
