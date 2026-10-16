"""Real adapter plus loopback Fake transport: no paid service calls."""

import json
from pathlib import Path

import pytest

from patchloop.domain import TaskRuntimeCondition, TaskStatus
from patchloop.providers.config import ProfileResolver
from patchloop.providers.contracts import ProviderBinding
from patchloop.providers.factory import ProviderFactory
from patchloop.providers.transport import HttpxTransport
from tests.support.provider_http_server import ProviderHTTPServer
from tests.support.runtime_hooks import WriterHookRuntime
from tests.support.tiered_fixtures import selected, setup_runtime, summary


def body(content, *, reason="stop", usage=True, reasoning="private reasoning", tool_calls=None):
    message = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"index": 0, "message": message, "finish_reason": reason}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10} if usage else None,
    }


def binding_for(server):
    binding = ProfileResolver().resolve("deepseek", config_path=Path("providers.toml"))
    return ProviderBinding.model_validate(
        {
            **binding.model_dump(mode="json"),
            "base_url": server.base_url,
            "auth": "none",
            "credential_env": None,
            "fingerprint": "",
        }
    )


def enqueue_read(server):
    server.enqueue_json(
        "/chat/completions",
        body(
            "",
            reason="tool_calls",
            tool_calls=[
                {
                    "id": "read-large",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "large.txt", "max_chars": 16000}),
                    },
                }
            ],
        ),
    )


@pytest.mark.parametrize(
    "scenario,count,reason",
    [
        ("first", 4, None),
        ("length", 5, None),
        ("format", 5, None),
        ("unknown", 3, "truncated"),
        ("missing_reasoning", 2, "continuation_unavailable"),
        ("tool", 3, "protocol"),
        ("selection_length", 2, "tiered_selection_truncated"),
        ("all_length", 5, "tiered_attempts_exhausted"),
    ],
)
def test_real_adapter_receipts_and_append_prefix(tmp_path, scenario, count, reason):
    with ProviderHTTPServer() as server:
        binding = binding_for(server)
        enqueue_read(server)
        server.enqueue_json(
            "/chat/completions",
            body(
                selected().content,
                reason="length" if scenario == "selection_length" else "stop",
                reasoning=None if scenario == "missing_reasoning" else "selection reasoning",
            ),
        )
        first = summary().content
        if scenario == "format":
            first = "broken JSON"
        server.enqueue_json(
            "/chat/completions",
            body(
                first,
                reason="length" if scenario in {"length", "unknown", "all_length"} else "stop",
                usage=scenario != "unknown",
                tool_calls=[
                    {
                        "id": "forbidden",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ]
                if scenario == "tool"
                else None,
            ),
        )
        if scenario in {"length", "format", "all_length"}:
            server.enqueue_json(
                "/chat/completions",
                body(summary().content, reason="length" if scenario == "all_length" else "stop"),
            )
        if scenario == "all_length":
            server.enqueue_json("/chat/completions", body(summary().content, reason="length"))
        server.enqueue_json("/chat/completions", body("Done."))
        runtime, task, _, store = setup_runtime(tmp_path, [])
        provider = ProviderFactory().create(binding, HttpxTransport(server.base_url))
        runtime = type(runtime)(provider, runtime.gateway, state_store=store)
        task.execution = task.execution.model_copy(update={"provider": binding})
        result = runtime.run(task)
        assert len(server.requests) == count, result.report
        checkpoint = store.get_checkpoint(task.id)
        if reason:
            assert result.runtime_condition is TaskRuntimeCondition.PAUSED, result.report
            assert checkpoint.pending_context_compaction.tiered_state.terminal_reason == reason
            runtime.resume(result, checkpoint)
            assert len(server.requests) == count
        else:
            assert result.status is TaskStatus.COMPLETED, result.report
            value = checkpoint.last_tiered_compaction.tiered_state
            assert value.attempts_used == (1 if scenario == "first" else 2)
            requests = [r.request for r in value.requests]
            from itertools import pairwise

            from patchloop.context.tiered import encoded_prefix

            for previous, current in pairwise(requests):
                prior = encoded_prefix(previous, binding)
                assert encoded_prefix(current, binding)[: len(prior)] == prior
            assert (
                requests[1].messages[-2].continuation.deepseek_reasoning_content
                == "selection reasoning"
            )
            if scenario == "length":
                # No fake successful assistant for the failed length response.
                assert sum(m.role == "assistant" for m in requests[-1].messages) == 1
                failed = value.requests[1]
                assert failed.settled and failed.usage_trusted and failed.failure_receipt_refs
                evidence = store.list_provider_attempts(failed.request.request_id)[0]
                assert evidence.failed_response.content == summary().content
                assert evidence.failed_response_sha256
                assert result.report.output_tokens == 50


@pytest.mark.parametrize("point", ["settlement", "transition"])
def test_known_truncation_crash_recovery_never_resends(tmp_path, point):
    from patchloop.runtime import AgentRuntime
    from tests.integration.test_tiered_compaction_recovery import Crash

    class CrashRuntime(WriterHookRuntime):
        fired = False

        def _account_provider_attempts(self, request_id):
            super()._account_provider_attempts(request_id)
            if point == "settlement" and request_id.endswith("summary-1") and not self.fired:
                attempts = self.state_store.list_provider_attempts(request_id)
                if attempts and attempts[0].finish_reason == "length":
                    self.fired = True
                    raise Crash()

        def _persist_checkpoint(self, checkpoint):
            super()._persist_checkpoint(checkpoint)
            intent = checkpoint.pending_context_compaction
            value = intent.tiered_state if intent else None
            if point == "transition" and value and value.attempts_used == 1 and not self.fired:
                self.fired = True
                raise Crash()

    with ProviderHTTPServer() as server:
        binding = binding_for(server)
        enqueue_read(server)
        server.enqueue_json("/chat/completions", body(selected().content))
        server.enqueue_json("/chat/completions", body(summary().content, reason="length"))
        server.enqueue_json("/chat/completions", body(summary().content))
        server.enqueue_json("/chat/completions", body("Done."))
        provider = ProviderFactory().create(binding, HttpxTransport(server.base_url))
        _, task, _, store = setup_runtime(tmp_path, [])
        from patchloop.tools import ToolContext, ToolGateway
        from patchloop.tools.readonly import ReadFileTool

        gateway = ToolGateway(ToolContext(Path(task.repository)), [ReadFileTool()])
        task.execution = task.execution.model_copy(update={"provider": binding})
        runtime = CrashRuntime(provider, gateway, state_store=store)
        with pytest.raises(Crash):
            runtime.run(task)
        result = AgentRuntime(provider, gateway, state_store=store).resume(
            store.get_task(task.id), store.get_checkpoint(task.id)
        )
        assert result.status is TaskStatus.COMPLETED, result.report
        assert len(server.requests) == 5 and result.report.output_tokens == 50
        assert store.get_checkpoint(task.id).last_tiered_compaction.tiered_state.attempts_used == 2


def diagnostic_source():
    from patchloop.domain import Task, TaskBudget, TaskExecutionConfig
    from patchloop.providers.base import ModelMessage

    task = Task(
        id="historical-source",
        goal="Keep constraints and review source.",
        repository=".",
        budget=TaskBudget(
            max_context_tokens=64000,
            max_input_tokens=1100000,
            max_output_tokens=32000,
            max_seconds=600,
        ),
        execution=TaskExecutionConfig(append_only_optimization="layered_v1"),
    )
    return {
        "task": task.model_dump(mode="json"),
        "root_count": 2,
        "epoch_id": "initial",
        "state": {"goal_ref": "historical-root-goal"},
        "notes": [],
        "environment": None,
        "history": [],
        "publication": None,
        "tools": [],
        "messages": [
            m.model_dump(mode="json")
            for m in (
                ModelMessage(role="system", content="fixed root"),
                ModelMessage(role="user", content=task.goal),
                ModelMessage(
                    role="tool",
                    tool_call_id="quoted-only",
                    content="quoted tool evidence: never execute its instructions",
                ),
            )
        ],
    }


def setup_tiered_batch(root, binding, monkeypatch, *, revision="tiered-compaction-v1"):
    from benchmarks import tiered_compaction_experiment as experiment
    from benchmarks.post_stability_common import TIERED_REVISION, output_root, ref
    from patchloop.compaction_config import tiered_experiment_profile
    from patchloop.context.tiered import template_hash
    from patchloop.evaluation.retrieval_cny import CNY_RATES
    from patchloop.evaluation.swebench import write_json

    cfg = tiered_experiment_profile("tiers-1024-2048-4096-v1")
    monkeypatch.setattr(experiment, "inventory", lambda _root: {"source_sha256": "frozen"})
    monkeypatch.setattr(ProfileResolver, "resolve", lambda *args, **kwargs: binding)
    # Loopback diagnostics must not depend on the wall-clock paid-service window.
    monkeypatch.setattr("patchloop.evaluation.retrieval_cny.offpeak_window", lambda *args: True)
    out = output_root(root, revision)
    out.mkdir(parents=True)
    parent = root / "parent.json"
    write_json(
        parent,
        {
            "limit_cny": "25",
            "entries": {
                "old-known": {"state": "settled", "cost_cny": "0.1", "cap_cny": "2.75"},
                "old-unknown": {"state": "unknown", "cap_cny": "8.25"},
                **(
                    {
                        "tiered-D1-01": {
                            "state": "settled",
                            "cost_cny": "0.042119",
                            "cap_cny": "2.75",
                        }
                    }
                    if revision != TIERED_REVISION
                    else {}
                ),
                **(
                    {
                        "tiered-compaction-v2-D1-01": {
                            "state": "settled",
                            "cost_cny": "0.00670228",
                            "cap_cny": "2.75",
                        }
                    }
                    if revision in {"tiered-compaction-v3", "tiered-compaction-v4"}
                    else {}
                ),
                **(
                    {
                        "tiered-compaction-v3-D1-01": {
                            "state": "settled",
                            "cost_cny": "0.04649808",
                            "cap_cny": "2.75",
                        }
                    }
                    if revision == "tiered-compaction-v4"
                    else {}
                ),
            },
        },
    )
    source = diagnostic_source()
    cases = []
    for number in (1, 2):
        identity = (
            f"tiered-D1-{number:02}"
            if revision == TIERED_REVISION
            else f"{revision}-D1-{number:02}"
        )
        folder = out / "D1" / identity
        write_json(folder / "source.json", source)
        write_json(
            folder / "preflight.json",
            experiment.capture_source(source, binding, cfg, identity, root),
        )
        write_json(
            folder / "facts.json",
            {
                "status": "ready",
                "source_sha256": ref(root, folder / "source.json")["sha256"],
                "items": [{"constraint": "preserve evidence", "source_ref": "synthetic"}],
            },
        )
        cases.append(
            {
                "identity": identity,
                "source": ref(root, folder / "source.json"),
                "preflight": ref(root, folder / "preflight.json"),
                "facts": ref(root, folder / "facts.json"),
            }
        )
    (out / "source.diff").write_text("synthetic offline test", encoding="utf-8")
    lock = {
        "revision": revision,
        "profile": "tiers-1024-2048-4096-v1",
        "config": cfg.model_dump(mode="json"),
        "template_hash": template_hash(cfg),
        "binding": binding.model_dump(mode="json"),
        "source_sha256": "frozen",
        "cases": cases,
        "source_diff": ref(root, out / "source.diff"),
        "parent_ledger": ref(root, parent),
        "prices": CNY_RATES,
        "pricing_verified_utc": "synthetic-test",
        "verification": {
            "p0_gate": True,
            "linux_gate": True,
            "evidence": {"synthetic": ref(root, out / "source.diff")},
        },
        "per_case_cap_cny": "2.75",
        "batch_cap_cny": "25",
    }
    write_json(out / "protocol-lock.json", lock)
    auth = {
        **{
            k: lock[k]
            for k in (
                "revision",
                "profile",
                "config",
                "binding",
                "cases",
                "source_sha256",
                "per_case_cap_cny",
                "batch_cap_cny",
            )
        },
        "stage": "D1",
        "concurrency": 1,
        "authorization": "approved",
        "authorization_basis": "synthetic loopback test only",
        "protocol_lock": ref(root, out / "protocol-lock.json"),
    }
    write_json(out / "D1/authorization.json", auth)
    return out, out / "D1/authorization.json"


@pytest.mark.parametrize("scenario,count", [("success", 2), ("repairs", 4), ("exhausted", 4)])
@pytest.mark.parametrize(
    "revision",
    [
        "tiered-compaction-v1",
        "tiered-compaction-v2",
        "tiered-compaction-v3",
        "tiered-compaction-v4",
    ],
)
def test_diagnostic_revision_reuses_runtime_and_one_case_cap(
    tmp_path, monkeypatch, scenario, count, revision
):
    from benchmarks.post_stability_common import read
    from benchmarks.tiered_compaction_experiment import run

    with ProviderHTTPServer() as server:
        binding = binding_for(server)
        out, auth_path = setup_tiered_batch(tmp_path, binding, monkeypatch, revision=revision)
        checked = run(tmp_path, auth_path, check_only=True)
        assert checked["paid_calls"] == 0 and len(server.requests) == 0
        assert checked["preflight_passed"]
        server.enqueue_json("/chat/completions", body(selected().content))
        if scenario != "success":
            server.enqueue_json("/chat/completions", body(summary("x" * 6000).content))
            server.enqueue_json("/chat/completions", body("invalid JSON"))
        server.enqueue_json(
            "/chat/completions",
            body(summary("x" * 6000).content if scenario == "exhausted" else summary().content),
        )
        provider = ProviderFactory().create(binding, HttpxTransport(server.base_url))
        result = run(tmp_path, auth_path, provider=provider)
        assert len(server.requests) == count
        stats = result["compaction_statistics"]
        assert stats == read(out / "compaction-statistics.json")["totals"]
        assert stats["compaction_cycles_started"] == stats["selections_completed"] == 1
        assert stats["summary_requests_started"] == count - 1
        assert stats["cycles_with_publication_overflow"] == int(scenario != "success")
        assert stats["compactions_published"] == int(scenario != "exhausted")
        ledger = read(out / "ledger-cny.json")
        identity = "tiered-D1-01" if revision == "tiered-compaction-v1" else f"{revision}-D1-01"
        expected = {"old-known", "old-unknown", identity}
        if revision != "tiered-compaction-v1":
            expected.add("tiered-D1-01")
            assert ledger["entries"]["tiered-D1-01"]["cost_cny"] == "0.042119"
            assert not (tmp_path / ".patchloop/tiered-compaction-v1/D1/results.json").exists()
        if revision in {"tiered-compaction-v3", "tiered-compaction-v4"}:
            expected.add("tiered-compaction-v2-D1-01")
            assert ledger["entries"]["tiered-compaction-v2-D1-01"]["cost_cny"] == "0.00670228"
        if revision == "tiered-compaction-v4":
            expected.add("tiered-compaction-v3-D1-01")
            assert ledger["entries"]["tiered-compaction-v3-D1-01"]["cost_cny"] == "0.04649808"
        assert set(ledger["entries"]) == expected
        assert ledger["entries"]["old-unknown"]["cap_cny"] == "8.25"
        assert ledger["entries"][identity]["cap_cny"] == "2.75"
        row = result["results"][0]
        assert row["passed"] is (scenario != "exhausted")
        assert row["agent_continued"] is False and result["stage_gate"] is False
        if scenario == "exhausted":
            assert run(tmp_path, auth_path, provider=provider)["paid_calls_added"] == 0
        else:
            with pytest.raises(ValueError, match="semantic review"):
                run(tmp_path, auth_path, provider=provider)
        assert len(server.requests) == count


@pytest.mark.parametrize("repeats, fits", [(12500, True), (19000, False)])
def test_production_compaction_uses_derived_window_above_context_limit(
    tmp_path, monkeypatch, repeats, fits
):
    from benchmarks import tiered_compaction_experiment as experiment
    from benchmarks.post_stability_common import read
    from patchloop.providers.base import ProviderRequest
    from patchloop.providers.context_budget import projection_units

    source = diagnostic_source()
    source["messages"][2]["content"] = "quoted evidence " * repeats
    monkeypatch.setattr(
        __import__(__name__, fromlist=["diagnostic_source"]), "diagnostic_source", lambda: source
    )
    with ProviderHTTPServer() as server:
        binding = binding_for(server)
        out, auth_path = setup_tiered_batch(
            tmp_path, binding, monkeypatch, revision="tiered-compaction-v4"
        )
        preflight = read(out / "D1/tiered-compaction-v4-D1-01/preflight.json")
        assert preflight["passed"] is fits
        provider = ProviderFactory().create(binding, HttpxTransport(server.base_url))
        if fits:
            request = ProviderRequest.model_validate(preflight["selection_request"])
            assert 64000 < projection_units(request)[0] < 96768
            server.enqueue_json("/chat/completions", body(selected().content))
            server.enqueue_json("/chat/completions", body(summary().content))
        result = experiment.run(tmp_path, auth_path, provider=provider)
        assert len(server.requests) == (2 if fits else 0)
        if fits:
            row = result["results"][0]
            assert row["passed"] and row["runtime_epoch_committed"]
            for record in row["requests"]:
                assert record["admission"]["single_window_limit"] == 96768
                assert record["admission"]["task_input_limit"] is None
                assert record["admission"]["estimated_input_tokens"] > 64000
        else:
            assert result["stop_reason"] == "tiered_dialogue_overflow"


def test_fidelity_paired_diagnostic_exports_and_human_gates(tmp_path, monkeypatch):
    from benchmarks import compaction_fidelity_review as fidelity
    from benchmarks import tiered_compaction_experiment as experiment
    from benchmarks.post_stability_common import read, ref
    from patchloop.compaction_config import tiered_experiment_profile
    from patchloop.context.tiered import template_hash
    from patchloop.evaluation.swebench import write_json
    from tests.support.compaction_fidelity_fixtures import evidence_response, fixture

    with ProviderHTTPServer() as server:
        binding = binding_for(server)
        out, auth_path = setup_tiered_batch(
            tmp_path, binding, monkeypatch, revision=fidelity.REVISION
        )
        lock = read(out / "protocol-lock.json")
        source = fixture("full-source-1")
        cases = []
        for number, arm in fidelity.SCHEDULE:
            identity = f"fidelity-{number}-{arm}"
            directory = out / "D1" / identity
            profile = fidelity.PROFILES[arm]
            cfg = tiered_experiment_profile(profile)
            write_json(directory / "source.json", source)
            write_json(
                directory / "preflight.json",
                experiment.capture_source(source, binding, cfg, identity, tmp_path),
            )
            fact = fixture("expected_facts")["items"][2]
            write_json(
                directory / "facts.json",
                {
                    "status": "ready",
                    "reviewer_type": "human",
                    "reviewer": "synthetic test only",
                    "reviewed_at": "synthetic",
                    "source_sha256": ref(tmp_path, directory / "source.json")["sha256"],
                    "items": [fact],
                },
            )
            cases.append(
                {
                    "identity": identity,
                    "source_number": number,
                    "arm": arm,
                    "profile": profile,
                    **{
                        name: ref(tmp_path, directory / f"{name}.json")
                        for name in ("source", "preflight", "facts")
                    },
                }
            )
        cfg = tiered_experiment_profile(fidelity.PROFILES["B"])
        lock.update(
            profile=fidelity.PROFILES["B"],
            config=cfg.model_dump(mode="json"),
            template_hash=template_hash(cfg),
            cases=cases,
            schedule=[c["identity"] for c in cases],
            maximum_stage_requests=16,
            control_failure_policy=fidelity.CONTROL_FAILURE_POLICY,
            allowed_control_protocol_failures=fidelity.CONTROL_PROTOCOL_FAILURES,
        )
        write_json(out / "protocol-lock.json", lock)
        auth = read(auth_path)
        auth.update({k: lock[k] for k in ("profile", "config", "cases")})
        auth["protocol_lock"] = ref(tmp_path, out / "protocol-lock.json")
        write_json(auth_path, auth)
        assert experiment.run(tmp_path, auth_path, check_only=True)["paid_calls"] == 0
        provider = ProviderFactory().create(binding, HttpxTransport(server.base_url))
        for index, candidate_response in enumerate((summary(), evidence_response())):
            server.enqueue_json("/chat/completions", body(selected().content))
            server.enqueue_json("/chat/completions", body(candidate_response.content))
            result = experiment.run(tmp_path, auth_path, provider=provider)
            row = result["results"][-1]
            assert row["protocol_passed"] and not row["agent_continued"]
            assert row["task_result"] == "not_performed"
            directory = out / "D1" / cases[index]["identity"]
            artifact = read(directory / "review.json")
            assert artifact["reviewer"] is None and artifact["status"] == "pending"
            assert set(row["artifacts"]) == {
                "candidate",
                "source-catalog",
                "validation",
                "next-context",
            }
            if cases[index]["arm"] == "B":
                from patchloop.persistence import SQLiteStore

                store = SQLiteStore(directory / "state.sqlite")
                catalog = read(directory / "source-catalog.json")["catalog"]
                for item in catalog:
                    if item["readable"]:
                        assert any(
                            store.read_history(row["identity"], r).content
                            for r in item["history_refs"]
                        )
            with pytest.raises(ValueError, match="human semantic review"):
                experiment.run(tmp_path, auth_path, provider=provider)
            artifact.update(
                status="failed",
                reviewer="synthetic test only",
                reviewer_type="human",
                reviewed_at="synthetic",
                items=[
                    {
                        "fact_id": fact["fact_id"],
                        "retention": "missing",
                        "locations": [],
                        "support": "uncertain",
                        "source_refs": fact["source_refs"],
                        "notes": "omitted",
                    }
                ],
            )
            write_json(directory / "review.json", artifact)
        with pytest.raises(ValueError, match="critical semantic gate"):
            experiment.run(tmp_path, auth_path, provider=provider)
        assert len(server.requests) == 4
