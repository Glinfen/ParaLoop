"""Version the code and configuration used by the P3-04 retrieval protocol."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def _source_paths(project_root: Path) -> list[Path]:
    return sorted(
        [
            *project_root.joinpath("src").rglob("*.py"),
            project_root / "benchmarks" / "run_retrieval_experiment.py",
            project_root / "benchmarks" / "measure_retrieval_lifecycle.py",
            project_root / "benchmarks" / "measure_retrieval_improvement.py",
            project_root / "benchmarks" / "run_retrieval_improvement.py",
            project_root / "benchmarks" / "run_retrieval_improvement_agent.py",
            project_root / "benchmarks" / "diagnose_retrieval_failures.py",
            project_root / "benchmarks" / "diagnose_retrieval_offline.py",
            project_root / "benchmarks" / "diagnose_retrieval_map.py",
            project_root / "benchmarks" / "render_retrieval_review_packet.py",
            project_root / "benchmarks" / "run_retrieval_agent.py",
            project_root / "benchmarks" / "freeze_retrieval_runtime_repair.py",
            project_root / "benchmarks" / "audit_runtime_repair.py",
            project_root / "benchmarks" / "audit_compression_reliability.py",
            project_root / "benchmarks" / "score_retrieval_agent.py",
            project_root / "benchmarks" / "draft_retrieval_tasks.py",
            project_root / "benchmarks" / "import_retrieval_queries.py",
            project_root / "benchmarks" / "merge_retrieval_gold_reviews.py",
            project_root / "pyproject.toml",
            project_root / "providers.toml",
        ]
    )


def source_digest(project_root: Path) -> str:
    digest = hashlib.sha256()
    for path in _source_paths(project_root):
        digest.update(path.relative_to(project_root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def verify_agent_budget_revision(
    project_root: Path, output_root: Path, manifest: dict[str, Any]
) -> dict[str, Any]:
    """Permit one development budget revision while retaining the original offline version."""
    path = output_root / "agent-budget-revision.json"
    record: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    inventory_path = output_root / record["baseline_inventory_path"]
    preflight_path = output_root / record["baseline_preflight_path"]
    for source, key in (
        (inventory_path, "baseline_inventory_sha256"),
        (preflight_path, "baseline_preflight_sha256"),
    ):
        if not source.resolve().is_relative_to(output_root.resolve()) or hashlib.sha256(
            source.read_bytes()
        ).hexdigest() != record.get(key):
            raise ValueError("Agent budget revision baseline is missing or modified")
    inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    baseline = json.loads(preflight_path.read_text(encoding="utf-8"))
    expected_budget = {
        **baseline["task_budget"],
        "max_context_tokens": 64_000,
        "max_input_tokens": 1_100_000,
    }
    manifest_path = project_root / "benchmarks/retrieval_experiment/manifest.json"
    if (
        record.get("protocol") != "patchloop.retrieval-agent-budget-revision.v1"
        or record.get("revision_id") != "budget-v2"
        or not record.get("created_at")
        or not record.get("reason")
        or record.get("baseline_source_sha256") != manifest.get("source_sha256")
        or inventory.get("source_sha256") != manifest.get("source_sha256")
        or baseline.get("source_sha256") != manifest.get("source_sha256")
        or record.get("baseline_manifest_sha256")
        != hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        or baseline.get("manifest_sha256") != record.get("baseline_manifest_sha256")
        or record.get("source_sha256") != source_digest(project_root)
        or record.get("task_budget") != expected_budget
        or record.get("provider") != baseline.get("provider")
        or record.get("limits_usd") != baseline.get("limits_usd")
    ):
        raise ValueError("Agent budget revision changes a frozen setting or version")
    allowed = {
        "src/patchloop/evaluation/retrieval_agent.py",
        "src/patchloop/evaluation/retrieval_lock.py",
        "benchmarks/run_retrieval_agent.py",
        "benchmarks/run_retrieval_experiment.py",
    }
    current = {
        source.relative_to(project_root).as_posix(): source
        for source in _source_paths(project_root)
    }
    if set(current) != set(inventory["files"]):
        raise ValueError("Agent budget revision changed the source file set")
    baseline_digest = hashlib.sha256()
    changed = set()
    for name, source in current.items():
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != inventory["files"][name]:
            changed.add(name)
            if name not in allowed:
                raise ValueError(f"Agent budget revision changed offline code: {name}")
            data = (inventory_path.parent / "source-v1" / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != inventory["files"][name]:
                raise ValueError("Agent budget revision archived source differs from baseline")
        baseline_digest.update(name.encode("utf-8"))
        baseline_digest.update(data)
    if not changed or baseline_digest.hexdigest() != manifest["source_sha256"]:
        raise ValueError("Agent budget revision cannot reconstruct the frozen offline source")
    return record


def verify_holdout_overlap(
    output_root: Path,
    manifest_sha256: str,
    offline_tasks_sha256: str,
    agent_tasks_sha256: str,
) -> dict[str, Any]:
    """Require a separately attributed Agent metadata overlap review."""
    path = output_root / "overlap-review.json"
    record: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if (
        record.get("status") != "agent_checked_no_overlap"
        or not str(record.get("reviewer", "")).startswith("agent:")
        or not record.get("reviewer_session")
        or record.get("scope") != "id_and_repository_metadata_only"
        or not record.get("source_holdout_metadata_path")
        or not Path(record["source_holdout_metadata_path"]).is_file()
        or record.get("source_holdout_metadata_sha256")
        != hashlib.sha256(Path(record["source_holdout_metadata_path"]).read_bytes()).hexdigest()
        or record.get("conflicts") != []
        or not record.get("checked_at")
        or record.get("manifest_sha256") != manifest_sha256
        or record.get("offline_tasks_sha256") != offline_tasks_sha256
        or record.get("agent_tasks_sha256") != agent_tasks_sha256
    ):
        raise ValueError("independent holdout overlap check is incomplete or stale")
    return record


def _query_reviewers(
    output_root: Path, record: dict[str, Any], by_id: dict[str | None, Any]
) -> dict[str | None, Any]:
    """Verify separate blind review batches without rewriting unchanged queries."""
    batches = record.get("review_batches")
    if batches is None:
        return {task_id: record.get("reviewer") for task_id in by_id}
    if not isinstance(batches, list) or not batches:
        raise ValueError("independent offline query provenance batches are missing")
    reviewers = {}
    for batch in batches:
        if (
            not isinstance(batch, dict)
            or not str(batch.get("reviewer", "")).startswith("agent:")
            or not batch.get("reviewer_session")
            or batch.get("isolation") != "fresh_context_packet_only"
            or batch.get("access_audit") != "self_reported"
            or not isinstance(batch.get("task_ids"), list)
            or not batch["task_ids"]
        ):
            raise ValueError("independent offline query provenance batch attribution is invalid")
        contents = {}
        for kind in ("input_packet", "reviewed_packet"):
            path = output_root / batch.get(f"{kind}_path", "")
            if (
                not path.resolve().is_relative_to(output_root.resolve())
                or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != batch.get(f"{kind}_sha256")
            ):
                raise ValueError("independent offline query provenance batch evidence is stale")
            if kind == "reviewed_packet":
                rows = json.loads(path.read_bytes())
                contents = {row["id"]: row for row in rows}
                if len(contents) != len(rows):
                    raise ValueError("independent offline query provenance batch IDs duplicate")
        for task_id in batch["task_ids"]:
            if (
                task_id in reviewers
                or task_id not in by_id
                or contents.get(task_id) != by_id[task_id]
                or by_id[task_id].get("reviewer") != batch["reviewer"]
            ):
                raise ValueError("independent offline query provenance batch rows differ")
            reviewers[task_id] = batch["reviewer"]
    if set(reviewers) != set(by_id):
        raise ValueError("independent offline query provenance batches do not cover all tasks")
    return reviewers


def verify_query_provenance(
    output_root: Path,
    manifest_sha256: str,
    offline_tasks_sha256: str,
    offline_tasks_path: Path,
) -> dict[str, Any]:
    """Bind blind reviewer queries to every frozen offline task and its signed record."""
    record_path = output_root / "query-provenance.json"
    reviewed_path = output_root / "query-rewrite-reviewed.json"
    import_path = output_root / "query-import.json"
    if not all(path.is_file() for path in (record_path, reviewed_path, import_path)):
        raise ValueError("independent offline query provenance is incomplete or stale")
    record: dict[str, Any] = json.loads(record_path.read_text(encoding="utf-8"))
    reviewed_bytes = reviewed_path.read_bytes()
    reviewed = json.loads(reviewed_bytes)
    imported = json.loads(import_path.read_text(encoding="utf-8"))
    task_bytes = offline_tasks_path.read_bytes()
    tasks = json.loads(task_bytes)
    if not isinstance(reviewed, list) or not isinstance(tasks, list):
        raise ValueError("independent offline query packet must contain task rows")
    by_id: dict[str | None, Any] = {
        item.get("id"): item for item in reviewed if isinstance(item, dict)
    }
    reviewers = _query_reviewers(output_root, record, by_id)
    task_ids = {item["id"] for item in tasks}
    if (
        record.get("status") != "agent_blind_rewritten"
        or not str(record.get("reviewer", "")).startswith("agent:")
        or not record.get("reviewer_session")
        or record.get("isolation") != "fresh_context_packet_only"
        or record.get("input_packet_sha256")
        != hashlib.sha256(
            (output_root / "p3-04-stage1-blind-query-review.zip").read_bytes()
        ).hexdigest()
        or record.get("access_audit") != "self_reported"
        or not record.get("reviewed_at")
        or record.get("manifest_sha256") != manifest_sha256
        or record.get("offline_tasks_sha256") != offline_tasks_sha256
        or hashlib.sha256(task_bytes).hexdigest() != offline_tasks_sha256
        or record.get("reviewed_packet_sha256") != hashlib.sha256(reviewed_bytes).hexdigest()
        or record.get("source_tasks_sha256") != imported.get("source_tasks_sha256")
        or imported.get("protocol") != "patchloop.retrieval-blind-query-import.v1"
        or imported.get("task_count") != 60
        or imported.get("offline_tasks_sha256") != offline_tasks_sha256
        or imported.get("reviewed_packet_sha256") != record.get("reviewed_packet_sha256")
        or len(reviewed) != 60
        or len(by_id) != 60
        or task_ids != set(by_id)
        or any(
            item.get("reviewer") != reviewers.get(task["id"])
            or not item.get("reviewed_at")
            or item.get("queries") != task["queries"]
            or item.get("prompt_sha256")
            != hashlib.sha256(task["prompt"].encode("utf-8")).hexdigest()
            or not isinstance(item.get("queries"), list)
            or not 1 <= len(item["queries"]) <= 3
            for task in tasks
            for item in [by_id[task["id"]]]
        )
    ):
        raise ValueError("independent offline query provenance is incomplete or stale")
    return record


def verify_gold_review(
    output_root: Path,
    manifest_sha256: str,
    offline_tasks_path: Path,
    agent_tasks_path: Path,
    offline_gold_path: Path,
    agent_gold_path: Path,
) -> dict[str, Any]:
    """Require 78 resolved Agent judgments bound to the current frozen artifacts."""
    path = output_root / "gold-review.json"
    record: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    bindings = {
        "manifest_sha256": manifest_sha256,
        "offline_tasks_sha256": hashlib.sha256(offline_tasks_path.read_bytes()).hexdigest(),
        "agent_tasks_sha256": hashlib.sha256(agent_tasks_path.read_bytes()).hexdigest(),
        "offline_gold_sha256": hashlib.sha256(offline_gold_path.read_bytes()).hexdigest(),
        "agent_gold_sha256": hashlib.sha256(agent_gold_path.read_bytes()).hexdigest(),
    }
    task_ids = {
        item["id"]
        for source in (offline_tasks_path, agent_tasks_path)
        for item in json.loads(source.read_text(encoding="utf-8"))
    }
    items = record.get("items")
    if (
        record.get("protocol") != "patchloop.retrieval-agent-gold-review.v1"
        or record.get("status") != "agent_reviewed"
        or not isinstance(items, list)
        or len(items) != 78
        or len(task_ids) != 78
        or {item.get("id") for item in items if isinstance(item, dict)} != task_ids
        or any(record.get(key) != value for key, value in bindings.items())
        or any(
            not isinstance(item, dict)
            or item.get("verdict") not in {"accepted", "revised"}
            or not str(item.get("reviewer", "")).startswith("agent:")
            or not item.get("reviewer_session")
            or not item.get("reviewed_at")
            or not item.get("notes")
            or any(
                item.get(key) is not True
                for key in ("evidence_checked", "task_checked", "rubric_checked")
            )
            for item in items
        )
    ):
        raise ValueError("independent Agent gold review is incomplete or stale")
    packet_path = output_root / "review-packet.md"
    bindings["review_packet_sha256"] = hashlib.sha256(packet_path.read_bytes()).hexdigest()
    sources = record.get("source_reviews")
    if (
        record.get("review_packet_sha256") != bindings["review_packet_sha256"]
        or not isinstance(sources, list)
        or len(sources) != 3
        or {source.get("repository_id") for source in sources}
        != {"patchloop", "requests", "django"}
    ):
        raise ValueError("Agent gold review source records are incomplete or stale")
    source_items: list[dict[str, Any]] = []
    for source in sources:
        source_path = output_root / f"gold-review-{source['repository_id']}.json"
        source_bytes = source_path.read_bytes()
        review = json.loads(source_bytes)
        if (
            hashlib.sha256(source_bytes).hexdigest() != source.get("sha256")
            or review.get("repository_id") != source["repository_id"]
            or review.get("input_sha256") != bindings
            or review.get("access_audit") != "self_reported"
            or not isinstance(review.get("items"), list)
            or len(review["items"]) != 26
        ):
            raise ValueError("Agent gold review source records are incomplete or stale")
        source_items.extend(
            {
                **item,
                "reviewer": review.get("reviewer"),
                "reviewer_session": review.get("reviewer_session"),
                "reviewed_at": review.get("reviewed_at"),
            }
            for item in review["items"]
        )
    if sorted(source_items, key=lambda item: item["id"]) != sorted(
        items, key=lambda item: item["id"]
    ):
        raise ValueError("Agent gold review differs from independent source judgments")
    return record


def _report_refers_to_run(source_run: object, run_path: Path, output_root: Path) -> bool:
    if not isinstance(source_run, str):
        return False
    source = Path(source_run)
    if not source.is_absolute():
        source = output_root.parents[1] / source
    return source.resolve() == run_path.resolve()


def verify_offline_holdout(
    output_root: Path,
    manifest_sha256: str,
    source_sha256: str,
    tasks_sha256: str,
    gold_sha256: str,
) -> Path:
    """Require exactly one complete, currently locked offline holdout evaluation."""
    matches: list[Path] = []
    for path in (output_root / "runs").glob("offline-holdout-*.json"):
        if path.stem.endswith("-report"):
            continue
        run = json.loads(path.read_text(encoding="utf-8"))
        if (
            run.get("split") == "holdout"
            and run.get("manifest_sha256") == manifest_sha256
            and run.get("source_sha256") == source_sha256
            and run.get("tasks_sha256") == tasks_sha256
            and run.get("gold_sha256") == gold_sha256
        ):
            identities = [
                (row["task_id"], row["arm"], row["query_mode"]) for row in run.get("results", [])
            ]
            if len(identities) != 72 or len(set(identities)) != 72:
                raise ValueError("offline holdout run is incomplete or duplicated")
            task_ids = {task_id for task_id, _, _ in identities}
            if len(task_ids) != 24 or set(identities) != {
                (task_id, arm, mode)
                for task_id in task_ids
                for arm, mode in (("A", "controlled"), ("B", "controlled"), ("B", "raw"))
            }:
                raise ValueError("offline holdout run does not contain the frozen contrasts")
            matches.append(path)
    if len(matches) != 1:
        raise ValueError("Agent calls require exactly one frozen offline holdout run")
    path = matches[0]
    report_path = path.with_name(path.stem + "-report.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if (
        report.get("split") != "holdout"
        or report.get("review_status") != "agent_reviewed_holdout"
        or not _report_refers_to_run(report.get("source_run"), path, output_root)
    ):
        raise ValueError("offline holdout report is missing or does not match the run")
    return report_path


def verify_offline_development(
    output_root: Path,
    manifest_sha256: str,
    source_sha256: str,
    tasks_sha256: str,
    gold_sha256: str,
) -> Path:
    """Require a completed development report before opening offline holdout."""
    for path in sorted((output_root / "runs").glob("offline-development-*.json")):
        if path.stem.endswith(("-report", "-diagnosis")):
            continue
        run = json.loads(path.read_text(encoding="utf-8"))
        if (
            run.get("split") != "development"
            or run.get("manifest_sha256") != manifest_sha256
            or run.get("source_sha256") != source_sha256
            or run.get("tasks_sha256") != tasks_sha256
            or run.get("gold_sha256") != gold_sha256
        ):
            continue
        identities = [
            (row["task_id"], row["arm"], row["query_mode"]) for row in run.get("results", [])
        ]
        task_ids = {task_id for task_id, _, _ in identities}
        if (
            len(task_ids) != 36
            or set(identities)
            != {
                (task_id, arm, mode)
                for task_id in task_ids
                for arm, mode in (("A", "controlled"), ("B", "controlled"), ("B", "raw"))
            }
            or len(identities) != 108
        ):
            continue
        report_path = path.with_name(path.stem + "-report.json")
        if report_path.is_file():
            report = json.loads(report_path.read_text(encoding="utf-8"))
            if (
                report.get("split") == "development"
                and report.get("review_status") == "development_diagnostic"
                and _report_refers_to_run(report.get("source_run"), path, output_root)
            ):
                return report_path
    raise ValueError("offline holdout requires a completed locked development report")
