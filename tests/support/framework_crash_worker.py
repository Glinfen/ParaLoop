"""Offline subprocess worker: terminate without Python cleanup at durable boundaries."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from benchmarks.framework_execution import run
from benchmarks.post_stability_common import read
from benchmarks.tiered_compaction_experiment import DiagnosticRuntime
from patchloop.evaluation import swebench
from patchloop.providers.contracts import ProviderBinding
from tests.integration.test_framework_execution import FakeGateway


def main(root: Path, point: str) -> None:
    manifest = read(root / "manifest.json")
    lock = read(root / "preflight.json")
    provider = FakeGateway(
        ProviderBinding.model_validate(manifest["binding"]), lock["configurations"][0]["capture"]
    )
    original_commit = DiagnosticRuntime._commit_provider_response
    original_write = swebench.write_json

    def commit(runtime, request_id, response):
        result = original_commit(runtime, request_id, response)
        if point == "response":
            os._exit(77)
        if point == "terminate":
            (root / "checkpoint-ready").write_text("ready", encoding="utf-8")
            sys.stdin.read()  # Parent proves exclusion, then kills this process.
            raise AssertionError("parent must terminate the worker")
        return result

    def write(path, value):
        original_write(path, value)
        if (
            point == "ledger"
            and path.name == "ledger-cny.json"
            and any(entry["state"] == "settled" for entry in value["entries"].values())
        ):
            os._exit(77)  # Both run and ledger OS locks are still held.

    DiagnosticRuntime._commit_provider_response = commit
    swebench.write_json = write
    run(root, manifest, read(root / "worker-authorization.json"), provider=provider)
    raise AssertionError("worker did not reach the requested crash boundary")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2])
