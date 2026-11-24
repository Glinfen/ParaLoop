"""Versioned interface notices and a write-local receipt for the paired trial."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from dataclasses import asdict
from typing import Annotated

from pydantic import Field, StringConstraints

from patchloop.events import SessionEvent
from patchloop.execution.models import EffectStatus
from patchloop.execution.policy import digest
from patchloop.intelligence.index import decode_python, is_test_path
from patchloop.project.conflict_probe import MAX_FILE
from patchloop.project.interfaces import InterfaceChange, changes, saw_definition, touched
from patchloop.project.models import ProjectConflict, ProjectTask
from patchloop.project.shared_work import SharedWork
from patchloop.tools.base import PermissionLevel, Tool, ToolContext, ToolInputModel
from patchloop.workspace.git import GitError
from patchloop.workspace.ownership import WorkspaceConflict, file_state, safe_path

Answer = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
INSPECTION_ERRORS = (OSError, ValueError, KeyError, GitError, WorkspaceConflict, ProjectConflict)
INSTRUCTION = (
    "A sibling changed an interface that your worktree still uses. The candidate replacement "
    "is inferred and may be absent. respond_interface records your dependency, implementation "
    "decision and a concrete joint check for your peer. You may decide the work is independent. "
    "Continue unrelated work without waiting. Each original task is still checked separately."
)


class InterfaceReceipt(ToolInputModel):
    interface_id: str = Field(pattern=r"^[a-f0-9]{20}$")
    depends_on: Answer
    plan: Answer
    joint_check: Answer


class InterfaceCoordination(SharedWork):
    def snapshots(self, peer: ProjectTask) -> Iterator[tuple[str, bytes, bytes, str, str]]:
        if peer.artifact_sha and peer.manifest:
            paths = set(peer.manifest.paths)
            for path in self.probe.readable(self.job, peer, paths):
                if not path.endswith(".py") or is_test_path(path) or not peer.manifest.paths[path]:
                    continue
                try:
                    base = self.service.git.blob(self.project.repository, peer.start_sha, path)
                    current = self.service.git.blob(
                        self.project.repository, peer.artifact_sha, path
                    )
                except GitError:
                    continue
                if max(len(base), len(current)) <= MAX_FILE:
                    yield path, base, current, "frozen_input", peer.artifact_sha
            return
        edits = self.probe.edits(peer)
        if not edits:
            return
        paths = {p for p in edits.changes if p.endswith(".py") and not is_test_path(p)}
        for path in self.probe.readable(self.job, peer, paths):
            record = edits.changes[path]
            effect = self.store.get_effect(record.effect_ids[-1])
            if effect.status != EffectStatus.SUCCEEDED or effect.task_id != peer.runtime_id:
                continue
            local = safe_path(edits.workspace.effective_root, path)
            if local.stat().st_size > MAX_FILE or len(record.baseline.content_base64 or "") > 4 * (
                MAX_FILE // 3 + 1
            ):
                continue
            self.probe.workspace.check_managed_identity(edits.workspace)
            state = file_state(local)
            if state.kind == "text" and state.digest == record.agent_expected_digest:
                yield (
                    path,
                    base64.b64decode(record.baseline.content_base64 or ""),
                    base64.b64decode(state.content_base64 or ""),
                    "recorded_edit",
                    state.digest,
                )

    def interfaces(self) -> Iterator[tuple[ProjectTask, InterfaceChange, dict]]:
        for sibling in self.store.projects.tasks(self.project.id):
            if sibling.id == self.job.id or sibling.repair_for:
                continue
            try:
                peer = self.peer(sibling.id, active=False)
                for path, base, current, source, revision in self.snapshots(peer):
                    for change in changes(path, decode_python(base), decode_python(current)):
                        issue = digest([peer.id, self.job.id, asdict(change)])[:20]
                        yield (
                            peer,
                            change,
                            {
                                "interface_id": issue,
                                "peer": peer.id,
                                **asdict(change),
                                "source": source,
                                "revision": revision,
                                "instruction": INSTRUCTION,
                            },
                        )
            except INSPECTION_ERRORS:
                continue

    def notice(self, data: dict) -> SessionEvent:
        issue = data["interface_id"]
        return self._stored(self.job, "interface_notice", issue) or self._record(
            "interface_notice", issue, data
        )

    def next_messages(self) -> list[SessionEvent]:
        messages = super().next_messages()
        reads = {}
        for call, result in self.store.list_committed_tool_calls(self.job.runtime_id):
            if call.name == "read_file" and result.success:
                path = call.arguments.get("path")
                if isinstance(path, str):
                    reads.setdefault(path.removeprefix("./"), []).append(result.output)
        for _, change, data in self.interfaces():
            event = self._stored(self.job, "interface_notice", data["interface_id"])
            if not event and any(saw_definition(s, change) for s in reads.get(change.path, ())):
                event = self.notice(data)
            if event and not self._admitted(event):
                messages.append(event)
        for event in self.store.list_events(self.job.session_id):
            if event.type == "project/interface_peer_receipt" and not self._admitted(event):
                try:
                    peer = self.peer(event.data["from_task"], active=False)
                    if self.probe.readable(self.job, peer, {event.data["path"]}):
                        messages.append(event)
                except INSPECTION_ERRORS:
                    continue
        return messages

    def before_write(self, path: str, before: str | None, after: str, call_id: str) -> None:
        if (
            not path.endswith(".py")
            or is_test_path(path)
            or max(len(before or ""), len(after)) > MAX_FILE
        ):
            return
        holds = []
        for _, change, data in self.interfaces():
            if not touched(change, path, before or "", after):
                continue
            issue = data["interface_id"]
            event = self.notice(data)
            receipt = self._stored(self.job, "interface_receipt", issue)
            if not self._admitted(event):
                outcome = "show_notice_first"
            elif receipt:
                outcome = "allowed_with_receipt"
            elif self.project.coordination == "receipt_required_v1":
                outcome = "receipt_required"
            else:
                outcome = "allowed_without_receipt"
            key = f"{issue}/{call_id}"
            if not self._stored(self.job, "interface_write", key):
                self._record(
                    "interface_write",
                    key,
                    {
                        "interface_id": issue,
                        "path": path,
                        "call_id": call_id,
                        "outcome": outcome,
                    },
                )
            if outcome in {"show_notice_first", "receipt_required"}:
                holds.append(issue)
        if holds:
            action = (
                "Call respond_interface for each ID, then retry this edit."
                if self.project.coordination == "receipt_required_v1"
                else "Inspect the notice. Retry this edit directly or call respond_interface."
            )
            raise ValueError(
                f"Interface review before writing {path}. No file changed. IDs: "
                + ", ".join(holds)
                + ". "
                + action
                + " Unrelated edits can proceed."
            )

    def respond(self, args: InterfaceReceipt, context: ToolContext) -> str:
        if (context.task_id, context.session_id) != (self.job.runtime_id, self.job.session_id):
            raise PermissionError("interface receipt is addressed to a different task")
        issue = args.interface_id
        notice = self._stored(self.job, "interface_notice", issue)
        if not notice or not self._admitted(notice):
            raise ValueError("use the interface_id from an admitted notice")
        if not any(d["interface_id"] == issue for _, _, d in self.interfaces()):
            return "This interface version no longer applies. Continue against the current version."
        peer = self.peer(notice.data["peer"], active=False)
        existing = self._stored(self.job, "interface_receipt", issue)
        decision = existing or self._record("interface_receipt", issue, args.model_dump())
        if not self._stored(peer, "interface_peer_receipt", issue):
            channel = SharedWork(self.service, self.project, peer)
            channel._record(
                "interface_peer_receipt",
                issue,
                {
                    **decision.data,
                    "from_task": self.job.id,
                    "path": notice.data["path"],
                    "symbol": notice.data["symbol"],
                },
            )
        return "Receipt recorded for this interface version. Continue without waiting."


class RespondInterface(Tool):
    name = "respond_interface"
    description = (
        "Record a decision about an addressed interface version. State the behavior you depend "
        "on, your plan (adapt, share or continue independently), and an observable joint check."
    )
    input_model = InterfaceReceipt
    permission = PermissionLevel.WRITE

    def __init__(self, channel: InterfaceCoordination):
        self.channel = channel

    def run(self, arguments: InterfaceReceipt, context: ToolContext) -> str:
        return self.channel.respond(arguments, context)
