"""Private source views for managed project commands. Only host-sealed bytes can be imported."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from patchloop.execution.edit_size import LargeDeletion, LargeDeletionRequired
from patchloop.execution.models import EffectStatus
from patchloop.execution.policy import ResourceKind, ResourceSelector
from patchloop.sandbox import SandboxError, resolve_command_workdir
from patchloop.workspace.models import FileState, OwnershipKind
from patchloop.workspace.native_submodules import SubmoduleUnavailable, below_module, module_mount
from patchloop.workspace.ownership import WorkspaceConflict, file_state, is_run_output, safe_path

if TYPE_CHECKING:
    from patchloop.persistence import SQLiteStore
    from patchloop.persistence_contracts import LeaseGuard
    from patchloop.sandbox import DockerSandbox, SandboxResult
    from patchloop.workspace.ownership import ChangeOwnershipLedger


class NativeFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str
    before: str | None
    after: FileState


class NativeCapture(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    task: str
    workspace: str
    base: str
    effect: str
    call: int
    execution: str
    command: str
    image: str
    files: tuple[NativeFile, ...]


def state_text(state: FileState) -> str | None:
    return base64.b64decode(state.content_base64 or "").decode() if state.kind == "text" else None


def native_reduction(
    change: NativeFile, before: FileState, reference: int | None
) -> LargeDeletion | None:
    check = LargeDeletion.inspect(
        change.path, state_text(before), state_text(change.after), reference
    )
    if check is not None and change.after.kind == "binary":
        blob = base64.b64decode(change.after.content_base64 or "")
        return check.model_copy(update={"after_hash": hashlib.sha256(blob).hexdigest()})
    return check


def _storage_key(identity: str) -> str:
    # Keep two nested keys within the Windows path budget. The original IDs are
    # verified against the database, and file contents use full SHA-256 digests.
    return hashlib.blake2b(identity.encode(), digest_size=16).hexdigest()


def private_root(database: Path, task: str) -> Path:
    directory = database.parent / "native-commands" / _storage_key(task)
    if any(p.is_symlink() or p.is_junction() for p in (directory.parent, directory)):
        raise ValueError("native command storage was replaced with a link")
    return directory


def selection_path(root: Path, effect: str) -> Path:
    return root / "selections" / (_storage_key(effect) + ".json")


@contextmanager
def closing_native_workspace(database: Path, task: str | None) -> Iterator[None]:
    root = private_root(database, task) if task else None
    if root and (root / "install.json").exists():
        raise WorkspaceConflict("native file installation must settle before cleanup")
    yield
    if root and root.is_dir():
        shutil.rmtree(root)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=True, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def declared_paths(command: list[str], explicit: list[str], workdir: str | None) -> tuple[str, ...]:
    paths = list(explicit)
    if (
        not paths
        and command[:2] == ["gofmt", "-w"]
        and all(name.endswith(".go") and not name.startswith("-") for name in command[2:])
    ):
        paths = [(PurePosixPath(workdir or ".") / name).as_posix() for name in command[2:]]
    normalized = {ResourceSelector(kind=ResourceKind.PATH, value=p).value for p in paths}
    if any(PurePosixPath(p).as_posix() != p or p == "." for p in normalized):
        raise ValueError("write_paths must name exact repository-relative files")
    return tuple(sorted(normalized))


def _stamp(path: Path) -> list[int]:
    s = path.lstat()
    return [s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def _input_digest(path: Path) -> str:
    if path.is_symlink():
        return "symlink:" + os.readlink(path)
    with path.open("rb") as source:
        h = hashlib.file_digest(source, "sha256")
        h.update(b"\0mode:" + str(stat.S_IMODE(os.fstat(source.fileno()).st_mode)).encode())
    return h.hexdigest()


def _unchanged(path: Path, stamp: list[int], fingerprint: str | None) -> bool:
    if not os.path.lexists(path) or _stamp(path) != stamp:
        return False
    # Windows ctime can be the creation time. Restoring mtime on a same-size write
    # must not let a previous command's bytes leak into the next command's input.
    return os.name != "nt" or _input_digest(path) == fingerprint


def _copy_path(root: Path, name: str) -> Path:
    # A frozen source symlink may be copied as a link. Never traverse a link in a parent.
    parent = PurePosixPath(name).parent
    if parent != PurePosixPath("."):
        safe_path(root, parent.as_posix())
    ResourceSelector(kind=ResourceKind.PATH, value=name)
    return root / name


class NativeCommandWorkspace:
    def __init__(
        self,
        store: SQLiteStore,
        ledger: ChangeOwnershipLedger,
        task: str,
        sandbox: DockerSandbox,
        guard: LeaseGuard,
    ) -> None:
        self.store = store
        self.ledger = ledger
        self.handle = ledger.handle
        self.repository = self.handle.effective_root.resolve()
        self.task = task
        self.sandbox = sandbox
        self.guard = guard
        self.root = private_root(store.path, task)
        if self.root.resolve().is_relative_to(self.repository):
            raise ValueError("native command storage must be outside the worker mount")
        self.view = self.root / "source"
        self.git_dir = self.handle.worktree_git_dir
        if self.git_dir is None or not self.handle.managed_worktree:
            raise ValueError("native commands require a managed worktree")
        self.inputs: dict[str, dict[str, Any]] = {}
        self.tracked: set[str] = set()
        self.modules: dict[str, str] = {}
        self.unavailable: dict[str, str] = {}

    def source_identity(self) -> dict[str, Any]:
        self.tracked, self.modules = self.ledger.git.command_index(self.repository, self.git_dir)
        identity = self.sandbox.prepare_native_source(self.repository, frozenset(self.modules))
        return {**identity, "gitlinks": self.modules} if self.modules else identity

    def _mount(self, path: str) -> tuple[Path, bool]:
        info = getattr(self.handle, "repository", None)
        checkouts = [self.repository]
        roots = (self.git_dir,)
        if info:
            checkouts.append(info.repository_root)
            roots += (info.common_dir, info.git_dir)
            if info.common_dir.name == ".git":
                # A project worker may be opened from a second, uninitialized worktree.
                checkouts.append(info.common_dir.parent)
        return module_mount(
            self.ledger.git,
            tuple(dict.fromkeys(checkouts)),
            roots,
            path,
            self.modules[path],
            self.root.parent / "submodule-trees",
        )

    def command_workdir(self, value: str) -> str:
        rel = ResourceSelector(kind=ResourceKind.PATH, value=value.replace("\\", "/")).value
        self.tracked, self.modules = self.ledger.git.command_index(self.repository, self.git_dir)
        module = below_module(rel, self.modules)
        if module is None:
            return (
                resolve_command_workdir(self.repository, value)
                .relative_to(self.repository)
                .as_posix()
            )
        snapshot, available = self._mount(module)
        if not available:
            raise SubmoduleUnavailable(module, self.modules[module])
        suffix = PurePosixPath(rel).parts[len(PurePosixPath(module).parts) :]
        resolve_command_workdir(snapshot, PurePosixPath(*suffix).as_posix())
        return rel

    def assert_parent_writes(self, paths: list[str] | tuple[str, ...]) -> None:
        if not paths:
            return
        _, modules = self.ledger.git.command_index(self.repository, self.git_dir)
        for path in paths:
            if module := below_module(path, modules):
                raise ValueError(f"submodule_read_only: {module}")

    def _names(self, root: Path) -> set[str]:
        assert self.git_dir is not None
        others = self.ledger.git.command_untracked_paths(self.repository, self.git_dir, root)
        return self.tracked | {p for p in others if below_module(p, self.modules) is None}

    def prepare(self, workdir: str | None = None) -> Path:
        self.ledger.assert_owned()
        identity = self.source_identity()
        if self.view.is_symlink() or self.view.is_junction():
            raise ValueError("private command view was replaced with a link")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.view.mkdir(mode=stat.S_IMODE(self.repository.stat().st_mode), exist_ok=True)
        masked = dict(identity["masks"])
        mounts = {}
        self.unavailable = {}
        for name, oid in self.modules.items():
            ResourceSelector(kind=ResourceKind.PATH, value=name)
            mounts[name], available = self._mount(name)
            if not available:
                self.unavailable[name] = oid
        if workdir and (module := below_module(workdir, self.unavailable)):
            raise SubmoduleUnavailable(module, self.unavailable[module])
        self.sandbox.bind_native_modules(self.view, mounts)
        for attempt in range(2):
            try:
                self._sync({**masked, **dict.fromkeys(mounts, True)})
                if workdir and workdir != ".":
                    safe_path(self.view, workdir).mkdir(parents=True, exist_ok=True)
                self.sandbox.prepare_general_execution(self.view)
                break
            except (OSError, ValueError, WorkspaceConflict, SandboxError):
                if attempt:
                    raise
                # A failed process can leave a file or a link where a directory belongs.
                # Rebuild just the mount. Sealed proposals live in sibling directories.
                shutil.rmtree(self.view)
                (self.root / "inputs.json").unlink(missing_ok=True)
                self.view.mkdir(mode=stat.S_IMODE(self.repository.stat().st_mode))
        return self.view

    def _sync(self, masked: dict[str, bool]) -> None:
        # Keep empty placeholders so Docker applies each protected mount at both aliases.
        for name, directory in masked.items():
            target = self.view / name
            if any(
                p.is_symlink() or p.is_junction()
                for p in (target, *target.parents)
                if p.is_relative_to(self.view)
            ):
                raise ValueError("invalid protected mount in private command view")
            target.parent.mkdir(parents=True, exist_ok=True)
            if directory:
                target.mkdir(exist_ok=True)
            else:
                target.touch(exist_ok=True)
        catalog = self.root / "inputs.json"
        old = json.loads(catalog.read_bytes()) if catalog.is_file() else {}
        names = self._names(self.repository)
        tracked = self.ledger.baseline.files
        inputs = {}
        for name in sorted(names | self._names(self.view) | old.keys()):
            if any(
                part.as_posix() in masked
                for part in (PurePosixPath(name), *PurePosixPath(name).parents)
            ):
                continue
            if name not in tracked and is_run_output(name):
                continue
            target = _copy_path(self.view, name)
            source = _copy_path(self.repository, name)
            if name not in names or not os.path.lexists(source):
                target.unlink(missing_ok=True)
                continue
            source_stamp = _stamp(source)
            previous = old.get(name)
            if (
                previous
                and _unchanged(source, previous["source"], previous["digest"])
                and _unchanged(target, previous["view"], previous["digest"])
            ):
                inputs[name] = previous
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            if source.is_symlink():
                # The backend preflight already validated this exact frozen link.
                target.symlink_to(os.readlink(source))
                fingerprint = "symlink:" + os.readlink(source)
            else:
                if not stat.S_ISREG(source_stamp[2]):
                    raise ValueError(f"unsupported native input: {name}")
                shutil.copy2(source, target)
                fingerprint = _input_digest(target)
            if source_stamp != _stamp(source):
                raise ValueError(f"workspace changed during command preparation: {name}")
            inputs[name] = {"source": source_stamp, "view": _stamp(target), "digest": fingerprint}
        # Restoring a changed .gitignore may reveal leftovers from a failed command.
        # Remove them before attributing any new files to this invocation.
        for name in self._names(self.view) - names - set(inputs):
            if not is_run_output(name) and not any(
                p.as_posix() in masked for p in (PurePosixPath(name), *PurePosixPath(name).parents)
            ):
                _copy_path(self.view, name).unlink(missing_ok=True)
        if inputs != old or not catalog.exists():
            save_json(catalog, inputs)
        self.inputs = inputs

    def capture(
        self,
        effect: str,
        call_id: str,
        result: SandboxResult,
        *,
        check_only: bool,
    ) -> NativeCapture | None:
        if result.exit_code or result.oom_killed:
            return None
        if not result.execution_id or not result.managed_command_id or not result.image_id:
            raise ValueError("native command has no supervised completion identity")
        managed = self.store.list_managed_commands(self.guard.execution_id)
        if result.execution_id != self.guard.execution_id or not any(
            m.id == result.managed_command_id
            and m.status == "exited"
            and m.backend == "docker"
            and m.purpose == "workload"
            for m in managed
        ):
            raise ValueError("native command did not finish under this worker lease")
        identity = self.sandbox.prepare_general_execution(self.view)
        if result.image_id != identity["image"]:
            raise ValueError("native command completed in a different image")
        masked = dict(identity["masks"])
        changes = []
        names = self._names(self.view)
        ignored = self.ledger.git.ignored_paths(self.repository, names - self.inputs.keys())
        for name in sorted((self.inputs.keys() | names) - ignored):
            parts = PurePosixPath(name)
            if any(p.as_posix() in masked for p in (parts, *parts.parents)):
                continue
            if name not in self.ledger.baseline.files and is_run_output(name):
                continue
            path = _copy_path(self.view, name)
            original = self.inputs.get(name)
            before = original["digest"] if original else None
            if original and _unchanged(path, original["view"], before):
                continue
            if path.is_symlink() and before == "symlink:" + os.readlink(path):
                continue
            after = file_state(safe_path(self.view, name))
            if before == after.digest:
                continue
            if after.kind not in {"missing", "text", "binary"} or (after.mode or 0) & ~0o777:
                raise ValueError(f"unsupported native output: {name}")
            if check_only:
                raise ValueError(
                    f"test modified source in its private view: {name}; verification is invalid"
                )
            changes.append(NativeFile(path=name, before=before, after=after))
        if not changes:
            return None
        ordinal, _ = self.store.get_tool_call_sequence(self.task, call_id)
        capture = NativeCapture(
            task=self.task,
            workspace=self.handle.id,
            base=self.handle.base_revision or "",
            effect=effect,
            call=ordinal,
            execution=result.execution_id,
            command=result.managed_command_id,
            image=result.image_id,
            files=tuple(changes),
        )
        save_json(self.root / "captures" / f"{ordinal}.json", capture.model_dump(mode="json"))
        return capture

    def load(self, number: int) -> NativeCapture:
        path = self.root / "captures" / f"{number}.json"
        if not path.is_file():
            raise ValueError(f"no sealed changes for tool call {number} in this task")
        capture = NativeCapture.model_validate_json(path.read_bytes())
        source = self.store.get_effect(capture.effect)
        if (
            capture.task,
            capture.workspace,
            capture.base,
            source.task_id,
            source.tool_name,
            source.status,
        ) != (
            self.task,
            self.handle.id,
            self.handle.base_revision,
            self.task,
            "run_command",
            EffectStatus.SUCCEEDED,
        ):
            raise ValueError("source is not a committed native command for this worker")
        return capture

    def large_deletions(
        self, capture: NativeCapture, numbers: list[int]
    ) -> tuple[LargeDeletion, ...]:
        reviews = []
        for n in numbers:
            change = capture.files[n - 1]
            before = file_state(safe_path(self.repository, change.path))
            if before.kind != "text" or before.digest != change.before:
                continue
            reference = self.store.edit_reference_lines(self.task, change.path)
            if reference is None:
                baseline = state_text(self.ledger.baseline.files.get(change.path, FileState()))
                reference = len(baseline.splitlines()) if baseline is not None else None
            if review := native_reduction(change, before, reference):
                reviews.append(review)
        return tuple(reviews)

    def select(self, effect: str, capture: NativeCapture, numbers: list[int]) -> None:
        self.assert_parent_writes([f.path for f in capture.files])
        # Do not turn a ledger refresh's unconfirmed isolated change into an agent write.
        previous = {r.path: r for r in self.store.list_changes(self.handle.id)}
        dirty_baseline = {item.path for item in self.ledger.baseline.status.paths}
        accepted: set[str] = set()
        if capture.effect != effect:
            for receipt in self.store.list_effects(self.task):
                writes = receipt.reconciliation_evidence.get("native_writes", {})
                if (
                    receipt.status == EffectStatus.SUCCEEDED
                    and writes.get("source_effect") == capture.effect
                ):
                    accepted.update(f["path"] for f in writes["files"])
        pending = []
        for n in numbers:
            if n < 1 or n > len(capture.files):
                raise ValueError("unknown native path number")
            change = capture.files[n - 1]
            record = previous.get(change.path)
            baseline = self.ledger.baseline.files.get(change.path, FileState())
            expected = record.agent_expected_digest if record else baseline.digest
            current = file_state(safe_path(self.repository, change.path)).digest
            if change.path in accepted:
                if (
                    not record
                    or record.ownership != OwnershipKind.AGENT
                    or current != change.after.digest
                    or expected != current
                ):
                    raise ValueError(f"previously accepted output has changed: {change.path}")
                continue
            if (
                change.path in dirty_baseline
                or (
                    record
                    and (record.ownership is not OwnershipKind.AGENT or not record.effect_ids)
                )
                or expected != change.before
                or current != change.before
            ):
                raise ValueError(
                    f"native write conflicts with current file: {change.path}. Proposal retained."
                )
            pending.append(n)
        if pending:
            reviews = self.large_deletions(capture, pending)
            if reviews:
                claim = self.store.get_effect(effect)
                if not (
                    claim.task_id == self.task
                    and claim.consumed_exact_approval
                    and claim.action_descriptor
                    and claim.action_descriptor.large_deletions == reviews
                ):
                    raise LargeDeletionRequired(reviews[0], capture.call)
            save_json(selection_path(self.root, effect), {"call": capture.call, "files": pending})
