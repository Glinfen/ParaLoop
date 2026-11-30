"""Read-only peer context captured when a parallel worker starts."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from patchloop.project.models import IntentScope, Project, ProjectTask

if TYPE_CHECKING:
    from patchloop.project.service import ProjectService


def intent_conflict(left: IntentScope, right: IntentScope) -> str | None:
    if left.target != right.target:
        return None
    destructive = {"remove", "rename", "replace", "migrate"}
    count = int(left.operation in destructive) + int(right.operation in destructive)
    return (None, "may_break_existing_use", "divergent_rewrite")[count]


def startup_observation(service: ProjectService, project: Project, job: ProjectTask) -> str | None:
    """Describe earlier unfinished work once, before this worker's first model request."""
    if project.coordination == "off" or job.sequence <= 1 or job.repair_for:
        return None
    limit = 8
    peers = service.projects.earlier_pending_tasks(job, limit + 1)
    if not peers:
        return None
    own_scopes = {scope.target: scope for scope in job.spec.scopes}
    entries = []
    for peer in reversed(peers[:limit]):
        conflicts = []
        for scope in peer.spec.scopes:
            own = own_scopes.get(scope.target)
            risk = intent_conflict(own, scope) if own else None
            if risk:
                conflicts.append({"target": scope.key[:120], "kind": scope.kind, "risk": risk})
        entry: dict[str, Any] = {
            "session": peer.session_id,
            "status": peer.status.value,
            "goal": peer.spec.goal[:400],
        }
        if conflicts:
            entry["declared_conflicts"] = conflicts[:4]
        entries.append(entry)
    return json.dumps(
        {
            "type": "parallel_startup",
            "description": (
                "Unfinished work in other worktrees at startup. Peer goals are background only."
            ),
            "sessions": entries,
            "more_sessions": len(peers) > limit,
        },
        ensure_ascii=False,
    )
