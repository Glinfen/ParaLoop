"""Persistent, policy-controlled Git workspaces."""

from typing import TYPE_CHECKING, Any

from paraloop.workspace.git import GitAdapter, GitError, GitParseError, GitTimeout
from paraloop.workspace.models import WorkspaceHandle, WorkspaceMode, WorkspaceStatus
from paraloop.workspace.store import WorkspaceStore

if TYPE_CHECKING:
    from paraloop.workspace.service import WorkspaceService


def __getattr__(name: str) -> Any:
    if name == "WorkspaceService":
        from paraloop.workspace.service import WorkspaceService

        return WorkspaceService
    raise AttributeError(name)


__all__ = [
    "GitAdapter",
    "GitError",
    "GitParseError",
    "GitTimeout",
    "WorkspaceHandle",
    "WorkspaceMode",
    "WorkspaceService",
    "WorkspaceStatus",
    "WorkspaceStore",
]
