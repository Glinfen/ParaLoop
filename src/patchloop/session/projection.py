"""Project exact provider input and materialize a compatible Runtime checkpoint."""

from __future__ import annotations

from typing import Any, Protocol

from patchloop.providers.base import ProviderRequest
from patchloop.providers.continuation import ContinuationCodec
from patchloop.session.models import RequestBoundary


class ArchiveWriter(Protocol):
    def store(self, value: Any) -> str: ...
    def window(self, values: list[Any]) -> str: ...


class Archive(ArchiveWriter, Protocol):
    def load(self, key: str) -> Any: ...
    def messages(self, head: str) -> list[Any]: ...


def freeze_request(
    archive: ArchiveWriter, request: dict[str, Any], *, messages: str, tools: str
) -> RequestBoundary:
    headers = dict(request)
    per_request = (
        "request_id",
        "task_id",
        "step_index",
        "purpose",
        "epoch_generation",
        "input_revision",
        "compression_part",
        "total_timeout_seconds",
    )
    identity = {name: headers.pop(name) for name in per_request if name in headers}
    return {
        "identity": identity,
        "messages": messages,
        "tools": tools,
        "headers": archive.store(headers),
    }


def project_request(archive: Archive, boundary: RequestBoundary) -> ProviderRequest:
    return ProviderRequest.model_validate(
        {
            **archive.load(boundary["headers"]),
            **boundary.get("identity", {}),
            "messages": archive.messages(boundary["messages"]),
            "tools": archive.messages(boundary["tools"]),
        }
    )


def input_digest(request: ProviderRequest) -> str:
    return ContinuationCodec.input_digest(
        request.model_dump(mode="json", exclude={"request_id", "total_timeout_seconds"})
    )


# These fields are updated by the input, tool and control transactions without
# materializing a prompt. All other state uses immutable, shared Session records.
CURSOR_FIELDS = frozenset(
    {
        "task_id",
        "session_id",
        "next_step_index",
        "consumed_input_sequence",
        "event_sequence",
        "pending_provider_request_id",
        "pending_model_request_step",
        "pending_effect_ids",
        "turn_id",
        "updated_at",
        "requires_replan",
    }
)


def pack_field(archive: ArchiveWriter, value: Any) -> Any:
    if isinstance(value, list):
        return ["sequence", archive.window(value)]
    if isinstance(value, dict):
        return [
            "object_ref",
            archive.store({key: pack_field(archive, item) for key, item in value.items()}),
        ]
    if isinstance(value, str) and len(value) > 256:
        return ["content", archive.store(value)]
    return ["value", value]


def _unpack(archive: Archive, field: list[Any]) -> Any:
    tag, value = field
    if tag == "sequence":
        return archive.messages(value)
    if tag == "content":
        return archive.load(value)
    if tag == "object_ref":
        value = archive.load(value)
        tag = "object"
    if tag == "object":
        return {key: _unpack(archive, item) for key, item in value.items()}
    if tag == "value":
        return value
    raise ValueError("invalid Session checkpoint reference")


def checkpoint_cursor(
    archive: Archive,
    payload: dict[str, Any],
    *,
    last_request_id: str | None,
    receipt_window: str,
    legacy_base: str | None,
) -> dict[str, Any]:
    fields = dict(payload)
    fields.pop("schema_version", None)
    fields.setdefault("next_step_index", 0)
    cursor = {key: fields.pop(key) for key in CURSOR_FIELDS if key in fields}
    messages = fields.pop("messages", [])
    # Message and tool windows share the exact same nodes used by frozen requests.
    tools = fields.pop("tool_specifications", None)
    fields.pop("tool_history", None)
    return {
        **cursor,
        "schema_version": "2.0",
        "last_agent_request_id": last_request_id,
        "window": archive.window(messages),
        "tool_catalog": archive.window(tools) if tools is not None else None,
        "receipt_window": receipt_window,
        "state": archive.store({k: pack_field(archive, v) for k, v in fields.items()}),
        "has_harness_publication": fields.get("last_harness_compaction") is not None,
        "legacy_base": legacy_base,
    }


def resume_messages(
    archive: Archive, fields: dict[str, Any], boundary: RequestBoundary
) -> list[Any]:
    """A published replacement (compaction) supersedes the previous request's base."""
    working: list[Any] = fields["messages"]
    if "working" not in boundary:
        return working
    old = archive.messages(boundary["working"])
    if working[: len(old)] != old:
        return working
    submitted = archive.messages(boundary["messages"])
    if fields.get("append_only_state") is None and old and submitted:
        # Context renders memory onto the legacy system message and inserts stable
        # publications after the root. Keep the selected/clipped dialogue, but give
        # the renderer its logical root again instead of feeding its output back.
        from patchloop.context.engine import MEMORY_PREFIX
        from patchloop.prompt_cache.publication import MEMORY_DELTA_PREFIX, MEMORY_SNAPSHOT_PREFIX

        count = fields.get("prompt_prefix_message_count", 2)
        start = count
        while (
            start < len(submitted)
            and submitted[start]["role"] == "system"
            and submitted[start]["content"].startswith(
                (MEMORY_SNAPSHOT_PREFIX, MEMORY_DELTA_PREFIX)
            )
        ):
            start += 1
        tail = submitted[start:]
        # The legacy allocator can summarize dropped groups inside the first system
        # message. Preserve that evidence when the source groups were clipped.
        base = [old[0], *submitted[1:count]]
        summary = submitted[0]["content"].removeprefix(base[0]["content"] + "\n\n")
        if summary.startswith(MEMORY_PREFIX):
            tail.insert(0, {**base[0], "content": summary})
        submitted = [*base, *tail]
    return [*submitted, *working[len(old) :]]


def expand_cursor(archive: Archive, cursor: dict[str, Any], receipts: list[Any]) -> dict[str, Any]:
    state = archive.load(cursor["state"])
    fields = {key: _unpack(archive, field) for key, field in state.items()}
    fields.update({key: cursor[key] for key in CURSOR_FIELDS if key in cursor})
    fields.update(
        schema_version="1.0",
        messages=archive.messages(cursor["window"]),
        tool_history=receipts,
        tool_specifications=None
        if cursor["tool_catalog"] is None
        else archive.messages(cursor["tool_catalog"]),
    )
    # A plan mutation may have committed after this cursor's last full publication.
    if cursor.get("plan_ref"):
        fields["plan"] = archive.load(cursor["plan_ref"])
    return fields
