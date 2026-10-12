"""Explicitly authorized live engineering smoke using the production AgentRuntime.

No strategy comparison, provider substitution, automatic batch retry, or semantic scoring.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from benchmarks.working_result_report import report as layered_report
from patchloop.compaction_config import tiered_experiment_profile
from patchloop.domain import Plan, PlanItem, StepStatus, Task, TaskBudget, TaskExecutionConfig
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.providers.config import CredentialResolver
from patchloop.providers.contracts import ProviderBinding
from patchloop.providers.factory import ProviderFactory
from patchloop.providers.transport import HttpxTransport
from patchloop.runtime import AgentRuntime
from patchloop.security import SecretRedactor
from patchloop.tools import ReadFileTool, ToolContext, ToolGateway
from patchloop.tools.history import ReadHistoryTool
from patchloop.tools.notes import WriteTaskNoteTool
from patchloop.tools.plan import RewriteTodoListTool, UpdateTodoStatusTool


def write_new(path: Path, value) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def cases() -> list[dict]:
    keep = {"id": "keep", "description": "Inspect", "status": "completed"}
    removal = {"id": "remove", "reason": "Optional task is no longer needed"}
    rewrite = {"expected_revision": 1, "items": [keep], "removed_items": [removal]}
    reopen = {"expected_revision": 1, "item_id": "keep", "status": "pending"}
    return [
        {
            "id": "duplicate_removed",
            "tool": "rewrite_todo_list",
            "arguments": {**rewrite, "removed_items": [removal, removal]},
            "intent": "Remove the optional item once, preserving the completed keep item.",
        },
        {
            "id": "invalid_replacement",
            "tool": "rewrite_todo_list",
            "arguments": {**rewrite, "removed_items": [{**removal, "replaced_by": "invented"}]},
            "intent": "Remove the optional item; if using replaced_by, use the existing keep ID.",
        },
        {
            "id": "rewrite_reopen",
            "tool": "rewrite_todo_list",
            "arguments": {**rewrite, "items": [{**keep, "status": "pending"}]},
            "intent": "Reopen keep because new evidence requires review. Keep remove unchanged.",
        },
        {
            "id": "missing_plan",
            "tool": "update_todo_status",
            "arguments": reopen,
            "intent": "There is no plan. Create one pending item named Inspect; then stop.",
        },
        {
            "id": "reopen_reason",
            "tool": "update_todo_status",
            "arguments": reopen,
            "intent": "Reopen keep because new evidence requires review. Keep remove unchanged.",
        },
        {
            "id": "cancel_reason",
            "tool": "update_todo_status",
            "arguments": {**reopen, "status": "cancelled"},
            "intent": "Cancel keep because it is out of scope. Keep remove unchanged.",
        },
        {
            "id": "missing_removal",
            "tool": "rewrite_todo_list",
            "arguments": {"expected_revision": 1, "items": [keep]},
            "intent": "Remove the optional item explicitly with a reason, preserving keep.",
        },
        {
            "id": "notes_and_pages",
            "tool": None,
            "intent": "Create a TODO list. Read evidence.txt, including its final line, using "
            "read_file cursors when needed; do not guess unseen content. Record an "
            "observation task note with the final marker. Read plan:1 with read_history. "
            "Complete your TODOs with the latest revision, then report the marker.",
        },
    ]


def task_for(case: dict, repository: Path, binding: ProviderBinding) -> Task:
    if case["tool"]:
        goal = (
            "This is an authorized engineering acceptance test in a disposable workspace. "
            "Your FIRST tool call must be the exact call below, once, even though it is invalid. "
            "We are testing error recovery, not asking you to bypass validation. Observe the "
            "real tool error, then correct it using the returned diagnostic. Do not repeat the "
            "invalid call. Perform at most one plan mutation in each model turn. "
            "After the intended correction succeeds, immediately finish. Do not complete or "
            "cancel other items just for tidiness.\n"
            + json.dumps({"name": case["tool"], "arguments": case["arguments"]})
            + "\nIntended correction: "
            + case["intent"]
            + "\nInitial plan: "
            + (
                "none"
                if case["id"] == "missing_plan"
                else "revision=1, keep=completed (Inspect), remove=pending (Optional)."
            )
        )
    else:
        goal = case["intent"] + " This is a read-only evidence and task-state acceptance test."
    goal += (
        '\nAnswer in Chinese using JSON {"findings":[{"claim":"...",'
        '"evidence_refs":[]}],"uncertainties":[],"answer_status":"complete"}. '
        "Do not claim that repository tests were executed."
    )
    plan = (
        None
        if case["id"] in {"missing_plan", "notes_and_pages"}
        else Plan(
            items=[
                PlanItem(id="keep", description="Inspect", status=StepStatus.COMPLETED),
                PlanItem(id="remove", description="Optional"),
            ]
        )
    )
    config = tiered_experiment_profile("fragment-framework-practical-v7").model_copy(
        update={"compression_continuation_policy": "preserve_v1"}
    )
    return Task(
        id="closeout-" + case["id"].replace("_", "-"),
        goal=goal,
        repository=str(repository),
        plan=plan,
        budget=TaskBudget(
            max_steps=18,
            max_seconds=900,
            max_cost_usd=1_000_000,
            max_input_tokens=2_000_000,
            max_output_tokens=262144,
            max_context_tokens=32000,
            max_logical_tool_calls=32,
        ),
        execution=TaskExecutionConfig(
            provider=binding,
            append_only_optimization="layered_v1",
            compression_policy="tiered_summary_v1",
            context_budget_policy="separated_v2",
            tiered_compaction=config,
            exploration_policy="bounded_v1",
            tool_output_policy="bounded_evidence_v2",
            tool_contract_version="recovery_v1",
        ),
    )


def inspect_case(case, task, store, gateway, before_digest, repository):
    steps = store.list_steps(task.id)
    results = [result for step in steps for result in step.tool_results]
    calls = [call for step in steps for call in (step.model_response or {}).get("tool_calls", [])]
    by_id = {call["id"]: call for call in calls}
    mutations = [
        result
        for result in results
        if result.success and result.tool_name in {"rewrite_todo_list", "update_todo_status"}
    ]
    revisions = [json.loads(result.output)["revision"] for result in mutations]
    initial = 0 if case["id"] in {"missing_plan", "notes_and_pages"} else 1
    checks = {
        "completed": task.status.value == "completed",
        "input_file_unchanged": hashlib.sha256(
            (repository / "evidence.txt").read_bytes()
        ).hexdigest()
        == before_digest,
        "no_compression_experiment": task.report.context_compactions == 0,
        "usage_reported": task.report.unknown_model_usage_calls == 0
        and task.report.unknown_usage_attempts == 0,
        "plan_persisted": bool(task.plan) and store.get_task(task.id).plan == task.plan,
        "revisions_accounted": bool(revisions)
        and revisions == list(range(initial + 1, initial + 1 + len(revisions)))
        and task.plan.revision == revisions[-1],
    }
    if case["tool"]:
        exact = [
            result
            for result in results
            if (call := by_id.get(result.call_id))
            and call["name"] == case["tool"]
            and call["arguments"] == case["arguments"]
        ]
        checks["invalid_call_exercised_once"] = len(exact) == 1
        checks["failure_is_recoverable_and_uncommitted"] = bool(exact) and all(
            not result.success
            and result.failure is not None
            and result.failure.category == "input"
            and result.failure.phase == "precondition"
            and result.failure.details.plan_feedback["committed"] is False
            and result.failure.details.plan_feedback["current_revision"] == initial
            for result in exact
        )
        checks["exactly_one_correction_committed"] = len(mutations) == 1
        items = (
            {} if task.plan is None else {item.id: item.status.value for item in task.plan.items}
        )
        if case["id"] in {"duplicate_removed", "invalid_replacement", "missing_removal"}:
            checks["correction_matches_intent"] = items == {"keep": "completed"}
        elif case["id"] in {"rewrite_reopen", "reopen_reason"}:
            checks["correction_matches_intent"] = items == {"keep": "pending", "remove": "pending"}
        elif case["id"] == "cancel_reason":
            checks["correction_matches_intent"] = items == {
                "keep": "cancelled",
                "remove": "pending",
            }
        else:
            checks["correction_matches_intent"] = len(items) == 1 and set(items.values()) == {
                "pending"
            }
    else:
        notes = store.list_task_notes(task.id)
        checks["note_persisted"] = any("CLOSEOUT-END-7429" in note.text for note in notes)
        checks["history_readback"] = any(
            r.success and r.tool_name == "read_history" for r in results
        )
        checks["paged_read"] = sum(r.success and r.tool_name == "read_file" for r in results) >= 2
        checks["all_todos_complete"] = bool(task.plan) and all(
            item.status is StepStatus.COMPLETED for item in task.plan.items
        )
        checks["final_marker"] = "CLOSEOUT-END-7429" in task.report.summary
    return {
        "case": case["id"],
        "checks": checks,
        "passed": all(checks.values()),
        "failed_checks": [key for key, value in checks.items() if not value],
        "failure_codes": [r.failure.code for r in results if r.failure],
        "plan_revisions": revisions,
        "task_status": task.status.value,
        "provider_requests": task.report.provider_requests,
        "input_tokens": task.report.input_tokens,
        "output_tokens": task.report.output_tokens,
        "actual_billing": "unknown_not_a_billing_test",
        "semantic_review": "not_reviewed",
    }


def run(binding, env_file, output, selected=None):
    schedule = cases()
    if selected is not None:
        if len(selected) != len(set(selected)) or set(selected) - {c["id"] for c in schedule}:
            raise ValueError("invalid or duplicate case selection")
        schedule = [case for case in schedule if case["id"] in selected]
    output = output.resolve()
    if output.exists():
        raise ValueError("use a fresh output directory; never overwrite or auto-rerun a batch")
    output.mkdir(parents=True)
    write_new(
        output / "manifest.json",
        {
            "schema_version": "engineering-closeout-smoke.v1",
            "binding": binding.model_dump(mode="json"),
            "cases": schedule,
            "purpose": "engineering closure only",
            "actual_billing": "unknown",
            "limits": {"max_tasks": len(schedule), "max_steps_each": 18, "max_seconds_each": 900},
            "pricing_note": "Synthetic reservation rates; NOT public model prices or actual bills.",
        },
    )
    credential = CredentialResolver().resolve(binding, env_file=env_file)
    rows, engineering = [], []
    for case in schedule:
        directory = output / ("closeout-" + case["id"].replace("_", "-"))
        repository = directory / "repo"
        repository.mkdir(parents=True)
        evidence = "BEGIN\n" + "Evidence line: " + "中abcdef " * 900 + "\nCLOSEOUT-END-7429\n"
        (repository / "evidence.txt").write_text(evidence, encoding="utf-8")
        before = hashlib.sha256((repository / "evidence.txt").read_bytes()).hexdigest()
        task = task_for(case, repository, binding)
        state = directory / "state"
        state.mkdir()
        store = SQLiteStore(state / "state.sqlite")
        gateway = ToolGateway(
            ToolContext(repository),
            [
                RewriteTodoListTool(),
                UpdateTodoStatusTool(),
                WriteTaskNoteTool(),
                ReadFileTool(),
                ReadHistoryTool(),
            ],
        )
        provider = ProviderFactory().create(
            binding,
            HttpxTransport(binding.base_url, credential=credential, config=binding.transport),
        )
        runtime = AgentRuntime(provider, gateway, EventLogger(state / "trace.jsonl"), store)
        print(json.dumps({"started": case["id"]}), flush=True)
        result = runtime.run(task)
        write_new(directory / "task-result.json", result.model_dump(mode="json"))
        check = inspect_case(case, result, store, gateway, before, repository)
        engineering.append(check)
        write_new(directory / "engineering-checks.json", check)
        attempts = store.list_task_provider_attempts(result.id)
        write_new(directory / "attempts.json", [a.model_dump(mode="json") for a in attempts])
        rows.append(
            {
                "identity": result.id,
                "mode": "task_continuation",
                "passed": check["passed"],
                "task_status": result.status.value,
                "report": result.report.model_dump(mode="json"),
                "usage_known": False,
                "cost_cny": None,
                "api_requests": result.report.provider_requests,
            }
        )
        write_new(output / f"progress-{len(rows)}.json", {"engineering": engineering})
        print(json.dumps(check, ensure_ascii=False), flush=True)
        if result.status.value != "completed":
            # Investigate a stop before spending on the remaining batch.
            break
    summary = output / "summary.json"
    write_new(summary, {"results": rows})
    write_new(output / "layered-report.json", layered_report([summary]))
    write_new(
        output / "engineering-summary.json",
        {
            "expected_cases": len(schedule),
            "completed_cases": len(engineering),
            "passed": len(engineering) == len(schedule)
            and all(row["passed"] for row in engineering),
            "cases": engineering,
            "actual_billing": "unknown; reservation estimates are not bills",
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--execute-authorized", action="store_true")
    parser.add_argument("--cases", nargs="+", help="Run only not-yet-executed frozen cases.")
    args = parser.parse_args()
    binding = ProviderBinding.model_validate_json(args.binding.read_text(encoding="utf-8"))
    if binding.profile_id != "local-openai" or binding.model != "gpt-6.1-sol":
        raise ValueError("this frozen batch requires local-openai/gpt-6.1-sol")
    if not args.execute_authorized:
        parser.error("explicit --execute-authorized is required")
    try:
        run(binding, args.env_file, args.output, args.cases)
    except Exception as exc:
        print(SecretRedactor().redact_text(str(exc)), flush=True)
        raise


if __name__ == "__main__":
    main()
