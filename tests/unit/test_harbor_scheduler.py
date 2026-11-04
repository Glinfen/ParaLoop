"""The batch wrapper must preserve Harbor's scored agent-failure semantics."""

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def scheduler(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "benchmarks"))
    return importlib.import_module("run_harbor_suite")


def trial(error, *, scored=True):
    return SimpleNamespace(
        exception_info=SimpleNamespace(exception_type=error),
        agent_execution=SimpleNamespace(started_at="fixture"),
        verifier_result=SimpleNamespace(rewards={"reward": 0.0}) if scored else None,
    )


@pytest.mark.parametrize("error", ["AgentTimeoutError", "NonZeroAgentExitCodeError"])
def test_scored_agent_failure_does_not_block_next_trial(scheduler, error):
    scheduler.validate_trial_result(trial(error), name="fixture", install=False)


@pytest.mark.parametrize(
    ("error", "scored", "install"),
    [
        ("RuntimeError", True, False),
        ("AgentTimeoutError", False, False),
        ("NonZeroAgentExitCodeError", True, True),
    ],
)
def test_environment_preflight_and_unscored_failures_still_pause(scheduler, error, scored, install):
    with pytest.raises(RuntimeError):
        scheduler.validate_trial_result(
            trial(error, scored=scored), name="fixture", install=install
        )


@pytest.fixture
def frozen_run(scheduler, tmp_path):
    row = {
        "instance_id": "fixture",
        "image": "fixture@sha256:123",
        "agent_order": ["patchloop", "codex"],
        "files": {},
    }
    (tmp_path / "suite.frozen.json").write_text(json.dumps({"instances": [row]}))
    task = tmp_path / "tasks" / "fixture"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('[verifier]\nenvironment_mode="shared"\n')
    scheduler.freeze_protocol(tmp_path)
    return tmp_path, row


def test_both_agents_share_frozen_model_effort_and_behavior(scheduler, frozen_run):
    root, row = frozen_run
    patchloop = scheduler.agent_config(root, row, "patchloop")
    codex = scheduler.agent_config(root, row, "codex")
    assert patchloop["model_name"] == codex["model_name"] == "openai/gpt-6-luna"
    protocol = patchloop["kwargs"]["experiment_protocol"]
    native = codex["kwargs"]["config"]
    assert (
        protocol["reasoning_effort"]
        == codex["kwargs"]["reasoning_effort"]
        == native["model_reasoning_effort"]
        == "none"
    )
    assert protocol["developer_instructions"] == native["developer_instructions"]
    assert codex["kwargs"]["version"] == "0.165.0"
    assert codex["override_setup_timeout_sec"] == 1800
    assert "override_timeout_sec" not in codex
    assert native["web_search"] == "disabled"
    assert native["model_providers"]["benchmark-openai"]["request_max_retries"] == 2
    assert all(
        "/usr/local/bin/" not in m["target"] for m in scheduler.environment_config(root)["mounts"]
    )
    mounted_runtime = next(
        m for m in scheduler.environment_config(root)["mounts"] if m["target"] == "/root/.nvm"
    )
    assert mounted_runtime["read_only"] is True


def test_prepare_exports_jobs_without_secrets_or_model_execution(scheduler, frozen_run):
    root, _ = frozen_run
    result = scheduler.prepare(root)
    assert result["phase"] == "configured_not_started"
    assert result["total_model_cells"] == 2
    configs = [json.loads(p.read_text()) for p in (root / "prepared-configs").glob("*.json")]
    assert len(configs) == 4
    assert all(c["n_attempts"] == 1 and c["retry"]["max_retries"] == 0 for c in configs)
    assert not (root / "jobs").exists() and not (root / "secrets").exists()


@pytest.mark.parametrize("change", ["model", "suite", "source", "runtime", "old_results"])
def test_configuration_cannot_relabel_existing_runs(scheduler, frozen_run, change):
    root, _ = frozen_run
    if change == "model":
        path = root / "protocol.frozen.json"
        protocol = json.loads(path.read_text())
        protocol["model"] = "gpt-6.1-sol"
        path.write_text(json.dumps(protocol))
    elif change == "suite":
        (root / "suite.frozen.json").write_text('{"instances": []}')
    elif change == "source":
        (root / "source-manifest.json").write_text("{}")
    elif change == "runtime":
        (root / "codex-runtime.lock.json").write_text("{}")
    else:
        (root / "protocol.frozen.json").unlink()
        (root / "jobs").mkdir()
        (root / "jobs" / "old-result.json").write_text("{}")
    with pytest.raises(ValueError):
        scheduler.freeze_protocol(root)


def test_patchloop_only_variant_freezes_single_agent_jobs(scheduler, tmp_path):
    row = {
        "instance_id": "fixture",
        "image": "fixture@sha256:123",
        "agent_order": ["patchloop"],
        "files": {},
    }
    (tmp_path / "suite.frozen.json").write_text(json.dumps({"instances": [row]}))
    task = tmp_path / "tasks" / "fixture"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('[verifier]\nenvironment_mode="shared"\n')
    selection = tmp_path / "experiment-selection.json"
    selection.write_text(json.dumps({"variant": "repair-latest-256k-v1"}))
    result = scheduler.prepare(tmp_path)
    assert result["total_model_cells"] == 1
    configs = list((tmp_path / "prepared-configs").glob("*.json"))
    assert len(configs) == 3 and not any(p.stem.endswith("-codex") for p in configs)
    agent = scheduler.agent_config(tmp_path, row, "patchloop")
    protocol = agent["kwargs"]["experiment_protocol"]
    assert protocol["patchloop_execution_overrides"] == {"repair_scope_policy": "scope_check_v1"}
    assert protocol["patchloop_budget_overrides"] == {"max_context_tokens": 256000}
    assert protocol["model"] == "gpt-6-luna" and protocol["reasoning_effort"] == "none"
    selection.unlink()
    with pytest.raises(ValueError, match="protocol changed"):
        scheduler.freeze_protocol(tmp_path)


def test_cannot_switch_completed_baseline_to_repair_variant(scheduler, frozen_run):
    root, _ = frozen_run
    (root / "experiment-selection.json").write_text(
        json.dumps({"variant": "repair-latest-256k-v1"})
    )
    with pytest.raises(ValueError, match="protocol changed"):
        scheduler.freeze_protocol(root)


@pytest.mark.parametrize("style", ["chat", "responses", "compact"])
def test_recorder_checks_native_wire_model_and_effort(scheduler, style):
    from harbor_protocol import configured_protocol, request_matches_protocol

    protocol = configured_protocol()
    request = {"model": "gpt-6-luna"}
    if style == "chat":
        request["reasoning_effort"] = "none"
    elif style == "responses":
        request["reasoning"] = {"effort": "none"}
    assert request_matches_protocol(request, protocol, compact=style == "compact")
    assert not request_matches_protocol(
        {**request, "model": "gpt-6.1-sol"}, protocol, compact=style == "compact"
    )
    if style != "compact":
        assert not request_matches_protocol({"model": "gpt-6-luna"}, protocol)
        assert not request_matches_protocol(
            {"model": "gpt-6-luna", "reasoning": ["none"]}, protocol
        )
        assert not request_matches_protocol(
            {"model": "gpt-6-luna", "reasoning_effort": "high"}, protocol
        )
