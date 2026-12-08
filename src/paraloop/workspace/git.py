"""Argument-vector Git adapter. No shell, network operations or ambient Git overrides."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

from paraloop.security import SecretRedactor
from paraloop.workspace.models import (
    PathStatus,
    RepositoryInfo,
    RepositoryState,
    RevisionRef,
    WorktreeInfo,
)


class GitError(RuntimeError):
    code = "git_error"


class GitUnavailable(GitError):
    code = "git_unavailable"


class GitTimeout(GitError):
    code = "git_timeout"


class GitParseError(GitError):
    code = "git_parse_error"


class MergeConflict(GitError):
    def __init__(self, paths: tuple[str, ...]) -> None:
        self.paths = paths
        super().__init__("Git merge conflict" + (": " + ", ".join(paths) if paths else ""))


class GitCommandError(GitError):
    code = "git_command_failed"

    def __init__(self, returncode: int, stderr: str) -> None:
        self.returncode = returncode
        self.stderr = SecretRedactor().redact_text(stderr)[:2048]
        super().__init__(self.stderr or f"Git exited with status {returncode}")


def canonical_path(path: Path) -> Path:
    return Path(os.path.normcase(str(path.resolve(strict=True))))


def parse_status(data: bytes) -> RepositoryState:
    """Parse porcelain v2 -z; paths are literal bytes, never C-quoted in this mode."""
    if data and not data.endswith(b"\0"):
        raise GitParseError("unterminated porcelain record")
    records = iter(data.split(b"\0")[:-1])
    paths: list[PathStatus] = []
    for record in records:
        if record.startswith(b"# "):
            continue
        prefix = record[:1]
        if prefix in {b"?", b"!"}:
            if not record.startswith(prefix + b" ") or len(record) < 3:
                raise GitParseError("invalid untracked/ignored record")
            paths.append(
                PathStatus(
                    path=os.fsdecode(record[2:]), untracked=prefix == b"?", ignored=prefix == b"!"
                )
            )
            continue
        size = {b"1": 8, b"2": 9, b"u": 10}.get(prefix)
        if size is None:
            raise GitParseError("unknown porcelain record")
        parts = record.split(b" ", size)
        if len(parts) != size + 1 or len(parts[1]) != 2 or len(parts[2]) != 4:
            raise GitParseError("invalid porcelain fields")
        if not re.fullmatch(rb"[.MADRCUT?!]{2}", parts[1]):
            raise GitParseError("invalid porcelain status")
        if not re.fullmatch(rb"N\.\.\.|S[.C][.M][.U]", parts[2]):
            raise GitParseError("invalid submodule status")
        original = None
        if prefix == b"2":
            original_bytes = next(records, None)
            if not original_bytes:
                raise GitParseError("rename missing original path")
            original = os.fsdecode(original_bytes)
        if not parts[-1]:
            raise GitParseError("empty porcelain path")
        paths.append(
            PathStatus(
                path=os.fsdecode(parts[-1]),
                original_path=original,
                index=chr(parts[1][0]),
                worktree=chr(parts[1][1]),
                submodule=parts[2].decode("ascii"),
                conflicted=prefix == b"u",
            )
        )
    return RepositoryState(paths=paths)


class GitAdapter:
    def __init__(self, *, executable: str = "git", timeout: float = 30) -> None:
        self.executable = executable
        self.timeout = timeout

    @staticmethod
    def _environment() -> dict[str, str]:
        env = {
            key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")
        }
        env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_LITERAL_PATHSPECS="1")
        return env

    def observe_workspace(self, repository: Path) -> dict[str, object]:
        """One bounded observation, sharing a deadline and byte allowance."""
        import threading
        from time import monotonic

        from paraloop.sandbox_output import (
            OutputCollectionError,
            OutputCollectionInterrupted,
            collect_process_output,
        )

        result: dict[str, object] = dict.fromkeys(
            ("head", "branch", "staged", "unstaged", "conflicts", "untracked"), "unknown"
        )
        result["availability"] = "unknown"
        deadline = monotonic() + 1.0
        remaining = 256 * 1024

        def run(args: list[str], *, first: bool = False) -> tuple[str, bool]:
            nonlocal remaining
            if monotonic() >= deadline or remaining <= 0:
                return "", False
            record = threading.Event()
            try:
                process = subprocess.Popen(
                    [
                        self.executable,
                        "-c",
                        f"core.hooksPath={os.devnull}",
                        "-c",
                        "core.fsmonitor=false",
                        "-c",
                        "core.untrackedCache=false",
                        *args,
                    ],
                    cwd=repository,
                    env=self._environment(),
                    shell=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError:
                return "", False

            def terminate(reason: str) -> None:
                if process.poll() is None:
                    process.kill()
                process.wait()

            try:
                captured = collect_process_output(
                    process,
                    max_output_chars=1,
                    deadline=deadline,
                    history_limit_bytes=remaining,
                    first_stdout_record=record if first else None,
                    interruption_probe=lambda: (
                        "first_record" if first and record.is_set() else None
                    ),
                    terminate=terminate,
                )
            except OutputCollectionInterrupted as exc:
                if exc.captured is None:
                    return "", False
                captured = exc.captured
            except OutputCollectionError:
                return "", False
            finally:
                terminate("cleanup")
            remaining -= min(remaining, captured.stdout_bytes + captured.stderr_bytes)
            complete = process.returncode == 0 and not captured.history_capture_incomplete
            return captured.stdout_history, complete

        status, complete = run(
            ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=no"]
        )
        # Header facts remain useful even when the path listing was truncated.
        for record in status.split("\0")[:-1]:
            if record.startswith("# branch.oid "):
                head = record.removeprefix("# branch.oid ")
                if head == "(initial)" or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
                    result["head"] = "unborn" if head == "(initial)" else head
            elif record.startswith("# branch.head "):
                result["branch"] = record.removeprefix("# branch.head ")
        if complete:
            try:
                state = parse_status(status.encode("utf-8"))
            except GitParseError:
                pass
            else:
                result.update(
                    staged=sum(p.index != "." and not p.conflicted for p in state.paths),
                    unstaged=sum(p.worktree != "." and not p.conflicted for p in state.paths),
                    conflicts=sum(p.conflicted for p in state.paths),
                )
        untracked, complete = run(["ls-files", "--others", "--exclude-standard", "-z"], first=True)
        if "\0" in untracked:
            result["untracked"] = True
        elif complete:
            result["untracked"] = False
        known = [v != "unknown" for k, v in result.items() if k != "availability"]
        result["availability"] = (
            "available" if all(known) else "partial" if any(known) else "unknown"
        )
        return result

    def _run(
        self,
        repository: Path,
        args: list[str],
        *,
        input_data: bytes | None = None,
        index_file: Path | None = None,
        offline: bool = False,
    ) -> bytes:
        result = self._result(
            repository, args, input_data=input_data, index_file=index_file, offline=offline
        )
        if result.returncode:
            raise GitCommandError(result.returncode, result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def _result(
        self,
        repository: Path,
        args: list[str],
        *,
        input_data: bytes | None = None,
        index_file: Path | None = None,
        offline: bool = False,
    ) -> subprocess.CompletedProcess[bytes]:
        env = self._environment()
        if offline:
            env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
        if args[:1] == ["check-ignore"]:
            # check-ignore rejects the 'literal' pathspec magic; callers prefix every
            # NUL-delimited filename with ./ so that an initial colon is ordinary data.
            env.pop("GIT_LITERAL_PATHSPECS", None)
        if index_file is not None:
            env["GIT_INDEX_FILE"] = str(index_file.resolve())
        try:
            return subprocess.run(
                [
                    self.executable,
                    "-c",
                    f"core.hooksPath={os.devnull}",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.untrackedCache=false",
                    *args,
                ],
                cwd=repository,
                env=env,
                input=input_data,
                capture_output=True,
                timeout=self.timeout,
                shell=False,
            )
        except FileNotFoundError as exc:
            raise GitUnavailable("Git executable or repository directory is unavailable") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitTimeout("Git command timed out") from exc

    def require_merge_tree(self, repository: Path) -> None:
        help_text = self._result(repository, ["merge-tree", "-h"])
        if b"--write-tree" not in help_text.stdout + help_text.stderr:
            raise GitUnavailable("project integration requires git merge-tree --write-tree")

    def tree_entries(self, repository: Path, revision: str) -> dict[str, str]:
        data = self._run(repository, ["ls-tree", "-rz", "--full-tree", revision])
        entries = {}
        for record in data.split(b"\0"):
            if record:
                entry, path = record.split(b"\t", 1)
                entries[os.fsdecode(path)] = entry.decode("ascii")
        return entries

    def read_local_objects(
        self, repository: Path, git_dir: Path, args: list[str], data: bytes | None = None
    ) -> bytes:
        return self._run(
            repository,
            ["--no-replace-objects", "-c", "protocol.allow=never", f"--git-dir={git_dir}", *args],
            input_data=data,
            offline=True,
        )

    def is_ancestor(self, repository: Path, older: str, newer: str) -> bool:
        ancestor = self._result(repository, ["merge-base", "--is-ancestor", older, newer])
        if ancestor.returncode not in (0, 1):
            raise GitCommandError(ancestor.returncode, ancestor.stderr.decode("utf-8", "replace"))
        return ancestor.returncode == 0

    def merge_candidate(self, repository: Path, base: str, artifact: str, attempt_id: str) -> str:
        if base == artifact:
            return base
        for older, newer in ((base, artifact), (artifact, base)):
            if self.is_ancestor(repository, older, newer):
                return newer
        drivers = self._result(
            repository, ["config", "--null", "--name-only", "--get-regexp", r"^merge\..*\.driver$"]
        )
        if drivers.returncode not in (0, 1):
            raise GitCommandError(drivers.returncode, drivers.stderr.decode("utf-8", "replace"))
        # Neutralize configured external commands. Only a file that actually needs one
        # stops the merge; an unused LFS or other driver leaves ordinary merges alone.
        overrides = []
        for driver in dict.fromkeys(drivers.stdout.split(b"\0")):
            if driver:
                if b"=" in driver:
                    raise GitError("ambiguous external merge driver configuration")
                overrides.extend(["-c", os.fsdecode(driver) + "=exit 129"])
        merge = self._result(
            repository,
            [
                *overrides,
                "-c",
                "merge.renormalize=false",
                "merge-tree",
                "--write-tree",
                "--name-only",
                "--no-messages",
                "-z",
                base,
                artifact,
            ],
        )
        # A helper that cannot start can also leave Git with exit 1 and conflict
        # entries. Preserve the operational diagnostic for review in that case.
        if merge.returncode not in (0, 1) or (
            merge.returncode == 1
            and re.search(rb"(?im)^error:|^fatal:|\*\*\* fatal error", merge.stderr)
        ):
            raise GitCommandError(merge.returncode, merge.stderr.decode("utf-8", "replace"))
        tree, _, files = merge.stdout.partition(b"\0")
        if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", tree):
            raise GitParseError("invalid merge-tree result")
        if merge.returncode == 1:
            raise MergeConflict(tuple(os.fsdecode(p) for p in files.split(b"\0") if p))
        return (
            self._run(
                repository,
                [
                    "-c",
                    "commit.gpgSign=false",
                    "commit-tree",
                    tree.decode(),
                    "-p",
                    base,
                    "-p",
                    artifact,
                ],
                input_data=f"Integrate ParaLoop attempt {attempt_id}\n".encode(),
            )
            .decode()
            .strip()
        )

    def changes_between(self, repository: Path, base: str, revision: str) -> tuple[str, ...]:
        data = self._run(
            repository,
            ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, revision, "--"],
        )
        return tuple(os.fsdecode(path) for path in data.split(b"\0") if path)

    def repair_diff(self, repository: Path, base: str, revision: str, paths: list[str]) -> str:
        if not paths:
            return ""
        data = self._run(
            repository,
            [
                "--literal-pathspecs",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                base,
                revision,
                "--",
                *paths,
            ],
        )
        return SecretRedactor().redact_text(data[:18000].decode("utf-8", "replace"))

    def repaired_input(
        self,
        repository: Path,
        accepted: str,
        original: str,
        start: str,
        repair: str,
        origin_id: str,
    ) -> str:
        if (
            repair != start
            and self._run(repository, ["show", "-s", "--format=%P", repair]).decode().strip()
            != start
        ):
            raise GitError("frozen repair is not a direct change to its recorded start")
        if start != accepted:
            # The clean candidate already contains both parents, including fast-forwards.
            return repair
        tree = self._run(repository, ["rev-parse", repair + "^{tree}"]).decode().strip()
        parents = list(dict.fromkeys((accepted, original, repair)))
        return (
            self._run(
                repository,
                [
                    "-c",
                    "commit.gpgSign=false",
                    "commit-tree",
                    tree,
                    *(part for parent in parents for part in ("-p", parent)),
                ],
                input_data=f"Integrate repair of {origin_id}\n".encode(),
            )
            .decode()
            .strip()
        )

    def publish_project_ref(
        self,
        repository: Path,
        project_id: str,
        expected: str,
        revision: str,
        *,
        publication_id: str | None = None,
        cancel: bool = False,
    ) -> None:
        if self.project_head(repository, project_id) != expected:
            raise GitError("private project ref differs from the expected publication base")
        if publication_id:
            receipt, veto = self._publication_refs(project_id, publication_id)
            if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", v) for v in (expected, revision)):
                raise GitError("invalid publication revision")
            target = self._project_ref(project_id)
            zero = "0" * len(expected)
            # The two transactions compete for the same refs, even when old == new.
            # A late publisher cannot win after the cancellation receipt was written.
            commands = (
                f"verify {target} {expected}\nverify {receipt} {zero}\ncreate {veto} {expected}\n"
                if cancel
                else f"update {target} {revision} {expected}\n"
                f"verify {veto} {zero}\ncreate {receipt} {revision}\n"
            )
            self._run(
                repository,
                ["update-ref", "--no-deref", "--stdin"],
                input_data=commands.encode("ascii"),
            )
            return
        if cancel:
            raise GitError("cancellation requires a publication receipt")
        self._run(
            repository,
            ["update-ref", "--no-deref", self._project_ref(project_id), revision, expected],
        )

    def _publication_refs(self, project_id: str, publication_id: str) -> tuple[str, str]:
        if not re.fullmatch("[0-9a-f]{32}", publication_id):
            raise GitError("invalid publication ID")
        prefix = self._project_ref(project_id).rsplit("/", 1)[0]
        return f"{prefix}/publications/{publication_id}", f"{prefix}/cancelled/{publication_id}"

    def publication_receipts(
        self, repository: Path, project_id: str, publication_id: str
    ) -> tuple[str | None, str | None]:
        released, cancelled = self._publication_refs(project_id, publication_id)
        return self._private_head(repository, released), self._private_head(repository, cancelled)

    def revision(self, repository: Path) -> RevisionRef:
        branch_data = self._run(repository, ["rev-parse", "--symbolic-full-name", "HEAD"])
        branch = branch_data.decode().strip()
        head = self.resolve_revision(repository, "HEAD")
        return RevisionRef(
            head=head, branch=None if branch == "HEAD" else branch, detached=branch == "HEAD"
        )

    def resolve_revision(self, repository: Path, revision: str) -> str:
        if not revision or revision.startswith("-") or "\0" in revision:
            raise GitError("invalid revision")
        value = (
            self._run(
                repository, ["rev-parse", "--verify", "--end-of-options", revision + "^{commit}"]
            )
            .decode()
            .strip()
        )
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
            raise GitParseError("invalid revision object ID")
        return value

    def discover(self, path: Path) -> RepositoryInfo:
        path = canonical_path(path)
        root = canonical_path(
            Path(
                os.fsdecode(
                    self._run(
                        path, ["rev-parse", "--path-format=absolute", "--show-toplevel"]
                    ).rstrip(b"\r\n")
                )
            )
        )
        git_dir = canonical_path(
            Path(os.fsdecode(self._run(root, ["rev-parse", "--absolute-git-dir"]).rstrip(b"\r\n")))
        )
        common = canonical_path(
            Path(
                os.fsdecode(
                    self._run(
                        root, ["rev-parse", "--path-format=absolute", "--git-common-dir"]
                    ).rstrip(b"\r\n")
                )
            )
        )
        return RepositoryInfo(
            repository_root=root,
            git_dir=git_dir,
            common_dir=common,
            identity=hashlib.sha256(os.fsencode(common)).hexdigest(),
            revision=self.revision(root),
        )

    def status(self, repository: Path) -> RepositoryState:
        return parse_status(
            self._run(
                repository,
                [
                    "status",
                    "--porcelain=v2",
                    "-z",
                    "--untracked-files=all",
                    "--ignore-submodules=none",
                ],
            )
        )

    def tracked_paths(self, repository: Path) -> list[str]:
        return [
            os.fsdecode(item)
            for item in self._run(repository, ["ls-files", "-z"]).split(b"\0")
            if item
        ]

    def command_index(self, repository: Path, git_dir: Path) -> tuple[set[str], dict[str, str]]:
        raw = self._run(repository, [f"--git-dir={git_dir}", "ls-files", "--stage", "-z"])
        tracked: set[str] = set()
        modules: dict[str, str] = {}
        for record in raw.split(b"\0"):
            if not record:
                continue
            header, name = record.split(b"\t", 1)
            mode, oid, stage = header.split()
            path = os.fsdecode(name)
            if stage != b"0":
                raise ValueError(f"native input has unresolved index stages: {path}")
            if mode == b"160000":
                modules[path] = oid.decode("ascii")
            else:
                tracked.add(path)
        return tracked, modules

    def command_untracked_paths(self, repository: Path, git_dir: Path, view: Path) -> set[str]:
        """Read ignore rules for the actual view without exposing its Git metadata."""
        raw = self._run(
            repository,
            [
                f"--git-dir={git_dir}",
                f"--work-tree={view}",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
            ],
        )
        return {os.fsdecode(path) for path in raw.split(b"\0") if path}

    def ignored_paths(self, repository: Path, paths: set[str]) -> set[str]:
        if not paths:
            return set()
        result = self._result(
            repository,
            ["check-ignore", "--stdin", "-z"],
            input_data=b"".join(b"./" + os.fsencode(p) + b"\0" for p in sorted(paths)),
        )
        if result.returncode not in {0, 1}:
            raise GitCommandError(result.returncode, result.stderr.decode("utf-8", "replace"))
        return {os.fsdecode(p).removeprefix("./") for p in result.stdout.split(b"\0") if p}

    def blob(self, repository: Path, revision: str, relative: str) -> bytes:
        head = self.resolve_revision(repository, revision)
        return self._run(repository, ["cat-file", "blob", head + ":" + relative])

    def small_regular_blob(
        self, repository: Path, revision: str, relative: str, *, max_bytes: int
    ) -> bytes | None:
        """Read one literal path from a frozen local tree, within the materialization limit."""
        entry = self._run(
            repository,
            [
                "--no-replace-objects",
                "--literal-pathspecs",
                "ls-tree",
                "-zl",
                "--full-tree",
                revision,
                "--",
                relative,
            ],
            offline=True,
        )
        meta, _, path = entry.removesuffix(b"\0").partition(b"\t")
        fields = meta.split()
        if len(fields) != 4 or path != os.fsencode(relative):
            return None
        mode, kind, oid, size = fields
        if mode not in {b"100644", b"100755"} or kind != b"blob" or int(size) > max_bytes:
            return None
        return self._run(
            repository,
            ["--no-replace-objects", "cat-file", "blob", oid.decode("ascii")],
            offline=True,
        )

    def uses_text_merge(self, repository: Path, relative: str) -> bool:
        fields = self._run(repository, ["check-attr", "-z", "merge", "--", relative]).split(b"\0")
        if len(fields) != 4 or fields[2] not in {b"set", b"text", b"unspecified"}:
            return False
        if fields[2] == b"unspecified":
            default = self._result(repository, ["config", "--get", "merge.default"])
            return default.returncode == 1 or (
                default.returncode == 0 and default.stdout.strip() == b"text"
            )
        return True

    def diff(self, repository: Path, relative: str, *, staged: bool = False) -> str:
        args = ["diff", "--no-ext-diff", "--no-textconv"]
        if staged:
            args.append("--cached")
        else:
            args.append("HEAD")
        return self._run(repository, [*args, "--", relative]).decode("utf-8", "replace")

    def worktrees(self, repository: Path) -> list[WorktreeInfo]:
        data = self._run(repository, ["worktree", "list", "--porcelain", "-z"])
        result: list[WorktreeInfo] = []
        for block in data.split(b"\0\0"):
            if not block:
                continue
            fields = block.split(b"\0")
            if not fields[0].startswith(b"worktree "):
                raise GitParseError("invalid worktree record")
            item = WorktreeInfo(path=Path(os.fsdecode(fields[0][9:])))
            for field in fields[1:]:
                key, _, value = field.partition(b" ")
                if key == b"HEAD":
                    item.head = value.decode("ascii")
                elif key == b"branch":
                    item.branch = os.fsdecode(value)
                elif key in {b"detached", b"locked", b"prunable"}:
                    setattr(item, key.decode(), True)
            result.append(item)
        return result

    def create_worktree(
        self,
        repository: Path,
        target: Path,
        revision: str,
        branch: str | None = None,
    ) -> WorktreeInfo:
        revision = self.resolve_revision(repository, revision)
        target = target.resolve()
        args = ["worktree", "add", "--no-checkout"]
        if branch is None:
            args.append("--detach")
        else:
            if not branch.startswith(("paraloop/", "patchloop/")):
                raise GitError("managed branches must use the paraloop/ prefix")
            self._run(repository, ["check-ref-format", "--branch", branch])
            args.extend(["-b", branch])
        self._run(repository, [*args, "--", str(target), revision])

        # A shared core.worktree may name the source checkout. Bind both the index
        # and the files to the new worktree before materializing the approved commit.
        git_file = target / ".git"
        git_dir = Path(
            os.fsdecode(
                self._run(
                    target, [f"--git-dir={git_file}", "rev-parse", "--absolute-git-dir"]
                ).rstrip(b"\r\n")
            )
        )
        backlink = (git_dir / "gitdir").read_bytes().rstrip(b"\r\n")
        if (git_dir / os.fsdecode(backlink)).resolve(strict=True) != git_file:
            raise GitError("new worktree gitdir does not belong to the requested destination")
        destination = [f"--git-dir={git_dir}", f"--work-tree={target}"]
        self._run(
            target,
            [
                *destination,
                "config",
                "--file",
                str(git_dir / "config.worktree"),
                "core.worktree",
                str(target),
            ],
        )
        overrides = self._disable_checkout_filters(target, destination)
        self._run(
            target,
            [
                *destination,
                *overrides,
                "read-tree",
                "-m",
                "-u",
                "--no-recurse-submodules",
                revision,
            ],
        )
        return next(
            item
            for item in self.worktrees(repository)
            if canonical_path(item.path) == canonical_path(target)
        )

    def _disable_checkout_filters(self, repository: Path, destination: list[str]) -> list[str]:
        try:
            filters = self._run(
                repository,
                [
                    *destination,
                    "config",
                    "--null",
                    "--name-only",
                    "--get-regexp",
                    r"^filter\..*\.(smudge|process)$",
                ],
            )
        except GitCommandError as exc:
            if exc.returncode != 1:
                raise
            return []
        overrides = []
        for key_bytes in filters.split(b"\0")[:-1]:
            key = key_bytes.decode("utf-8")
            overrides.extend(["-c", key + "=", "-c", key.rsplit(".", 1)[0] + ".required=false"])
        return overrides

    def export_index(self, repository: Path, empty_target: Path) -> None:
        if any(empty_target.iterdir()):
            raise GitError("behavior replay requires an empty private directory")
        self._run(
            repository,
            [
                *self._disable_checkout_filters(repository, []),
                "checkout-index",
                "--all",
                "--prefix=" + empty_target.resolve().as_posix() + "/",
            ],
        )

    def remove_worktree(self, repository: Path, target: Path) -> None:
        # Never force: dirty, locked and untracked worktrees must survive cleanup.
        self._run(repository, ["worktree", "remove", "--", str(target.resolve())])

    def build_commit(
        self,
        repository: Path,
        head: str,
        message: str,
        paths: dict[str, tuple[bytes, int] | None],
    ) -> str:
        """Build an unreachable commit without filters, hooks or touching the user's index."""
        with tempfile.TemporaryDirectory(prefix="patchloop-index-") as directory:
            index = Path(directory) / "index"
            self._run(repository, ["read-tree", head], index_file=index)
            for relative, content in sorted(paths.items()):
                if content is None:
                    self._run(
                        repository,
                        ["update-index", "--force-remove", "--", relative],
                        index_file=index,
                    )
                else:
                    data, mode = content
                    blob = (
                        self._run(repository, ["hash-object", "-w", "--stdin"], input_data=data)
                        .decode()
                        .strip()
                    )
                    self._run(
                        repository,
                        ["update-index", "--add", "--cacheinfo", f"{mode:o}", blob, relative],
                        index_file=index,
                    )
            tree = self._run(repository, ["write-tree"], index_file=index).decode().strip()
            return (
                self._run(
                    repository,
                    ["-c", "commit.gpgSign=false", "commit-tree", tree, "-p", head],
                    input_data=message.encode(),
                )
                .decode()
                .strip()
            )

    def advance_head(self, repository: Path, revision: str, expected_head: str) -> None:
        self._run(repository, ["update-ref", "HEAD", revision, expected_head])

    def project_head(self, repository: Path, project_id: str) -> str | None:
        return self._private_head(repository, self._project_ref(project_id))

    def export_branch(self, repository: Path, name: str, commit: str) -> None:
        """Create a normal local branch. A retry at the same commit is idempotent."""
        literal = (
            self._run(repository, ["check-ref-format", "--branch", name]).decode().rstrip("\r\n")
        )
        if literal != name or name.startswith("refs/") or name == "@":
            raise GitError("supply a literal local branch name")
        try:
            self._run(repository, ["branch", "--no-track", "--", name, commit])
        except GitCommandError:
            if self._private_head(repository, f"refs/heads/{name}") != commit:
                raise

    def project_input_head(self, repository: Path, project_id: str, job_id: str) -> str | None:
        return self._private_head(repository, self._project_ref(project_id, job_id))

    def _private_head(self, repository: Path, ref: str) -> str | None:
        try:
            self._run(repository, ["symbolic-ref", "--quiet", ref])
        except GitCommandError as exc:
            if exc.returncode != 1:
                raise
        else:
            raise GitError("project ref was replaced by a symbolic ref")
        try:
            self._run(repository, ["show-ref", "--verify", "--quiet", ref])
        except GitCommandError as exc:
            if exc.returncode == 1:
                return None
            raise
        sha = self._run(repository, ["show-ref", "--verify", "--hash", ref]).decode().strip()
        if self.resolve_revision(repository, ref) != sha:
            raise GitError("private ref does not point directly to a commit")
        return sha

    @staticmethod
    def _project_ref(project_id: str, job_id: str | None = None) -> str:
        if not re.fullmatch("[0-9a-f]{32}", project_id):
            raise GitError("invalid project ref identity")
        if job_id is not None and not re.fullmatch("[0-9a-f]{32}", job_id):
            raise GitError("invalid project input ref identity")
        suffix = "integrated" if job_id is None else f"inputs/{job_id}"
        return f"refs/patchloop/projects/{project_id}/{suffix}"

    def create_project_ref(self, repository: Path, project_id: str, revision: str) -> None:
        self._create_private_ref(repository, self._project_ref(project_id), revision)

    def create_project_input(
        self, repository: Path, project_id: str, job_id: str, revision: str
    ) -> None:
        self._create_private_ref(repository, self._project_ref(project_id, job_id), revision)

    def _create_private_ref(self, repository: Path, ref: str, revision: str) -> None:
        sha = self.resolve_revision(repository, revision)
        self._run(
            repository,
            ["update-ref", "--no-deref", ref, sha, "0" * len(sha)],
        )

    def synchronize_owned_index(self, repository: Path, revision: str, paths: list[str]) -> None:
        """Update only approved paths in an isolated worktree's own index."""
        self._run(repository, ["reset", "--quiet", revision, "--", *paths])
