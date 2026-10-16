"""Exercise manifest execution with FakeProvider and the real Runtime, without a network."""

import subprocess
import sys
import time
from pathlib import Path

import pytest

from benchmarks.framework_execution import REVISION, FrameworkManifest, trial_identity
from benchmarks.post_stability_common import digest, read, ref
from benchmarks.tiered_compaction_experiment import prepare_framework
from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.evaluation.retrieval_cny import CNY_RATES
from patchloop.evaluation.swebench import write_json
from patchloop.providers import FakeProvider
from patchloop.providers.chat import ChatCompletionsAdapter
from patchloop.providers.contracts import ProviderBinding, ProviderContinuation
from patchloop.providers.gateway import LegacyProviderAdapter
from tests.support.fragment_fixtures import deepseek_binding
from tests.support.tiered_fixtures import response


def fixture(tmp_path, configuration, *, transform_source=None):
    source = read(Path("tests/fixtures/compaction_fidelity/full-source-1.json"))
    if transform_source:
        transform_source(source)
    source["task"]["budget"].update(
        max_context_tokens=32000, max_output_tokens=262144, max_input_tokens=500000
    )
    binding_data = deepseek_binding().model_dump(mode="json")
    binding_data["transport"]["max_retries"] = 0
    binding_data["pricing"] = {
        "version": "offline-fixture-only",
        "input_per_million": 1,
        "output_per_million": 4,
    }
    binding_data["fingerprint"] = ""
    binding = ProviderBinding.model_validate(binding_data)
    lock = prepare_framework(source, binding, tmp_path, configuration=configuration)
    write_json(tmp_path / "source.json", source)
    write_json(tmp_path / "preflight.json", lock)
    manifest = {
        "revision": REVISION,
        "run_id": "offline-proof",
        "mode": "frozen_source_diagnostic",
        "binding": binding.model_dump(mode="json"),
        "trials": [
            {
                "name": "source-one",
                "repeat": 0,
                "configuration": configuration,
                "purpose": ("uncompressed_control" if configuration.endswith("_uncompressed")
                            else "reduction_comparison"),
                "source": ref(tmp_path, tmp_path / "source.json"),
                "preflight_lock": ref(tmp_path, tmp_path / "preflight.json"),
                "preflight_lock_sha256": lock["lock_sha256"],
                "budget": source["task"]["budget"],
                "cap_cny": "2",
            }
        ],
        "run_order": ["source-one"],
        "total_cap_cny": "3",
        "max_output_tokens": 100000,
        "rates_per_million": CNY_RATES,
        "peak_upper_bound": True,
        "input_ceiling": 128000,
        "authorization_basis": "Synthetic offline test authorization; no real requests authorized",
        "results_directory": "results",
    }
    write_json(tmp_path / "manifest.json", manifest)
    auth = {
        "authorization": "approved",
        "revision": REVISION,
        "run_id": manifest["run_id"],
        "manifest": ref(tmp_path, tmp_path / "manifest.json"),
        "manifest_sha256": digest(manifest),
        "authorization_basis": manifest["authorization_basis"],
        "total_cap_cny": "3",
        "max_output_tokens": 100000,
        "binding_fingerprint": binding.fingerprint,
    }
    return manifest, auth, lock


class FakeGateway:
    name = "fake-framework"

    def __init__(self, binding, capture):
        self.binding = binding
        state = capture.get("intent", {}).get("tiered_state", {})
        outputs = []
        if (state.get("publication_kind") != "history_reduction"
                and capture.get("branch") != "uncompressed_control"):
            continuation = ProviderContinuation(deepseek_reasoning_content="fixture reasoning")
            if (
                state["config"].get("generation_mode", "select_then_generate")
                == "select_then_generate"
            ):
                outputs.append(
                    response(
                        {
                            "status": "selected",
                            "tier": state["available_tiers"][0],
                            "reason": "fixture",
                        },
                        continuation=continuation,
                    )
                )
            outputs.append(
                response(
                    {
                        "status": "summary",
                        "items": [
                            {
                                "kind": "finding",
                                "text": "Observed fixture data",
                                "evidence_ids": [
                                    state["fragment_state"]["allowed_evidence_ids"][0]
                                ],
                            }
                        ],
                        "open_questions": [],
                    },
                    continuation=continuation,
                )
            )
        self.fake = FakeProvider(outputs)
        self.adapter = LegacyProviderAdapter(self.fake)

    def complete_request(self, request, **kwargs):
        ChatCompletionsAdapter("deepseek").encode(request, self.binding)
        return self.adapter.complete_request(request, **kwargs)


@pytest.mark.parametrize(
    "configuration,count",
    [
        ("head_tail_v1-always_summarize-direct", 1),
        ("head_tail_v1-always_summarize-select_then_generate", 2),
        ("head_tail_v1-below_trigger-direct", 0),
    ],
)
def test_actual_revision_dispatch_and_completed_resume(tmp_path, configuration, count):
    from benchmarks.window_v2_experiment import run

    manifest, auth, lock = fixture(tmp_path, configuration)
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    result = run(tmp_path, auth, provider=provider)
    assert result["results"][0]["passed"], result
    assert len(provider.fake.requests) == count
    assert run(tmp_path, auth, provider=provider, resume=True) == result
    assert len(provider.fake.requests) == count
    parsed = FrameworkManifest.model_validate(manifest)
    directory = tmp_path / "results" / trial_identity(parsed, parsed.trials[0])
    assert read(directory / "review.json")["semantic_review"] == "pending"
    assert len(read(directory / "receipt.json")["requests"]) == count
    with pytest.raises(ValueError, match="explicit resume"):
        run(tmp_path, auth, provider=provider)


def test_execution_rejects_missing_authorization_before_provider_use(tmp_path):
    from benchmarks.framework_execution import run

    manifest, _, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    with pytest.raises(ValueError, match="authorization required"):
        run(tmp_path, manifest, provider=provider)
    assert provider.fake.requests == []


def test_response_checkpoint_crash_resumes_without_resending(tmp_path, monkeypatch):
    from benchmarks.window_v2_experiment import run
    from patchloop.execution.model_calls import ModelCallService

    class Crash(BaseException):
        pass

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    original = ModelCallService.commit_response
    crashed = False

    def interrupt(runtime, request_id, value):
        nonlocal crashed
        result = original(runtime, request_id, value)
        if not crashed:
            crashed = True
            raise Crash()
        return result

    monkeypatch.setattr(ModelCallService, "commit_response", interrupt)
    with pytest.raises(Crash):
        run(tmp_path, auth, provider=provider)
    assert len(provider.fake.requests) == 1
    result = run(tmp_path, auth, provider=provider, resume=True)
    assert result["results"][0]["passed"], result
    assert len(provider.fake.requests) == 1
    assert result["results"][0]["usage_known"]


@pytest.mark.parametrize("point", ["response", "terminate", "ledger"])
def test_hard_process_exit_releases_locks_and_resumes_without_resending(
    tmp_path, monkeypatch, point
):
    from benchmarks.framework_execution import run

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    write_json(tmp_path / "worker-authorization.json", auth)
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    command = [
        sys.executable,
        "-m",
        "tests.support.framework_crash_worker",
        str(tmp_path),
        point,
    ]
    if point == "terminate":
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        try:
            deadline = time.monotonic() + 90
            while not (tmp_path / "checkpoint-ready").exists():
                if process.poll() is not None:
                    pytest.fail(f"worker exited before checkpoint: {process.communicate()}")
                if time.monotonic() >= deadline:
                    pytest.fail("worker did not reach checkpoint")
                time.sleep(0.05)
            receipts = list((tmp_path / "results").glob("*/receipt.json"))
            assert len(receipts) == 1
            receipt_before = receipts[0].read_bytes()
            with pytest.raises(FileExistsError, match="already running"):
                run(tmp_path, manifest, auth, provider=provider, resume=True)
            assert receipts[0].read_bytes() == receipt_before
            assert not provider.fake.requests
            process.terminate()
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=15)
    else:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=90)
        assert completed.returncode == 77, completed.stdout + completed.stderr

    parsed = FrameworkManifest.model_validate(manifest)
    identity = trial_identity(parsed, parsed.trials[0])
    directory = tmp_path / "results" / identity
    before = read(directory / "receipt.json")
    assert len(before["requests"]) == 1 and before["requests"][0]["state"] == "settled"
    assert (tmp_path / "results/batch.guard").exists()
    assert not (tmp_path / "results/batch.lock").exists()
    assert not (tmp_path / "results/ledger-cny.json.lock").exists()

    if point != "ledger":
        from datetime import timedelta
        from functools import partial

        from patchloop.execution.ownership import ExecutionOwnershipManager
        from patchloop.persistence import SQLiteStore

        waiting = run(tmp_path, manifest, auth, provider=provider, resume=True)
        assert waiting["results"] == []
        assert "retry --resume after execution lease expiry" in waiting["stop_reason"]
        stopped = read(tmp_path / "results/stopped.json")
        assert stopped["retryable"] and stopped["retry_after_utc"]
        assert not (directory / "trial-outcome.json").exists()
        assert not (directory / "result.json").exists()
        entry = read(tmp_path / "results/ledger-cny.json")["entries"][identity]
        assert entry["state"] == "reserved"
        assert read(directory / "receipt.json") == before
        assert not provider.fake.requests
        executions = SQLiteStore(directory / "state.sqlite").list_executions(identity)
        expiry = max(execution.lease_expires_at for execution in executions)
        expired_at = expiry + timedelta(seconds=1)
        # Advance only the existing ownership clock; do not edit/clear persisted leases.
        monkeypatch.setattr(
            "patchloop.execution.scope.ExecutionOwnershipManager",
            partial(ExecutionOwnershipManager, clock=lambda: expired_at),
        )

    result = run(tmp_path, manifest, auth, provider=provider, resume=True)
    assert len(result["results"]) == 1, result
    assert result["results"][0]["passed"], result
    assert not provider.fake.requests
    assert read(directory / "receipt.json") == before
    ledger = read(tmp_path / "results/ledger-cny.json")
    assert len(ledger["entries"]) == 1
    assert ledger["entries"][identity]["state"] == "settled"
    assert ledger["entries"][identity]["cost_cny"] == before["cost_cny"]
    assert run(tmp_path, manifest, auth, provider=provider, resume=True) == result
    assert not provider.fake.requests


@pytest.mark.parametrize("marker", ["batch.lock", "ledger-cny.json.lock"])
def test_legacy_lock_is_preserved_and_requires_audit_before_resume(tmp_path, marker):
    from benchmarks.framework_execution import run

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    out = tmp_path / "results"
    write_json(
        out / "run.json",
        {"manifest_sha256": digest(manifest), "manifest": manifest, "authorization": auth},
    )
    legacy = out / marker
    legacy.touch()
    with pytest.raises(FileExistsError, match="legacy lock requires operator audit"):
        run(tmp_path, manifest, auth, provider=provider, resume=True)
    assert legacy.exists()
    assert not provider.fake.requests
    assert not (out / "ledger-cny.json").exists()


@pytest.mark.parametrize("interrupt", [False, True])
@pytest.mark.parametrize(
    "configuration",
    [
        "head_tail_v1-always_summarize-direct",
        "structured_v1-below_recovery-practical_review",
        "structured_v1-below_recovery-practical_reads",
        "structured_v1-below_recovery-practical_lookup",
        "structured_v1-below_recovery-practical_relations",
        "structured_v1-below_recovery-practical_paths",
        "structured_v1-below_recovery-practical_observations",
        "structured_v1-below_recovery-practical_uncompressed",
    ],
)
def test_task_mode_uses_real_retrieval_runtime_with_frozen_configuration(
    tmp_path, monkeypatch, interrupt, configuration
):
    from benchmarks.framework_execution import run, runtime_tool_schemas, verify
    from patchloop.persistence import SQLiteStore

    manifest, auth, lock = fixture(tmp_path, configuration)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "example.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
    manifest["mode"] = "task_continuation"
    manifest["trials"][0]["capture_context"] = configuration.endswith(
        ("practical_observations", "practical_uncompressed")
    )
    manifest["trials"][0]["task"] = {
        "corpus_path": "corpus",
        "corpus_sha256": repository_tree_sha256(corpus),
        "prompt": "Report the observation",
        "arm": "A",
        "tool_schemas": [
            spec.model_dump(mode="json")
            for spec in runtime_tool_schemas(corpus, "A", repository_tree_sha256(corpus))
        ],
    }
    auth["manifest_sha256"] = digest(manifest)
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    relation_review = configuration.endswith(("practical_relations", "practical_paths"))
    observation_review = configuration.endswith(
        ("practical_observations", "practical_uncompressed")
    )
    review = (
        observation_review
        or relation_review
        or configuration.endswith(("practical_review", "practical_reads", "practical_lookup"))
    )
    review_policy = (
        "verify_observations_v3"
        if observation_review
        else "verify_relations_v2"
        if relation_review
        else "verify_once_v1"
    )
    if review:
        from patchloop.providers.base import ModelUsage

        provider.fake = FakeProvider(
            [
                response(
                    (
                        {"findings": [], "uncertainties": [], "answer_status": text}
                        if observation_review
                        else {"answer": text}
                    ),
                    continuation=ProviderContinuation(
                        deepseek_reasoning_content="fixture reasoning",
                    ),
                ).model_copy(
                    update={
                        "usage": ModelUsage(
                            input_tokens=100,
                            output_tokens=20,
                            input_tokens_reported=True,
                            output_tokens_reported=True,
                            cost_status="estimated",
                        )
                    }
                )
                for text in ("draft", "final")
            ]
        )
        provider.adapter = LegacyProviderAdapter(provider.fake)
        assert lock["configurations"][0]["exploration_completion_policy"] == review_policy
    if interrupt:
        from patchloop.execution.model_calls import ModelCallService

        class Crash(BaseException):
            pass

        original = ModelCallService.commit_response

        def crash(runtime, request_id, value):
            original(runtime, request_id, value)
            raise Crash()

        monkeypatch.setattr(ModelCallService, "commit_response", crash)
        with pytest.raises(Crash):
            run(tmp_path, manifest, auth, provider=provider)
        monkeypatch.setattr(ModelCallService, "commit_response", original)
    result = run(tmp_path, manifest, auth, provider=provider, resume=interrupt)
    assert result["results"][0]["passed"], result
    assert len(provider.fake.requests) == (2 if review else 1)
    parsed = FrameworkManifest.model_validate(manifest)
    identity = trial_identity(parsed, parsed.trials[0])
    saved = SQLiteStore(tmp_path / "results" / identity / "state/state.sqlite").get_task(identity)
    if configuration.endswith("_uncompressed"):
        assert saved.execution.context_retention_policy == "uncompressed_v1"
        assert result["results"][0]["control_outcome"] == "completed"
        manifest["trials"][0]["purpose"] = "boundary_control"
        with pytest.raises(ValueError, match="policy and trial purpose"):
            verify(tmp_path, manifest, None, check_only=True)
        manifest["trials"][0]["purpose"] = "uncompressed_control"
    else:
        assert "context_retention_policy" not in saved.execution.model_dump()
    assert saved.execution.tool_output_policy == "bounded_evidence_v2"
    assert saved.execution.tiered_compaction.generation_mode == "direct"
    if configuration.endswith("practical_reads"):
        assert (
            saved.execution.tiered_compaction.reduction_read_policy == "preserve_bounded_reads_v1"
        )
    if configuration.endswith("practical_lookup"):
        assert saved.execution.tiered_compaction.reference_index_policy == "lookup_v1"
    if configuration.endswith("practical_paths"):
        assert saved.execution.tiered_compaction.reference_index_policy == "lookup_paths_v2"
    assert saved.execution.provider == parsed.binding
    assert saved.execution.exploration_completion_policy == (
        review_policy if review else "legacy_v1"
    )
    assert saved.repository == str(corpus.resolve())
    assert provider.fake.requests[0][1] == parsed.trials[0].task.tool_schemas
    manifest["trials"][0]["task"]["tool_schemas"][0]["description"] += "changed"
    with pytest.raises(ValueError, match="runtime tool schema changed"):
        verify(tmp_path, manifest, None, check_only=True)


def test_cli_manifest_check_and_execution_use_existing_dispatch(tmp_path, monkeypatch, capsys):
    import json
    import runpy
    import socket
    import sys

    from patchloop.providers.config import CredentialResolver
    from patchloop.providers.factory import ProviderFactory

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    write_json(tmp_path / "authorization.json", auth)
    options = [
        "diagnostics",
        "--root",
        str(tmp_path),
        "--framework-profile",
        "fragment-framework-v1",
        "--framework-manifest",
        str(tmp_path / "manifest.json"),
    ]

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected network or real client")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(ProviderFactory, "create", forbidden)
    monkeypatch.setattr(sys, "argv", [*options, "--check-only"])
    runpy.run_module("benchmarks.run_post_stability_diagnostics", run_name="__main__")
    assert json.loads(capsys.readouterr().out)["paid_calls"] == 0
    monkeypatch.setattr(CredentialResolver, "resolve", lambda *a, **k: None)
    monkeypatch.setattr(ProviderFactory, "create", lambda *a, **k: provider)
    monkeypatch.setattr(
        sys, "argv", [*options, "--authorization", str(tmp_path / "authorization.json")]
    )
    runpy.run_module("benchmarks.run_post_stability_diagnostics", run_name="__main__")
    assert json.loads(capsys.readouterr().out)["results"][0]["passed"]
    assert len(provider.fake.requests) == 1


def test_run_rejects_budget_lock_and_resume_changes_without_sending(tmp_path):
    import copy

    from benchmarks.framework_execution import run, verify

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    for change, expected in [
        ({"max_output_tokens": 1}, "output budget"),
        ({"trials": [{**manifest["trials"][0], "cap_cny": "0.0001"}]}, "cost budget"),
        (
            {"trials": [{**manifest["trials"][0], "preflight_lock_sha256": "0" * 64}]},
            "lock hash mismatch",
        ),
    ]:
        altered = {**manifest, **change}
        with pytest.raises(ValueError, match=expected):
            verify(tmp_path, altered, None, check_only=True)
    result = run(tmp_path, manifest, auth, provider=provider)
    assert result["results"][0]["passed"]
    changed = copy.deepcopy(manifest)
    changed["max_output_tokens"] += 1
    changed_auth = {
        **auth,
        "manifest_sha256": digest(changed),
        "max_output_tokens": changed["max_output_tokens"],
    }
    with pytest.raises(ValueError, match="manifest or authorization changed"):
        run(tmp_path, changed, changed_auth, provider=provider, resume=True)
    assert len(provider.fake.requests) == 1


@pytest.mark.parametrize("point", ["outcome", "settled"])
def test_outcome_ledger_interruption_finishes_without_reexecution(tmp_path, monkeypatch, point):
    from benchmarks.framework_execution import run
    from patchloop.evaluation.swebench import EvaluationBudgetLedger

    class Crash(BaseException):
        pass

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    original = EvaluationBudgetLedger.settle
    crashed = False

    def interrupted(ledger, *args, **kwargs):
        nonlocal crashed
        if not crashed:
            crashed = True
            if point == "settled":
                original(ledger, *args, **kwargs)
            raise Crash()
        return original(ledger, *args, **kwargs)

    monkeypatch.setattr(EvaluationBudgetLedger, "settle", interrupted)
    with pytest.raises(Crash):
        run(tmp_path, manifest, auth, provider=provider)
    result = run(tmp_path, manifest, auth, provider=provider, resume=True)
    assert result["results"][0]["passed"]
    assert len(provider.fake.requests) == 1
    assert result["results"][0]["api_requests"] == 1


def test_shared_output_budget_blocks_second_trial_before_send(tmp_path, monkeypatch):
    from benchmarks.framework_execution import run
    from patchloop.providers.config import CredentialResolver
    from patchloop.providers.factory import ProviderFactory

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    manifest["trials"].append({**manifest["trials"][0], "name": "second", "repeat": 1})
    manifest["run_order"].append("second")
    manifest["max_output_tokens"] = 8192
    auth.update(manifest_sha256=digest(manifest), max_output_tokens=8192)
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    created = []

    def create(*args, **kwargs):
        created.append(True)
        return provider

    monkeypatch.setattr(CredentialResolver, "resolve", lambda *a, **k: None)
    monkeypatch.setattr(ProviderFactory, "create", create)
    result = run(tmp_path, manifest, auth)
    assert result["results"][0]["passed"]
    assert not result["results"][1]["passed"]
    assert result["results"][1]["api_requests"] == 0
    assert "fixed G" in result["results"][1]["report"]["summary"]
    assert len(provider.fake.requests) == 1
    assert len(created) == 1


def test_capacity_pass_with_failed_probe_requires_boundary_purpose(tmp_path):
    import json

    from benchmarks.framework_execution import run
    from patchloop.context.history import content_hash
    from patchloop.domain import ToolCall
    from patchloop.providers.base import ModelMessage

    def fragmented(source):
        message = next(
            m
            for m in source["messages"]
            if m["role"] == "tool" and json.loads(m["content"]).get("tool_name") == "read_file"
        )
        payload = json.loads(message["content"])
        text = "\n".join(f"def item_{index}(): pass" for index in range(150))
        payload["output"] = text
        message["content"] = json.dumps(payload)
        call_id = message["tool_call_id"]
        for entry in source["history"]:
            if entry["call_id"] == call_id and entry["kind"] == "tool_result":
                saved = json.loads(entry["content"])
                saved["output"] = text
                entry["content"] = json.dumps(saved)
                entry["content_sha256"] = content_hash(entry["content"])
        assistant = ModelMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=call_id, name="read_file", arguments={"path": "fixture.py"})],
            continuation=ProviderContinuation(
                deepseek_reasoning_content="synthetic probe reasoning " * 3600
            ),
        )
        source["messages"] = [
            *source["messages"][: source["root_count"]],
            assistant.model_dump(mode="json"),
            message,
        ]
        source["publication"] = None
        source["messages"].extend(
            ModelMessage(
                role="assistant",
                content=f"Later fixture observation {index}",
                continuation=ProviderContinuation(deepseek_reasoning_content="later reasoning"),
            ).model_dump(mode="json")
            for index in range(3)
        )

    manifest, auth, lock = fixture(
        tmp_path, "head_tail_v1-always_summarize-direct", transform_source=fragmented
    )
    captured = lock["configurations"][0]["capture"]
    assert captured["capacity_gate"] == "passed", captured
    assert captured["reduction_probe_gate"] == "failed", captured
    provider = FakeGateway(ProviderBinding.model_validate(manifest["binding"]), captured)
    with pytest.raises(ValueError, match="requires a passed reduction probe"):
        run(tmp_path, manifest, auth, provider=provider)
    assert provider.fake.requests == []
    manifest["trials"][0]["purpose"] = "boundary_control"
    auth["manifest_sha256"] = digest(manifest)
    result = run(tmp_path, manifest, auth, provider=provider)
    assert result["results"][0]["passed"], result
    assert result["results"][0]["reduction_probe_gate"] == "failed"


@pytest.mark.parametrize("condition", ["unknown_usage", "total_cost"])
def test_cross_trial_cost_and_unknown_usage_are_conservative(tmp_path, condition):
    from benchmarks.framework_execution import run
    from patchloop.providers.base import ModelUsage

    manifest, auth, lock = fixture(tmp_path, "head_tail_v1-always_summarize-direct")
    manifest["trials"].append({**manifest["trials"][0], "name": "second", "repeat": 1})
    manifest["run_order"].append("second")
    if condition == "total_cost":
        manifest["total_cap_cny"] = "2"
    auth.update(manifest_sha256=digest(manifest), total_cap_cny=manifest["total_cap_cny"])
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    if condition == "unknown_usage":
        first = next(provider.fake._responses)
        provider.fake._responses = iter([first.model_copy(update={"usage": ModelUsage()})])
    result = run(tmp_path, manifest, auth, provider=provider)
    assert len(result["results"]) == len(provider.fake.requests) == 1
    if condition == "unknown_usage":
        assert not result["results"][0]["usage_known"]
        assert result["results"][0]["cost_cny"] is None
        assert not result["results"][0]["passed"]
    else:
        assert "remaining evaluation budget" in result["stop_reason"]
        assert read(tmp_path / "results/stopped.json")["request_sent"] is False
    assert run(tmp_path, manifest, auth, provider=provider, resume=True) == result
    assert len(provider.fake.requests) == 1


def test_none_baseline_keeps_not_applicable_probe_label(tmp_path):
    from benchmarks.framework_execution import run

    manifest, auth, lock = fixture(tmp_path, "none-always_summarize-direct")
    manifest["trials"][0]["purpose"] = "none_baseline"
    auth["manifest_sha256"] = digest(manifest)
    captured = lock["configurations"][0]["capture"]
    assert captured["omitted_fragment_count"] == 0
    provider = FakeGateway(ProviderBinding.model_validate(manifest["binding"]), captured)
    result = run(tmp_path, manifest, auth, provider=provider)
    assert result["results"][0]["passed"], result
    assert result["results"][0]["reduction_probe_gate"] == "not_applicable"
