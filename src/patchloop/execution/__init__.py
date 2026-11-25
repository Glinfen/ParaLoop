"""Execution-domain models and ports."""

from typing import TYPE_CHECKING, Any

from patchloop.execution.models import (
    Approval,
    ApprovalStatus,
    ControlKind,
    ControlRequest,
    ControlStatus,
    Effect,
    EffectStatus,
    Execution,
    ExecutionStatus,
    RecoveryDisposition,
    RecoveryDispositionKind,
    SessionCheckpoint,
    WorkspaceLease,
)

if TYPE_CHECKING:
    from patchloop.session.recovery import RecoveryResolution, RecoveryService


def __getattr__(name: str) -> Any:
    if name in {"RecoveryResolution", "RecoveryService"}:
        from patchloop.session import recovery

        return getattr(recovery, name)
    raise AttributeError(name)


__all__ = [
    "Approval",
    "ApprovalStatus",
    "ControlKind",
    "ControlRequest",
    "ControlStatus",
    "Effect",
    "EffectStatus",
    "Execution",
    "ExecutionStatus",
    "RecoveryDisposition",
    "RecoveryDispositionKind",
    "RecoveryResolution",
    "RecoveryService",
    "SessionCheckpoint",
    "WorkspaceLease",
]
