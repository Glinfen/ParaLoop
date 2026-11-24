"""Voluntary work sharing between original tasks, on the normal worker request boundary."""

from __future__ import annotations

import base64
import hashlib
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import Field

from patchloop.events import SessionEvent
from patchloop.execution.models import EffectStatus
from patchloop.project.coordination import DirectedCoordination, is_live
from patchloop.project.models import WORK_SHARING_MODES, JobStatus, ProjectConflict, ProjectTask
from patchloop.tools.base import PermissionLevel, Tool, ToolContext, ToolInputModel
from patchloop.workspace.git import GitError
from patchloop.workspace.models import OwnershipKind
from patchloop.workspace.ownership import WorkspaceConflict, file_state, safe_path


class PeerMessage(ToolInputModel):
    peer: str = Field(pattern=r"^[a-f0-9]{32}$")
    message: str = Field(min_length=1, max_length=320)


class WorkOffer(PeerMessage):
    owner: Literal["self", "peer"]


class WorkPeer(ToolInputModel):
    peer: str = Field(pattern=r"^[a-f0-9]{32}$")


class WorkPart(WorkPeer):
    path: str = Field(min_length=1)


def text_merge(base: str | None, local: str | None, shared: str) -> str:
    if local in (base, shared):
        return shared
    if local is None or base is None:
        raise ValueError("path creation/deletion conflicts with the peer contribution")
    with TemporaryDirectory(prefix="patchloop-work-part-") as scratch:
        for name, value in (("local", local), ("base", base), ("shared", shared)):
            (Path(scratch) / name).write_bytes(value.encode("utf-8"))
        merged = subprocess.run(
            ["git", "merge-file", "-p", "--", "local", "base", "shared"],
            cwd=scratch,
            capture_output=True,
            timeout=5,
        )
    if merged.returncode:
        raise ValueError("peer contribution conflicts with local edits; workspace untouched")
    return merged.stdout.decode("utf-8")


class SharedWork(DirectedCoordination):
    """The two study arms share the same brief, path update and short note channel."""

    def event(self, job: ProjectTask, kind: str, peer: ProjectTask, number: int = 0):
        return self._stored(job, kind, f"{peer.id}/{number}")

    def put(self, kind: str, peer: ProjectTask, data: dict, number: int = 0):
        return self._record(kind, f"{peer.id}/{number}", {"peer": peer.id, **data})

    def peer(self, peer_id: str, *, active: bool = True) -> ProjectTask:
        jobs = {j.id: j for j in self.store.projects.tasks(self.project.id)}
        own, other = jobs.get(self.job.id), jobs.get(peer_id)
        if (
            own is None
            or not is_live(own)
            or other is None
            or other.id == own.id
            or other.repair_for
            or other.cancel_requested
            or own.start_sha != other.start_sha
            or (active and not is_live(other))
            or other.status in {JobStatus.CANCELLED, JobStatus.FAILED, JobStatus.ENVIRONMENT_ERROR}
        ):
            raise ValueError("no eligible sibling for this operation; continue your own work")
        return other

    def received(self, peer: ProjectTask, kind: str, number: int = 0) -> SessionEvent | None:
        outgoing = self.event(peer, kind, self.job, number)
        if not outgoing:
            return None
        name = "heard_" + kind
        existing = self.event(self.job, name, peer, number)
        if existing and self._admitted(existing):
            return None
        data = {k: v for k, v in outgoing.data.items() if k not in {"peer", "content", "base_text"}}
        if kind == "part" and not self.probe.readable(self.job, peer, {data["path"]}):
            return None
        return existing or self.put(name, peer, data, number)

    def next_messages(self) -> list[SessionEvent]:
        messages = []
        for sibling in self.store.projects.tasks(self.project.id):
            try:
                peer = self.peer(sibling.id, active=False)
                if is_live(peer):
                    brief = self.event(self.job, "peer_brief", peer)
                    if not brief:
                        edits = self.probe.edits(peer)
                        paths = (
                            self.probe.readable(self.job, peer, set(edits.changes)) if edits else []
                        )
                        brief = self.put(
                            "peer_brief",
                            peer,
                            {
                                "goal": peer.spec.goal[:1800],
                                "confirmed_paths": paths[:6],
                                "instruction": "This sibling has an independent user requirement. "
                                "You may exchange short notes. Use available tools when they help "
                                "avoid duplicate work. Continue your own work without waiting. "
                                "Both original tasks are checked independently and together.",
                            },
                        )
                    if not self._admitted(brief):
                        messages.append(brief)
                kinds = [("note", n) for n in range(1, 4)]
                if self.project.coordination in WORK_SHARING_MODES:
                    kinds += [("offer", 0), ("accept", 0), *(("part", n) for n in range(1, 4))]
                for kind, n in kinds:
                    event = self.received(peer, kind, n)
                    if event:
                        messages.append(event)
            except (ValueError, KeyError, OSError, GitError, ProjectConflict, WorkspaceConflict):
                continue
        return messages

    def perform(self, action: str, args: WorkPeer | PeerMessage, context: ToolContext) -> str:
        if (context.task_id, context.session_id) != (self.job.runtime_id, self.job.session_id):
            raise PermissionError("worker identity mismatch")
        if action != "note" and self.project.coordination not in WORK_SHARING_MODES:
            raise ValueError("work sharing is unavailable")
        peer = self.peer(args.peer, active=action != "part")
        if action == "note":
            for n in range(1, 4):
                if not self.event(self.job, action, peer, n):
                    self.put(action, peer, {"message": args.message}, n)
                    return "Delivered to the sibling inbox. Continue your task."
            raise ValueError("all three short notes to this sibling were used")
        if action == "offer":
            if self.event(peer, action, self.job) or self.event(self.job, action, peer):
                raise ValueError("this pair already has a proposal; inspect the peer notice")
            owner = self.job.id if args.owner == "self" else peer.id
            self.put(action, peer, {"owner": owner, "message": args.message})
            return "Proposal sent. Work on independent parts while your sibling decides."
        if action == "accept":
            offer = self.event(peer, "offer", self.job)
            notice = self.event(self.job, "heard_offer", peer)
            if not offer or not notice or not self._admitted(notice):
                raise ValueError("no addressed proposal received")
            # Simultaneous proposals are arbitrated by their authors' stable project sequence.
            if self.event(self.job, "offer", peer) and self.job.sequence < peer.sequence:
                raise ValueError("your earlier-sequence proposal takes precedence")
            self.put(action, peer, {"owner": offer.data["owner"], "message": offer.data["message"]})
            return "Accepted. The named owner may publish a ready contribution."
        agreement = self.event(self.job, "accept", peer) or self.event(peer, "accept", self.job)
        if not agreement or agreement.data["owner"] != self.job.id:
            raise ValueError("only the agreed owner can publish a work part")
        return self.publish(peer, args.path, context)

    def publish(self, peer: ProjectTask, path: str, context: ToolContext) -> str:
        if not self.probe.readable(self.job, peer, {path}):
            raise ValueError("this path cannot be shared by these two tasks")
        handle = context.workspace
        if not handle or handle.session_id != self.job.session_id or not handle.managed_worktree:
            raise ValueError("a managed development checkout is required")
        self.probe.workspace.check_managed_identity(handle)
        rec = next((c for c in self.store.list_changes(handle.id) if c.path == path), None)
        if not rec or rec.ownership != OwnershipKind.AGENT or not rec.effect_ids:
            raise ValueError("publish a file previously changed with a recorded edit tool")
        effect = self.store.get_effect(rec.effect_ids[-1])
        local = safe_path(handle.effective_root, path)
        if (
            effect.task_id != self.job.runtime_id
            or effect.status != EffectStatus.SUCCEEDED
            or not local.is_file()
            or local.stat().st_size > 256 * 1024
            or rec.baseline.kind not in {"text", "missing"}
            or not self.service.git.uses_text_merge(handle.effective_root, path)
        ):
            raise ValueError("only a confirmed ordinary text-file edit can be published")
        state = file_state(local)
        if state.kind != "text" or state.digest != rec.agent_expected_digest:
            raise ValueError("the file changed since the owner's confirmed edit")
        if (
            (rec.baseline.kind == "text" and rec.baseline.mode != state.mode)
            or (rec.baseline.kind == "missing" and (state.mode or 0) & 0o111)
            or len(rec.baseline.content_base64 or "") > 4 * (256 * 1024 // 3 + 1)
        ):
            raise ValueError("unsupported file mode or oversized baseline")

        def decode(value):
            return base64.b64decode(value).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

        text = decode(state.content_base64)
        base = decode(rec.baseline.content_base64) if rec.baseline.kind == "text" else None
        if base == text:
            raise ValueError("no contribution relative to the starting version")
        if any(self.store.redactor.redact_text(v) != v for v in (base, text) if v is not None):
            raise ValueError("redacted files cannot be shared")
        sha = hashlib.sha256(text.encode()).hexdigest()
        for n in range(1, 4):
            previous = self.event(self.job, "part", peer, n)
            if previous:
                if (previous.data["path"], previous.data["sha256"]) == (path, sha):
                    return f"already published as artifact {n}"
                continue
            self.put(
                "part",
                peer,
                {
                    "artifact": n,
                    "path": path,
                    "sha256": sha,
                    "base_text": base,
                    "content": text,
                    "source_effect": effect.id,
                },
                n,
            )
            return f"published artifact {n} for {path}; the recipient chooses whether to apply it"
        raise ValueError("all three artifact slots were used")

    def target(self, peer_id: str, n: int, path: str, local: str | None) -> str:
        if self.project.coordination not in WORK_SHARING_MODES:
            raise ValueError("work sharing is unavailable")
        peer = self.peer(peer_id, active=False)
        part = self.event(peer, "part", self.job, n)
        notice = self.event(self.job, "heard_part", peer, n)
        if (
            not part
            or not notice
            or not self._admitted(notice)
            or part.data["path"] != path
            or not self.probe.readable(self.job, peer, {path})
        ):
            raise ValueError("no readable, addressed artifact for this path")
        data = part.data
        if hashlib.sha256(data["content"].encode()).hexdigest() != data["sha256"]:
            raise ValueError("shared artifact integrity check failed")
        return text_merge(data["base_text"], local, data["content"])


class PeerTool(Tool):
    permission = PermissionLevel.WRITE

    def __init__(self, channel: SharedWork):
        self.channel = channel

    def run(self, arguments, context):
        return self.channel.perform(self.action, arguments, context)


class SendPeerNote(PeerTool):
    name, action, input_model = "send_peer_note", "note", PeerMessage
    description = "Send a short technical note to a named sibling. No reply or waiting is required."


class OfferWork(PeerTool):
    name, action, input_model = "offer_work_part", "offer", WorkOffer
    description = (
        "Propose assigning one small, still-needed piece to a single owner, either self "
        "or peer. Describe the concrete deliverable and interface. Both user goals stand."
    )


class AcceptWork(PeerTool):
    name, action, input_model = "accept_work_part", "accept", WorkPeer
    description = "Accept the named peer's proposed owner and deliverable if useful."


class PublishWork(PeerTool):
    name, action, input_model = "publish_work_part", "part", WorkPart
    description = (
        "As the agreed owner, publish your recorded UTF-8 code or test change for this "
        "path. The peer can apply the exact change by reference, including to a file "
        "with compatible local edits. Publish each ready path separately."
    )
