"""Prepare arm-blind P3-04 review and import independently attributed Agent judgments."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
from collections import Counter
from pathlib import Path

from pydantic import TypeAdapter

from patchloop.evaluation.retrieval_experiment import AgentGold, AgentTask
from patchloop.evaluation.retrieval_scoring import automatically_check, parse_answer

FAILURE_REASONS = {
    "corpus_missing",
    "candidate_miss",
    "rank_or_budget_loss",
    "stale_or_wrong_relation",
    "presentation_loss",
    "agent_query_failure",
    "agent_reasoning_failure",
    "runtime_or_provider_failure",
    "unknown",
}


def _digest(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def prepare(root: Path, run_directory: Path) -> Path:
    private = root / ".patchloop" / "retrieval_experiment"
    public = root / "benchmarks" / "retrieval_experiment"
    manifest = json.loads((public / "manifest.json").read_text(encoding="utf-8"))
    repositories = {r["repository_id"]: r for r in manifest["repositories"]}
    tasks = TypeAdapter(list[AgentTask]).validate_json(
        (public / "agent_tasks.json").read_text(encoding="utf-8")
    )
    gold = TypeAdapter(list[AgentGold]).validate_json(
        (private / "gold" / "agent_gold.json").read_text(encoding="utf-8")
    )
    by_task = {task.id: task for task in tasks}
    by_gold = {item.id: item for item in gold}
    attempts = json.loads((run_directory / "results.json").read_text(encoding="utf-8"))
    order = list(range(len(attempts)))
    random.Random(304).shuffle(order)
    cases = []
    key = {}
    for ordinal, index in enumerate(order, 1):
        attempt = attempts[index]
        task = by_task[attempt["task_id"]]
        reference = by_gold[task.id]
        record = repositories[task.repository_id]
        if task.revision != record["revision"]:
            raise ValueError(f"task revision drift: {task.id}")
        state = Path(attempt["state_directory"]).resolve()
        state.relative_to(run_directory.resolve(strict=True))
        result_path = state / "result.json"
        trace_path = state / "trace.jsonl"
        result = (
            json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else {}
        )
        answer = parse_answer(result.get("result"))
        auto = (
            automatically_check(
                task,
                reference,
                private / "corpora" / task.repository_id,
                answer,
                trace_path,
            )
            if trace_path.is_file()
            else {
                "answer_parsed": answer is not None,
                "valid_ref_count": 0,
                "invalid_refs": [],
                "group_visible_and_cited": [False] * len(reference.required_evidence_groups),
                "all_groups_visible_and_cited": False,
                "tool_budget_exceeded": False,
                "claim_review_status": "not scorable; trace unavailable",
            }
        )
        blind_id = f"case-{ordinal:03d}"
        item = {
            "blind_id": blind_id,
            "repository_id": task.repository_id,
            "prompt": task.prompt,
            "claim_rubric": reference.claim_rubric,
            "required_evidence_groups": [
                group.model_dump(mode="json") for group in reference.required_evidence_groups
            ],
            "answer": answer.model_dump(mode="json") if answer else None,
            "raw_answer_if_invalid": result.get("result") if answer is None else None,
            "automatic_check": auto,
        }
        unscorable = attempt["status"] in {"infrastructure_failure", "corpus_drift"}
        cases.append(
            {
                **item,
                "review": {
                    "group_satisfied": [False if unscorable else None]
                    * len(reference.required_evidence_groups),
                    "claims_supported": False if unscorable else None,
                    "false_certain_claim": False if unscorable else None,
                    "primary_failure_reason": (
                        "unknown"
                        if attempt["status"] == "corpus_drift"
                        else "runtime_or_provider_failure"
                        if unscorable
                        else None
                    ),
                    "secondary_failure_reason": None,
                    "comments": attempt["status"] if unscorable else "",
                },
            }
        )
        key[blind_id] = {
            "task_id": task.id,
            "repository_id": task.repository_id,
            "repeat": attempt["repeat"],
            "arm": attempt["arm"],
            "state_directory": str(state),
            "immutable_sha256": _digest(item),
            "status": attempt["status"],
            "usage_known": attempt["usage_known"],
            "cost_usd": attempt["cost_usd"],
            "elapsed_ms": attempt.get("elapsed_ms"),
        }
    packet = run_directory / "blind-review.json"
    mapping = run_directory / "blind-key.json"
    with packet.open("x", encoding="utf-8") as stream:
        json.dump(
            {"protocol": "patchloop.retrieval-blind-review.v1", "cases": cases},
            stream,
            ensure_ascii=False,
            indent=2,
        )
    source_packet_sha256 = hashlib.sha256(packet.read_bytes()).hexdigest()
    with mapping.open("x", encoding="utf-8") as stream:
        json.dump(
            {
                "protocol": "patchloop.retrieval-blind-review.v1",
                "source_packet_sha256": source_packet_sha256,
                "cases": key,
            },
            stream,
            ensure_ascii=False,
            indent=2,
        )
    return packet


def finalize(run_directory: Path) -> Path:
    packet_path = run_directory / "blind-review.json"
    packet_bytes = packet_path.read_bytes()
    packet = json.loads(packet_bytes)
    mapping = json.loads((run_directory / "blind-key.json").read_text(encoding="utf-8"))
    provenance = json.loads(
        (run_directory / "blind-review-provenance.json").read_text(encoding="utf-8")
    )
    if (
        provenance.get("protocol") != "patchloop.retrieval-agent-blind-review.v1"
        or provenance.get("status") != "agent_reviewed"
        or not str(provenance.get("reviewer", "")).startswith("agent:")
        or not provenance.get("reviewer_session")
        or not provenance.get("reviewed_at")
        or provenance.get("key_access") is not False
        or provenance.get("access_audit") != "self_reported"
        or provenance.get("source_packet_sha256") != mapping.get("source_packet_sha256")
        or provenance.get("reviewed_packet_sha256") != hashlib.sha256(packet_bytes).hexdigest()
        or provenance.get("unresolved_cases") != []
    ):
        raise ValueError("independent Agent blind review provenance is incomplete or stale")
    if packet["protocol"] != mapping["protocol"]:
        raise ValueError("blind review protocol mismatch")
    if {case["blind_id"] for case in packet["cases"]} != set(mapping["cases"]):
        raise ValueError("blind case identity mismatch")
    scores = []
    for case in packet["cases"]:
        blind_id = case["blind_id"]
        identity = mapping["cases"][blind_id]
        immutable = {key: value for key, value in case.items() if key != "review"}
        if _digest(immutable) != identity["immutable_sha256"]:
            raise ValueError(f"blind review source changed: {blind_id}")
        review = case["review"]
        groups = review["group_satisfied"]
        if (
            len(groups) != len(case["required_evidence_groups"])
            or any(type(value) is not bool for value in groups)
            or type(review["claims_supported"]) is not bool
            or type(review["false_certain_claim"]) is not bool
            or not isinstance(review.get("comments"), str)
            or not review["comments"].strip()
            or not isinstance(review.get("comments"), str)
            or not review["comments"].strip()
        ):
            raise ValueError(f"Agent review incomplete: {blind_id}")
        success = bool(
            identity["status"] == "completed"
            and case["automatic_check"]["all_groups_visible_and_cited"]
            and not case["automatic_check"].get("tool_budget_exceeded", False)
            and all(groups)
            and review["claims_supported"]
            and not review["false_certain_claim"]
        )
        if not success and review.get("primary_failure_reason") not in FAILURE_REASONS:
            raise ValueError(f"failure attribution incomplete: {blind_id}")
        if (
            review.get("secondary_failure_reason") is not None
            and review["secondary_failure_reason"] not in FAILURE_REASONS
        ):
            raise ValueError(f"invalid secondary failure reason: {blind_id}")
        task_path = Path(identity["state_directory"]) / "result.json"
        task_result = (
            json.loads(task_path.read_text(encoding="utf-8")) if task_path.is_file() else {}
        )
        metrics = task_result.get("report") or {}
        scores.append(
            {
                "blind_id": blind_id,
                "task_id": identity["task_id"],
                "repeat": identity["repeat"],
                "repository_id": identity["repository_id"],
                "arm": identity["arm"],
                "success": success,
                "group_satisfied": groups,
                "claims_supported": review["claims_supported"],
                "false_certain_claim": review["false_certain_claim"],
                "comments": review["comments"],
                "primary_failure_reason": review.get("primary_failure_reason"),
                "secondary_failure_reason": review.get("secondary_failure_reason"),
                "usage_known": identity["usage_known"],
                "cost_usd": identity["cost_usd"],
                "elapsed_ms": identity.get("elapsed_ms"),
                "input_tokens": metrics.get("input_tokens"),
                "output_tokens": metrics.get("output_tokens"),
                "model_usage_exact": metrics.get("model_usage_exact"),
                "provider_attempts": metrics.get("provider_attempts"),
                "cache_hit_tokens": metrics.get("cache_hit_tokens"),
                "tool_calls": metrics.get("tool_calls"),
                "state_directory": identity["state_directory"],
            }
        )
    path = run_directory / "scores.jsonl"
    with path.open("x", encoding="utf-8") as stream:
        for row in scores:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def _paired(rows: list[dict], baseline: str, candidate: str) -> list[tuple[dict, dict]]:
    by_unit: dict[tuple[str, int], dict[str, dict]] = {}
    for row in rows:
        unit = (row["task_id"], row["repeat"])
        if row["arm"] in by_unit.setdefault(unit, {}):
            raise ValueError(f"duplicate scored Agent arm: {unit}/{row['arm']}")
        by_unit[unit][row["arm"]] = row
    return [
        (arms[baseline], arms[candidate])
        for _, arms in sorted(by_unit.items())
        if baseline in arms and candidate in arms
    ]


def _common_ratios(pairs: list[tuple[dict, dict]], field: str) -> list[tuple[str, str, float]]:
    return [
        (baseline["task_id"], baseline["repository_id"], candidate[field] / baseline[field])
        for baseline, candidate in pairs
        if baseline["success"]
        and candidate["success"]
        and baseline.get(field) is not None
        and candidate.get(field) is not None
        and baseline[field] > 0
    ]


def _interval(values: list[float]) -> list[float] | None:
    if not values:
        return None
    ordered = sorted(values)
    return [ordered[int((len(ordered) - 1) * 0.025)], ordered[int((len(ordered) - 1) * 0.975)]]


def score_report(run_directory: Path) -> Path:
    """Apply pre-registered selection and task-level paired bootstrap rules."""
    config = json.loads((run_directory / "configuration.json").read_text(encoding="utf-8"))
    rows = [
        json.loads(line)
        for line in (run_directory / "scores.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    expected = {
        (block["task_id"], block.get("repeat", 1), arm)
        for block in config["schedule"]
        for arm in block["arms"]
    }
    actual = {(row["task_id"], row["repeat"], row["arm"]) for row in rows}
    complete = len(rows) == len(expected) and actual == expected
    usage_known = all(row["usage_known"] for row in rows)
    arms = sorted({row["arm"] for row in rows})
    summary: dict[str, object] = {
        "protocol": "patchloop.retrieval-agent-score.v1",
        "stage": config["stage"],
        "source_sha256": config.get("source_sha256"),
        "batch_status": "complete" if complete and usage_known else "incomplete",
        "expected_attempts": len(expected),
        "scored_attempts": len(rows),
        "unknown_usage_attempts": sum(not row["usage_known"] for row in rows),
        "total_known_cost_usd": sum(row["cost_usd"] or 0 for row in rows),
        "failure_reasons": dict(
            Counter(
                row.get("primary_failure_reason") or "unknown" for row in rows if not row["success"]
            )
        ),
        "by_arm": {
            arm: {
                "attempts": sum(row["arm"] == arm for row in rows),
                "successes": sum(row["arm"] == arm and row["success"] for row in rows),
                "false_certain_claims": sum(
                    row["arm"] == arm and row["false_certain_claim"] for row in rows
                ),
                "known_cost_usd": sum(row["cost_usd"] or 0 for row in rows if row["arm"] == arm),
            }
            for arm in arms
        },
    }
    if not complete or not usage_known:
        summary["decision"] = "evidence_insufficient_incomplete_batch"
    elif (
        config["stage"] == "development" and config.get("protocol_revision") == "runtime-repair-v4"
    ):
        from patchloop.evaluation.retrieval_runtime_repair import check_rows

        attempts = json.loads((run_directory / "results.json").read_text(encoding="utf-8"))
        try:
            gate = check_rows(attempts, config["schedule"], 5)
        except ValueError as exc:
            gate = {
                "internal_failures": sum(row.get("stop_batch", False) for row in attempts),
                "scorable_by_arm": {},
                "reason": str(exc),
            }
        rates = {
            arm: sum(sum(row["group_satisfied"]) for row in rows if row["arm"] == arm)
            / max(1, sum(len(row["group_satisfied"]) for row in rows if row["arm"] == arm))
            for arm in ("A", "B")
        }
        passed = (
            gate.get("internal_failures") == 0
            and all(gate["scorable_by_arm"].get(arm, 0) >= 5 for arm in ("A", "B"))
            and rates["B"] >= rates["A"]
        )
        summary["runtime_repair_gate"] = {
            **gate,
            "evidence_correctness_by_arm": rates,
            "passed": passed,
        }
        summary["selected_contrast"] = "A_B" if passed else None
        summary["decision"] = "eligible_for_authorized_E3" if passed else "stop_for_attribution"
        summary["statistical_claim"] = "observations from six paired development tasks only"
    elif config["stage"] == "development":

        def signal(baseline: str, candidate: str) -> bool:
            pairs = _paired(rows, baseline, candidate)
            if len(pairs) != len(config["schedule"]):
                return False
            base_success = sum(base["success"] for base, _ in pairs)
            candidate_success = sum(test["success"] for _, test in pairs)
            new_false = any(
                test["false_certain_claim"] and not base["false_certain_claim"]
                for base, test in pairs
            )
            ratios = _common_ratios(pairs, "input_tokens")
            return bool(
                candidate_success >= base_success
                and not new_false
                and (
                    candidate_success > base_success
                    or (
                        len(ratios) >= 3
                        and statistics.median(ratio for _, _, ratio in ratios) <= 0.80
                    )
                )
            )

        if "C" in arms and signal("B", "C"):
            summary["selected_contrast"] = "B_C"
        elif signal("A", "B"):
            summary["selected_contrast"] = "A_B"
        else:
            summary["selected_contrast"] = None
            summary["decision"] = "stop_real_calls_for_failure_attribution"
    else:
        baseline, candidate = ("A", "B") if set(arms) == {"A", "B"} else ("B", "C")
        pairs = _paired(rows, baseline, candidate)
        tasks = sorted({base["task_id"] for base, _ in pairs})
        if len(pairs) != 24 or len(tasks) != 12:
            summary["decision"] = "evidence_insufficient_unpaired"
        else:
            per_task = {
                task: [pair for pair in pairs if pair[0]["task_id"] == task] for task in tasks
            }
            differences = {
                task: sum(int(test["success"]) - int(base["success"]) for base, test in units) / 2
                for task, units in per_task.items()
            }
            rng = random.Random(304)
            draws = [
                statistics.mean(differences[rng.choice(tasks)] for _ in tasks)
                for _ in range(10_000)
            ]
            success_ci = _interval(draws)
            success_baseline = sum(base["success"] for base, _ in pairs)
            success_candidate = sum(test["success"] for _, test in pairs)
            token_ratios = _common_ratios(pairs, "input_tokens")
            task_token_ratios = {
                task: statistics.median(ratio for name, _, ratio in token_ratios if name == task)
                for task in {name for name, _, _ in token_ratios}
            }
            ratio_tasks = list(task_token_ratios)
            ratio_draws = (
                [
                    statistics.median(
                        task_token_ratios[rng.choice(ratio_tasks)] for _ in ratio_tasks
                    )
                    for _ in range(10_000)
                ]
                if task_token_ratios
                else []
            )
            ratio_ci = _interval(ratio_draws)
            cost_ratios = _common_ratios(pairs, "cost_usd")
            latency_ratios = _common_ratios(pairs, "elapsed_ms")
            improved = [task for task, delta in differences.items() if delta > 0]
            improved_repos = {per_task[task][0][0]["repository_id"] for task in improved}
            baseline_twice_candidate_zero = [
                task
                for task, units in per_task.items()
                if sum(base["success"] for base, _ in units) == 2
                and not any(test["success"] for _, test in units)
            ]
            new_false = any(
                test["false_certain_claim"] and not base["false_certain_claim"]
                for base, test in pairs
            )
            quality = bool(
                success_candidate - success_baseline >= 3
                and len(improved) >= 2
                and len(improved_repos) >= 2
            )
            efficient_repos = {repo for _, repo, ratio in token_ratios if ratio < 1}
            efficiency = bool(
                len(task_token_ratios) >= 6
                and statistics.median(task_token_ratios.values()) <= 0.80
                and len(efficient_repos) >= 2
                and cost_ratios
                and statistics.median(r for _, _, r in cost_ratios) <= 1.10
                and latency_ratios
                and statistics.median(r for _, _, r in latency_ratios) <= 1.10
            )
            eligible = bool(
                success_candidate >= success_baseline
                and not baseline_twice_candidate_zero
                and not new_false
                and (
                    (quality and success_ci is not None and success_ci[0] > 0)
                    or (efficiency and ratio_ci is not None and ratio_ci[1] < 1)
                )
            )
            summary.update(
                {
                    "baseline": baseline,
                    "candidate": candidate,
                    "paired_attempts": len(pairs),
                    "independent_tasks": len(tasks),
                    "baseline_successes": success_baseline,
                    "candidate_successes": success_candidate,
                    "paired_outcomes": {
                        "both_success": sum(
                            base["success"] and test["success"] for base, test in pairs
                        ),
                        "candidate_only": sum(
                            not base["success"] and test["success"] for base, test in pairs
                        ),
                        "baseline_only": sum(
                            base["success"] and not test["success"] for base, test in pairs
                        ),
                        "both_failed": sum(
                            not base["success"] and not test["success"] for base, test in pairs
                        ),
                    },
                    "paired_success_rate_difference": (success_candidate - success_baseline) / 24,
                    "paired_success_difference_ci95": success_ci,
                    "common_success_task_count": len(task_token_ratios),
                    "common_success_input_ratio_median": (
                        statistics.median(task_token_ratios.values()) if task_token_ratios else None
                    ),
                    "common_success_input_ratio_ci95": ratio_ci,
                    "quality_condition": quality,
                    "efficiency_condition": efficiency,
                    "baseline_twice_candidate_zero_tasks": baseline_twice_candidate_zero,
                    "new_false_certain_claim": new_false,
                    "decision": (
                        "candidate_warrants_further_development"
                        if eligible
                        else "targeted_followup_or_defer"
                    ),
                }
            )
    path = run_directory / "score-report.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "finalize", "report"])
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    run_directory = args.run_directory.resolve(strict=True)
    if args.action == "prepare":
        print(prepare(args.root.resolve(strict=True), run_directory))
    elif args.action == "finalize":
        print(finalize(run_directory))
    else:
        print(score_report(run_directory))


if __name__ == "__main__":
    main()
