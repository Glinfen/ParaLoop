"""The pre-verifier guard preserves baseline services and stops only new work."""

import asyncio
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "benchmarks"))
    return importlib.import_module("harbor_process_guard")


def row(parent, start, state="S"):
    return {"parent": str(parent), "start": str(start), "state": state}


def test_quiescence_preserves_baseline_services_and_observer_ancestors(guard):
    baseline = {"1": row(0, 10), "8": row(1, 20)}
    current = {
        **baseline,
        "9": row(8, 21),
        "15": row(1, 30),
        "16": row(15, 31),
        "20": row(0, 40),
        "21": row(20, 41),
        "30": row(1, 50, "Z"),
    }
    assert set(guard.candidates(current, baseline, "21")) == {"15", "16"}


def test_reused_pid_is_a_new_process_identity(guard):
    baseline = {"1": row(0, 10), "8": row(1, 20)}
    current = {"1": row(0, 10), "8": row(1, 100), "21": row(0, 101)}
    assert set(guard.candidates(current, baseline, "21")) == {"8"}


def test_container_identity_mismatch_is_rejected(guard, monkeypatch):
    monkeypatch.setattr(guard.socket, "gethostname", lambda: "wrong")
    with pytest.raises(RuntimeError, match="identity mismatch"):
        guard.container_operation({"phase": "snapshot", "hostname": "expected"})


def test_cleanup_failure_propagates_before_verification(guard, monkeypatch, tmp_path):
    async def fail(*args, **kwargs):
        raise RuntimeError("cannot drain processes")

    monkeypatch.setattr(guard, "docker", fail)
    instance = guard.AgentProcessGuard(tmp_path)
    instance.baselines["trial"] = {"container": "id", "hostname": "host", "processes": {}}
    with pytest.raises(RuntimeError, match="cannot drain"):
        asyncio.run(instance.end(SimpleNamespace(trial_name="trial")))
    assert not (tmp_path / "trial/process-guard/end.json").exists()
