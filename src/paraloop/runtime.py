"""Compatibility exports for the agent execution entry point."""

from paraloop.agent_loop import AgentRuntime
from paraloop.context.prompts import SYSTEM_PROMPT

__all__ = ["SYSTEM_PROMPT", "AgentRuntime"]
