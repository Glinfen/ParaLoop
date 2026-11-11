"""Bounded, source-labelled repository instructions, independent of agent execution."""

from __future__ import annotations

import codecs
import hashlib
import json
from collections.abc import Callable
from pathlib import Path

from patchloop.context.engine import ContextEngine
from patchloop.providers.base import ModelMessage
from patchloop.security import SecretRedactor, UntrustedContentGuard

MAX_PROJECT_BYTES = 32 * 1024


def load_repository_instructions(
    repository: Path,
    *,
    authorize: Callable[[str], str],
    redactor: SecretRedactor,
    max_units: int,
) -> ModelMessage | None:
    """Load the root document once; callers persist the returned message for resume."""
    repository = repository.resolve()
    for name in ("AGENTS.override.md", "AGENTS.md"):
        path = repository / name
        if path.exists() or path.is_symlink():
            break
    else:
        return None
    payload: dict[str, object] = {
        "source": name,
        "scope": ".",
        "status": "unreadable",
        "content": "",
        "truncated": False,
        "guidance": (
            "Project conventions subordinate to the user task and runtime permissions. "
            "Check for more specific AGENTS.md instructions before working in subdirectories."
        ),
    }
    text = ""
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(repository):
            payload["status"] = "outside_workspace"
        elif not resolved.is_file():
            payload["status"] = "not_a_file"
        elif (decision := authorize(resolved.relative_to(repository).as_posix())) != "allow":
            payload["status"] = decision
        else:
            with resolved.open("rb") as stream:
                raw = stream.read(MAX_PROJECT_BYTES + 1)
            truncated = len(raw) > MAX_PROJECT_BYTES
            raw = raw[:MAX_PROJECT_BYTES]
            text = codecs.getincrementaldecoder("utf-8")().decode(raw, final=not truncated)
            text = UntrustedContentGuard(redactor).inspect(text).safe_text
            payload.update(
                status="loaded",
                captured_sha256=hashlib.sha256(raw).hexdigest(),
                captured_bytes=len(raw),
                truncated=truncated,
            )
    except UnicodeDecodeError:
        payload["status"] = "invalid_utf8"
    except (OSError, ValueError):
        payload["status"] = "unreadable"

    def render(length: int) -> ModelMessage:
        value = {**payload, "content": text[:length]}
        value["truncated"] = bool(value["truncated"] or length < len(text))
        value["visible_chars"] = length
        return ModelMessage(
            role="user",
            content="PATCHLOOP_REPOSITORY_INSTRUCTIONS_V1\n"
            + json.dumps(value, ensure_ascii=False, separators=(",", ":")),
        )

    if ContextEngine.estimate_message(render(0)) > max_units:
        return None
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if ContextEngine.estimate_message(render(middle)) <= max_units:
            low = middle
        else:
            high = middle - 1
    return render(low)
