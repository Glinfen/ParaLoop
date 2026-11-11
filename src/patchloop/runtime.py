"""Compatibility exports for the agent execution entry point."""

from patchloop.agent_loop import AgentRuntime
from patchloop.context.prompts import SYSTEM_PROMPT

__all__ = ["SYSTEM_PROMPT", "AgentRuntime"]
