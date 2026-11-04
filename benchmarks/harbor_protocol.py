"""Frozen experiment inputs shared by Harbor adapters and the recording proxy.

This is configuration only; Harbor owns trial execution and scoring.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def protocol_digest(protocol: dict) -> str:
    return hashlib.sha256(
        json.dumps(protocol, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def configured_protocol(variant: str = "baseline") -> dict:
    directory = Path(__file__).with_name("swe_rebench")
    protocol = json.loads((directory / "harbor-luna-v2.json").read_text(encoding="utf-8"))
    if variant == "repair-latest-256k-v1":
        protocol.update(
            json.loads((directory / "harbor-repair-latest-v1.json").read_text(encoding="utf-8"))
        )
    elif variant != "baseline":
        raise ValueError(f"unknown experiment variant: {variant}")
    protocol["developer_instructions"] = (directory / "behavior-v2.txt").read_text(encoding="utf-8")
    return protocol


def freeze_protocol(root: Path) -> dict:
    """Never relabel old jobs or wire traces as a run of a new configuration."""
    selection = root / "experiment-selection.json"
    variant = "baseline"
    if selection.exists():
        selected = json.loads(selection.read_text(encoding="utf-8"))
        if set(selected) != {"variant"}:
            raise ValueError("experiment selection must contain only variant")
        variant = selected["variant"]
    expected = configured_protocol(variant)
    expected["suite_sha256"] = sha256(root / "suite.frozen.json")
    source = root / "source-manifest.json"
    expected["source_manifest_sha256"] = sha256(source) if source.exists() else None
    runtime = root / "codex-runtime.lock.json"
    expected["codex_runtime_manifest_sha256"] = sha256(runtime) if runtime.exists() else None
    path = root / "protocol.frozen.json"
    if path.exists():
        if read_protocol(root) != expected:
            raise ValueError("experiment protocol changed; prepare a new run directory")
    else:
        if any(
            (root / name).exists() and any((root / name).iterdir()) for name in ("jobs", "wire")
        ):
            raise ValueError(
                "existing results have no frozen protocol; prepare a new run directory"
            )
        path.write_text(json.dumps(expected, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return expected


def read_protocol(root: Path) -> dict:
    protocol = json.loads((root / "protocol.frozen.json").read_text(encoding="utf-8"))
    if protocol.get("schema_version") != "patchloop.harbor.protocol.v2":
        raise ValueError("unsupported Harbor experiment protocol")
    if protocol["suite_sha256"] != sha256(root / "suite.frozen.json"):
        raise ValueError("suite changed after experiment freeze")
    expected_source = protocol["source_manifest_sha256"]
    if expected_source is not None and expected_source != sha256(root / "source-manifest.json"):
        raise ValueError("source manifest changed after experiment freeze")
    expected_runtime = protocol.get("codex_runtime_manifest_sha256")
    if expected_runtime is not None and expected_runtime != sha256(
        root / "codex-runtime.lock.json"
    ):
        raise ValueError("Codex runtime manifest changed after experiment freeze")
    return protocol


def request_matches_protocol(request: dict, protocol: dict, *, compact: bool = False) -> bool:
    if request.get("model") != protocol["model"]:
        return False
    # The native Responses compact endpoint has no reasoning-effort field.
    if compact:
        return True
    reasoning = request.get("reasoning") or {}
    if not isinstance(reasoning, dict):
        return False
    effort = request.get("reasoning_effort", reasoning.get("effort"))
    return effort == protocol["reasoning_effort"]
