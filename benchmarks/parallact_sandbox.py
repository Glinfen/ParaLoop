"""ParallACT development commands run in the official task image and one agent worktree."""
import errno
import hashlib
import json
import shutil
import tempfile
from pathlib import Path, PurePosixPath

from patchloop.cli import WorkspaceServices, _session_runtime_service
from patchloop.project.cli import project_checkout
from patchloop.project.runner import ProjectRunner
from swe_rebench_support import SWERebenchSandbox


class ParallACTSandbox(SWERebenchSandbox):
    def __init__(self, prepared: dict, home: Path):
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        super().__init__(prepared["image"], "/app", home, prepared["environment"], prepared["frozen_links"])
        self.volumes = prepared["volumes"]
        self.files = prepared["files"]
        self.native_cache = None
        self.sqlite_package = None
        if "tuta_native_cache" in prepared:
            cache = Path(prepared["tuta_native_cache"]).resolve(strict=True)
            receipt = json.loads((cache / "receipt.json").read_bytes())
            if receipt["image"] != prepared["image"] or (
                "base" in receipt and receipt["base"] != prepared.get("base")
            ):
                raise ValueError("Tuta native modules do not match the task image")
            # The Tuta test builder writes its SQLite binding back into the npm package.
            # Keep a private copy per worker or candidate, outside the writable container HOME.
            copies = Path(prepared["repository"]).parent.parent / "native-package-copies"
            copies.mkdir(mode=0o700, exist_ok=True)
            owner = hashlib.sha256(str(self.home).encode()).hexdigest()
            package = copies / owner
            if not package.exists():
                with tempfile.TemporaryDirectory(dir=copies) as staging:
                    seed = Path(staging) / "package"
                    shutil.copytree(cache / "sqlite-package", seed)
                    try:
                        seed.rename(package)
                    except OSError as exc:
                        if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not package.is_dir():
                            raise
            self.native_cache = cache / "native-cache"
            self.sqlite_package = package

    def benchmark_identity(self) -> dict:
        identity = {**super().benchmark_identity(), "volumes": self.volumes, "files": self.files}
        if self.native_cache:
            identity["tuta_native_cache"] = str(self.native_cache)
        return identity

    def _sandbox_arguments(self, repository: Path, workdir: str | None = None) -> list[str]:
        args = super()._sandbox_arguments(repository, workdir)
        for target, volume in self.volumes.items():
            path = PurePosixPath(target)
            if path != PurePosixPath("/opt/parallact-go-proxy") and (
                not path.is_relative_to("/app") or ".." in path.parts or path.name != "node_modules"
            ):
                raise ValueError("unexpected native dependency directory")
            if not volume.startswith("patchloop-parallact-deps-") or not volume.removeprefix(
                "patchloop-parallact-deps-"
            ).isalnum():
                raise ValueError("unexpected native dependency volume")
            args.extend(["--mount", f"type=volume,source={volume},target={target},readonly,volume-nocopy"])
        for target, source in self.files.items():
            if target != "/opt/parallact-install-state.gz":
                raise ValueError("unexpected native dependency file")
            args.extend(["--mount", f"type=bind,source={source},target={target},readonly"])
        if self.native_cache:
            args.extend(["--mount", f"type=bind,source={self.native_cache},target=/app/test/native-cache,readonly,bind-recursive=disabled"])
            args.extend(["--mount", f"type=bind,source={self.sqlite_package},target=/app/node_modules/better-sqlite3,bind-recursive=disabled"])
        return args


def dispatch(environment: Path, project_id: str) -> None:
    prepared = json.loads(environment.read_bytes())
    repo = Path(prepared["repository"]).resolve(strict=True)
    if repo != Path.cwd().resolve():
        raise ValueError("ParallACT environment does not match this checkout")
    checkout = project_checkout(repo)
    if checkout.project(project_id).execution.sandbox_image != prepared["image"]:
        raise ValueError("ParallACT image differs from the frozen project")
    services = WorkspaceServices(repo)

    def runtime(task):
        sandbox = ParallACTSandbox(prepared, environment.parent / "command-homes" / task.id)
        return _session_runtime_service(services, task, docker_sandbox=sandbox)

    ProjectRunner(checkout.service, runtime).run(project_id)
