"""Authorized default-baseline smoke: repeated compaction plus durable-response recovery."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from benchmarks.engineering_closeout_smoke import write_new
from patchloop.domain import Task, TaskBudget, TaskExecutionConfig
from patchloop.events import EventLogger
from patchloop.persistence import SQLiteStore
from patchloop.persistence_contracts import ProviderRequestRecord
from patchloop.providers.base import ProviderRequestPurpose
from patchloop.providers.config import CredentialResolver
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import ProviderBinding
from patchloop.providers.factory import ProviderFactory
from patchloop.providers.transport import HttpxTransport
from patchloop.runtime import AgentRuntime
from patchloop.tools import ReadFileTool, ToolContext, ToolGateway

FILES = [f"record-{i:02d}.txt" for i in range(1, 25)]


def scenario_files(scenario: str) -> list[str]:
    if scenario not in {"baseline", "task_local"}:
        raise ValueError("unknown smoke scenario")
    return FILES[:12] if scenario == "task_local" else FILES


def prepare_repository(repository: Path, scenario: str = "baseline") -> dict[str, str]:
    repository.mkdir(parents=True)
    paths = scenario_files(scenario)
    facts = {
        1: "初始配置:ttl_seconds=173。",
        2: "服务 owner=northgate。此 owner 后续保持不变。",
        6: "配置变更:ttl_seconds=211,取代旧值173。",
        len(paths): "审计结束标记:BASELINE-END-7429。",
    }
    for number, name in enumerate(paths, 1):
        rows = [f"记录 {number}。{facts.get(number, '本记录不变更服务配置。')}"]
        for j in range(32 if scenario == "task_local" else 72):
            digest = hashlib.sha256(f"baseline:{number}:{j}".encode()).hexdigest()[:20]
            rows.append(
                f"audit-row={j:02d} sample={digest} operation=read status=ok latency_ms={j + 3}"
                if scenario == "task_local"
                else f"Audit row {j:02d}, sample {digest}, read completed normally in {j + 3} ms."
            )
        rows.append(f"记录{name}已完整结束。")
        (repository / name).write_text("\n".join(rows), encoding="utf-8")
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in repository.iterdir()}


def make_task(
    repository: Path,
    binding: ProviderBinding,
    scenario: str = "baseline",
    soft_mid: int | None = None,
) -> Task:
    paths = scenario_files(scenario)
    return Task(
        id="harness-baseline-live",
        repository=str(repository),
        goal=(
            f"这是只读工程验收。请按以下顺序完整读取{len(paths)}个记录文件,每个模型轮次只调用一次 "
            "read_file,读取一个文件的完整内容;不要并行、跳过、重复读取或提前结束。\n"
            + ", ".join(paths)
            + "\n读完全部文件后,综合配置的变更,回答最终owner、ttl_seconds和结束标记。"
            "中间审计行无需逐条复述。只输出JSON:"
            '{"owner":"...","ttl_seconds":0,"final_marker":"..."}。'
            "不修改文件,不声称运行了测试。"
        ),
        # The task-local regression keeps the original small-window trigger conditions.
        budget=TaskBudget(
            max_context_tokens=8000 if scenario == "task_local" else 32000,
            max_steps=32,
            max_seconds=1200,
            max_cost_usd=1_000_000,
            max_input_tokens=2_000_000,
            max_output_tokens=262144,
        ),
        execution=TaskExecutionConfig(provider=binding, harness_summary_mid_units=soft_mid),
    )


class CaptureRuntime(AgentRuntime):
    """Observe requests and inject one test interruption after durable response commit."""

    capture_directory: Path
    interrupt_after_summary = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        new_calls = self._assembly.new_model_calls
        self._assembly.new_model_calls = lambda *a, **kw: self._capture_calls(new_calls(*a, **kw))

    def _capture_calls(self, calls):
        original_commit_response = calls.commit_response

        def commit_response(request_id, response):
            response = original_commit_response(request_id, response)
            saved = self.state_store.get_provider_request(request_id)
            if (
                self.interrupt_after_summary
                and saved.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION
            ):
                self.interrupt_after_summary = False
                write_new(
                    self.capture_directory.parent / "injected-interruption.json",
                    {
                        "request_id": request_id,
                        "response_sha256": saved.response_sha256,
                        "point": "response durable, before epoch commit",
                    },
                )
                raise KeyboardInterrupt("baseline smoke injected interruption")
            return response

        calls.commit_response = commit_response
        original_execute = calls.execute

        def execute(policy, request, admission_policy, *, emit):
            path = self.capture_directory / f"{request.request_id}.json"
            value = request.model_dump(mode="json")
            if path.exists():
                if json.loads(path.read_text()) != value:
                    raise ValueError("resume changed the frozen request")
            else:
                write_new(path, value)
            return original_execute(policy, request, admission_policy, emit=emit)

        calls.execute = execute
        return calls


def inspect(
    output: Path,
    task: Task,
    store: SQLiteStore,
    binding: ProviderBinding,
    before: dict,
    scenario: str = "baseline",
):
    paths_expected = scenario_files(scenario)
    events = EventLogger(output / "state/trace.jsonl").read()
    compactions = [e.data for e in events if e.type == "cache.epoch.rolled_over"]
    decisions = [e.data for e in events if e.type == "cache.compression.decision"]
    with sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True) as con:
        records = [
            ProviderRequestRecord.model_validate_json(row[0])
            for row in con.execute("SELECT payload_json FROM provider_requests ORDER BY created_at")
        ]
    captures = {
        r.request_id: json.loads((output / "requests" / f"{r.request_id}.json").read_text())
        for r in records
    }
    attempts = store.list_task_provider_attempts(task.id)
    prefix_checks, continuation_checks, retained_counts, generation_checks = [], [], [], []
    for index, record in enumerate(records):
        if record.response is not None:
            ContinuationCodec().validate_for_replay(
                record.response,
                binding=binding,
                binding_fingerprint=record.binding_fingerprint,
                response_sha256=record.response_sha256,
            )
        if record.purpose is not ProviderRequestPurpose.EPOCH_COMPRESSION:
            continue
        capture = captures[record.request_id]
        previous = next(
            (
                r
                for r in reversed(records[:index])
                if r.purpose is ProviderRequestPurpose.AGENT_STEP
            ),
            None,
        )
        prefix_checks.append(
            previous is not None
            and capture["messages"][:-1] == captures[previous.request_id]["messages"]
            and capture["tools"] == captures[previous.request_id]["tools"]
        )
        generation_checks.append(
            capture["max_output_tokens"] == binding.generation.max_output_tokens
        )
        following = next(
            (r for r in records[index + 1 :] if r.purpose is ProviderRequestPurpose.AGENT_STEP),
            None,
        )
        if following is None:
            continuation_checks.append(False)
            continue
        next_messages = captures[following.request_id]["messages"]
        summaries = [
            m for m in next_messages if m["content"].startswith("PATCHLOOP_EPOCH_SUMMARY_V1")
        ]
        continuation_checks.append(
            len(summaries) == 1 and following.epoch_generation > record.epoch_generation
        )
        old_tool_messages = [m for m in capture["messages"] if m["role"] == "tool"]
        retained_counts.append(sum(m in next_messages for m in old_tool_messages))
    steps = store.list_steps(task.id)
    calls = [c for s in steps for c in (s.model_response or {}).get("tool_calls", [])]
    paths = [c["arguments"].get("path") for c in calls if c["name"] == "read_file"]
    interruption_path = output / "injected-interruption.json"
    interrupted = json.loads(interruption_path.read_text()) if interruption_path.exists() else None
    checks = {
        "default_harness_selected": task.execution.append_only_optimization == "harness_v1"
        and task.execution.tiered_compaction is None,
        "completed": task.status.value == "completed",
        "multiple_compactions": task.report.context_compactions >= 2,
        "read_all_once_in_order": paths == paths_expected,
        "single_call_per_step": all(
            len((s.model_response or {}).get("tool_calls", [])) <= 1 for s in steps
        ),
        "no_failed_effects": len(store.list_effects(task.id)) == len(paths_expected)
        and all(e.status.value == "succeeded" for e in store.list_effects(task.id)),
        "compression_prefix_unchanged": bool(prefix_checks) and all(prefix_checks),
        "next_epoch_continues_with_one_summary": bool(continuation_checks)
        and all(continuation_checks),
        "recent_raw_tool_results_retained": bool(retained_counts)
        and all(n > 0 for n in retained_counts),
        "generation_budget_inherited": bool(generation_checks) and all(generation_checks),
        "response_recovery_no_resend": interrupted is not None
        and sum(a.request_id == interrupted["request_id"] for a in attempts) == 1,
        "requests_match_attempts": len(records) == len(attempts) == task.report.provider_requests,
        "usage_reported": task.report.unknown_usage_attempts == 0
        and task.report.unknown_model_usage_calls == 0,
        "source_unchanged": all(
            hashlib.sha256((output / "repo" / p).read_bytes()).hexdigest() == h
            for p, h in before.items()
        ),
    }
    if scenario == "task_local":
        # A full tool group can exceed the 16% tail cap in an 8k window; zero retained
        # groups is valid. Tail retention itself already passed its dedicated smoke.
        checks.pop("recent_raw_tool_results_retained")
        checkpoint = store.get_checkpoint(task.id)
        checks.update(
            {
                "task_local_policy_survives_resume": checkpoint.memory_manager is not None
                and checkpoint.memory_manager.memory_policy == "task_local_v1",
                "no_semantic_writes": task.report.semantic_facts_created == 0
                and task.report.semantic_facts_superseded == 0
                and not any(r.kind.value == "semantic" for r in store.memory.list_records(task.id)),
                "no_invalidation_backlog": checkpoint.memory_publication_state is not None
                and not checkpoint.memory_publication_state.invalidated_values
                and all(d["rebase_observation"]["invalidation_count"] == 0 for d in decisions),
                "no_snapshot_budget_block": all(
                    "memory_snapshot_limit_exceeded" not in d["rebase_observation"]["constraints"]
                    for d in decisions
                ),
            }
        )
    if task.execution.harness_summary_mid_units is not None:
        from patchloop.context import ContextEngine
        from patchloop.prompt_cache.epoch import SUMMARY_PREFIX, validate_compression_summary
        from patchloop.providers import ModelMessage

        publication_checks = []
        for record in records:
            if record.purpose is not ProviderRequestPurpose.EPOCH_COMPRESSION:
                continue
            rolled = next((e for e in compactions if e["request_id"] == record.request_id), None)
            if rolled is None or record.response is None:
                publication_checks.append(False)
                continue
            body = validate_compression_summary(
                json.dumps(json.loads(record.response.content)["summary"], ensure_ascii=False),
                max_summary_tokens=rolled["soft_tier"]["hard_summary_limit"],
            )
            expected = SUMMARY_PREFIX + body
            following = next(
                (
                    r
                    for r in records[records.index(record) + 1 :]
                    if r.purpose is ProviderRequestPurpose.AGENT_STEP
                ),
                None,
            )
            publication_checks.append(
                following is not None
                and any(
                    m["content"] == expected for m in captures[following.request_id]["messages"]
                )
                and rolled["soft_tier"]["publication_units"]
                == ContextEngine.estimate_message(ModelMessage(role="system", content=expected))
            )
        checks.update(
            {
                "soft_overrun_observed_and_published": any(
                    e.get("soft_tier", {}).get("exceeded_selected") for e in compactions
                ),
                "inner_summary_passes_hard_cap_and_reaches_next_request": bool(publication_checks)
                and all(publication_checks),
                "no_compression_rejections": not any(
                    e.type == "cache.compression.rejected" for e in events
                ),
            }
        )
    try:
        answer = json.loads(task.report.summary)
    except ValueError:
        answer = None
    return {
        "scenario": scenario,
        "passed": all(checks.values()),
        "checks": checks,
        "failed_checks": [k for k, v in checks.items() if not v],
        "compactions": task.report.context_compactions,
        "retained_tool_messages_per_epoch": retained_counts,
        "requests": task.report.provider_requests,
        "input_tokens": task.report.input_tokens,
        "output_tokens": task.report.output_tokens,
        "actual_billing": "unknown",
        "fixture_answer_matches": answer
        == {
            "owner": "northgate",
            "ttl_seconds": 211,
            "final_marker": "BASELINE-END-7429",
        },
        "requested_answer_values_match": isinstance(answer, dict)
        and all(
            answer.get(k) == v
            for k, v in {
                "owner": "northgate",
                "ttl_seconds": 211,
                "final_marker": "BASELINE-END-7429",
            }.items()
        ),
        "semantic_review": "not_reviewed; exact fixture answer is a narrow mechanical check",
        "compression_events": compactions,
        "trigger_decisions": [
            {
                k: d.get(k)
                for k in (
                    "action",
                    "reason",
                    "candidate_input_tokens",
                    "soft_limit",
                    "ordinary_limit",
                    "summary_target_tokens",
                )
            }
            for d in decisions
        ],
    }


def run(
    binding: ProviderBinding,
    env_file: Path,
    output: Path,
    scenario: str = "baseline",
    soft_mid: int | None = None,
):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    before = prepare_repository(output / "repo", scenario)
    task = make_task(output / "repo", binding, scenario, soft_mid)
    write_new(
        output / "frozen.json",
        {
            "task": task.model_dump(mode="json"),
            "scenario": scenario,
            "source_hashes": before,
            "purpose": (
                "soft-tier overrun publication engineering smoke only"
                if soft_mid is not None
                else "default compaction baseline engineering smoke only"
            ),
            "pricing_note": "Inherited synthetic reservation rates are NOT actual billing.",
        },
    )
    (output / "state").mkdir()
    (output / "requests").mkdir()
    store = SQLiteStore(output / "state/state.sqlite")
    credential = CredentialResolver().resolve(binding, env_file=env_file)

    def runtime(interrupt):
        provider = ProviderFactory().create(
            binding,
            HttpxTransport(
                binding.base_url,
                credential=credential,
                config=binding.transport,
            ),
        )
        result = CaptureRuntime(
            provider,
            ToolGateway(ToolContext(output / "repo"), [ReadFileTool()]),
            EventLogger(output / "state/trace.jsonl"),
            store,
        )
        result.capture_directory = output / "requests"
        result.interrupt_after_summary = interrupt
        return result

    print("Starting one real task with a single controlled recovery boundary.", flush=True)
    try:
        result = runtime(True).run(task)
    except KeyboardInterrupt:
        if not (output / "injected-interruption.json").exists():
            raise
        print(
            "Summary persisted; resuming from saved response without a second model call.",
            flush=True,
        )
        result = runtime(False).resume(store.get_task(task.id), store.get_checkpoint(task.id))
    write_new(output / "task-result.json", result.model_dump(mode="json"))
    report = inspect(output, result, store, binding, before, scenario)
    write_new(output / "engineering-checks.json", report)
    print(json.dumps(report, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scenario", choices=["baseline", "task_local"], default="baseline")
    parser.add_argument("--soft-mid", type=int)
    parser.add_argument("--execute-authorized", action="store_true")
    args = parser.parse_args()
    binding = ProviderBinding.model_validate_json(args.binding.read_text())
    if not args.execute_authorized:
        parser.error("explicit --execute-authorized is required")
    if binding.profile_id != "local-openai" or binding.model != "gpt-6.1-sol":
        parser.error("this smoke is frozen to local-openai/gpt-6.1-sol")
    run(binding, args.env_file, args.output, args.scenario, args.soft_mid)


if __name__ == "__main__":
    main()
