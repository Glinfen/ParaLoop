"""Deterministic trace capture for the responsibility-refactor baseline.

Only elapsed measurements and the temporary root are normalized. UUIDs are
generated deterministically, preserving identity and references; message times
are fixed at their source, rather than deleting rendered timestamps.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from uuid import UUID

from paraloop.context import prompts
from paraloop.domain import Task
from paraloop.events import EventLogger
from paraloop.providers.fake import FakeProvider
from paraloop.tools.gateway import ToolGateway

FIXED_TIME = datetime(2026, 10, 16, 0, 0, tzinfo=UTC)
FROZEN_SANDBOX_IMAGE = "patchloop-sandbox:py313"
ELAPSED_FIELDS = {
    "duration_ms",
    "read_duration_ms",
    "write_duration_ms",
    "compression_duration_ms",
    "memory_read_duration_ms",
    "memory_write_duration_ms",
    "memory_compression_duration_ms",
    "elapsed_seconds",
}


def freeze_runtime_sources(monkeypatch):
    serial = count(1)
    # Keep pre-rename prompt bytes so the frozen token counts and cache hashes still apply.
    for name in ("SYSTEM_PROMPT", "FEEDBACK_SYSTEM_PROMPT"):
        prompt = getattr(prompts, name)
        monkeypatch.setattr(
            prompts, name, prompt.replace("You are ParaLoop,", "You are PatchLoop,", 1)
        )

    class FixedDatetimeMeta(type):
        def __instancecheck__(cls, instance):
            return isinstance(instance, datetime)

    class FixedDatetime(datetime, metaclass=FixedDatetimeMeta):
        @classmethod
        def now(cls, tz=None):
            return FIXED_TIME if tz is not None else FIXED_TIME.replace(tzinfo=None)

    def fixed_uuid():
        return UUID(int=next(serial))

    for name, module in list(sys.modules.items()):
        if not name.startswith("paraloop.") or module is None:
            continue
        if getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", FixedDatetime)
        if hasattr(module, "uuid4"):
            monkeypatch.setattr(module, "uuid4", fixed_uuid)
        if hasattr(module, "perf_counter"):
            monkeypatch.setattr(module, "perf_counter", lambda: 100.0)
        if hasattr(module, "workspace_observation"):
            monkeypatch.setattr(
                module, "workspace_observation", lambda context: {"cwd": "equivalence-repository"}
            )


def trace(
    task: Task,
    provider: FakeProvider,
    gateway: ToolGateway,
    events: EventLogger,
    root: Path,
    checkpoint=None,
    *,
    extra=None,
    identities=None,
):
    payload = {
        "requests": [
            {
                "messages": [m.model_dump(mode="json") for m in messages],
                "tools": [t.model_dump(mode="json") for t in tools],
            }
            for messages, tools in provider.requests
        ],
        "results": [r.model_dump(mode="json") for r in gateway.history],
        "task": task.model_dump(mode="json"),
        "events": [e.model_dump(mode="json") for e in events.read()],
        "checkpoint": None if checkpoint is None else checkpoint.model_dump(mode="json"),
    }
    if extra is not None:
        payload["boundary"] = extra

    def normalize(value, key=""):
        if key in ELAPSED_FIELDS:
            return 0
        if isinstance(value, dict):
            return {k: normalize(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [normalize(v) for v in value]
        if isinstance(value, str):
            if identities and value in identities:
                return identities[value]
            # Some observations contain JSON, so normalize their elapsed fields too.
            if value.startswith("{"):
                try:
                    nested = json.loads(value)
                except ValueError:
                    pass
                else:
                    return json.dumps(normalize(nested), ensure_ascii=False, sort_keys=True)
            return value.replace(str(root), "<ROOT>").replace(root.as_posix(), "<ROOT>")
        return value

    return normalize(payload)
