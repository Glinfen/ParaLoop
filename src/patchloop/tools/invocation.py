"""Detached read invocations and coordinator-driven tool continuations."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import TypeVar

from pydantic import BaseModel

from patchloop.security import SecretRedactor
from patchloop.tools.base import Tool, ToolContext


@dataclass(frozen=True)
class ReadSnapshot:
    tool: Tool
    arguments: BaseModel
    repository: Path
    call_id: str
    contract: str
    output_policy: str
    exploration: str
    redactor: SecretRedactor
    cancellation: Event
    code_understanding_profile: str = "legacy_v1"
    python_code_intelligence: bool = True

    def run(self) -> ReadOutcome:
        # Only local mutable fields exist here. No store, ledger, gateway or logger
        # crosses this boundary, and authorization is re-established in this thread.
        context = ToolContext(self.repository)
        context.call_id = self.call_id
        context.tool_contract_version = self.contract
        context.tool_output_policy = self.output_policy
        context.exploration_policy = self.exploration
        context.code_understanding_profile = self.code_understanding_profile
        context.python_code_intelligence = self.python_code_intelligence
        context.read_redactor = self.redactor
        context.cancellation = self.cancellation
        error: BaseException | None = None
        output = ""
        try:
            output = context._run_policy_checked(self.tool, self.arguments)
        except BaseException as exc:
            error = exc
        return ReadOutcome(
            output, context.diagnostics, context.raw_history_capture, context.recent_paths, error
        )


@dataclass(frozen=True)
class ReadOutcome:
    output: str
    diagnostics: dict[str, object]
    history_capture: tuple[str, bool, int] | None
    recent_paths: list[str]
    error: BaseException | None = None


@dataclass(frozen=True)
class FinishReady:
    """A preparation rejection must also wait for its ordered commit slot."""

    def run(self) -> None:
        return None


T = TypeVar("T")
Invocation = ReadSnapshot | FinishReady
Continuation = Generator[Invocation, ReadOutcome | None, T]


def run_serial[T](flow: Continuation[T]) -> T:
    try:
        invocation = next(flow)
        while True:
            try:
                outcome = invocation.run()
            except BaseException as exc:
                invocation = flow.throw(exc)
            else:
                invocation = flow.send(outcome)
    except StopIteration as done:
        return done.value  # type: ignore[no-any-return]
