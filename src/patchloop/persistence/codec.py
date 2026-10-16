"""Continuation-preserving serialization, redaction and legacy JSON adapters."""

from __future__ import annotations

import json

from pydantic import BaseModel, ValidationError

from patchloop.domain import (
    Task,
)
from patchloop.execution.models import (
    Effect,
)
from patchloop.persistence.resources import StoreResources
from patchloop.persistence_contracts import (
    CheckpointSchemaError,
)
from patchloop.security import persist_tool_arguments
from patchloop.session.models import Session, Turn
from patchloop.storage import decode_task_payload


def _decode_task_payload(payload_json: str) -> Task:
    return decode_task_payload(payload_json)


def _adapt_checkpoint_json[ModelT: BaseModel](
    payload_json: str, model_type: type[ModelT]
) -> ModelT:
    try:
        payload = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError) as exc:
        raise CheckpointSchemaError("checkpoint payload is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise CheckpointSchemaError("checkpoint payload must be a JSON object")
    schema_version = payload.get("schema_version", "1.0")
    if schema_version != "1.0":
        raise CheckpointSchemaError(f"checkpoint schema {schema_version} is not supported")
    payload["schema_version"] = "1.0"
    try:
        return model_type.model_validate(payload)
    except ValidationError as exc:
        raise CheckpointSchemaError(
            f"checkpoint payload does not satisfy the {model_type.__name__} schema"
        ) from exc


def redacted_json(resources: StoreResources, model: BaseModel) -> str:
    payload = resources.continuation_codec.to_storage(model.model_dump(mode="json"))
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def redacted_model[ModelT: BaseModel](
    resources: StoreResources, model: BaseModel, model_type: type[ModelT]
) -> ModelT:
    return model_type.model_validate(
        resources.continuation_codec.to_storage(model.model_dump(mode="json"))
    )


def canonical_payload(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def redacted_session(resources: StoreResources, session: Session) -> Session:
    return Session.model_validate(resources.redactor.redact(session.model_dump(mode="json")))


def redacted_turn(resources: StoreResources, turn: Turn) -> Turn:
    return Turn.model_validate(resources.redactor.redact(turn.model_dump(mode="json")))


def redacted_task(resources: StoreResources, task: Task) -> Task:
    return Task.model_validate(resources.redactor.redact(task.model_dump(mode="json")))


def redacted_effect(resources: StoreResources, effect: Effect) -> Effect:
    persisted = persist_tool_arguments(
        effect.arguments_summary,
        credential_bindings=effect.credential_bindings,
        redactor=resources.redactor,
    )
    normalized = effect.model_copy(
        update={
            "arguments_summary": persisted.arguments,
            "credential_bindings": persisted.credential_bindings,
            "redacted_argument_paths": persisted.redacted_paths,
        }
    )
    return redacted_model(resources, normalized, Effect)
