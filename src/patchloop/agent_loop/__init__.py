"""Synchronous agent execution entry point."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from patchloop.agent_loop.runtime import AgentRuntime

__all__ = ["AgentRuntime"]


def __getattr__(name: str) -> type[AgentRuntime]:
    if name == "AgentRuntime":
        from patchloop.agent_loop.runtime import AgentRuntime

        return AgentRuntime
    raise AttributeError(name)
