"""Create an allowlisted source snapshot, excluding credentials and local runtime state."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / ".patchloop/prepared"


def package_files(root: Path) -> list[Path]:
    files = [root / name for name in ("pyproject.toml", "uv.lock", "README.md")]
    for directory in (
        "src",
        "tests",
        "docker",
        "benchmarks/fixtures",
        "benchmarks/hidden_tests",
        "benchmarks/swebench",
    ):
        files.extend((root / directory).rglob("*"))
    files.extend((root / "benchmarks").glob("*.json"))
    files.extend(
        root / name
        for name in (
            "benchmarks/run_swebench.py",
            "scripts/bootstrap_swebench_cvm.sh",
            "scripts/package_swebench_cvm.py",
            "docs/SWEBENCH_CVM_RUNBOOK.md",
        )
    )
    selected = []
    for path in sorted(set(files)):
        relative = path.relative_to(root)
        if any(
            part in {"__pycache__", ".git", ".patchloop", ".venv"} or part.startswith(".env")
            for part in relative.parts
        ):
            continue
        if path.is_symlink():
            raise ValueError(f"symlink is not allowed in deployment archive: {relative}")
        if path.is_file() and path.suffix not in {".pyc", ".pyo"}:
            selected.append(path)
    return selected


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    target = OUTPUT / "patchloop-swebench-cvm.tar.gz"
    files = package_files(ROOT)
    manifest = {
        "git_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
        "files": {
            p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in files
        },
    }
    with tarfile.open(target, "w:gz") as archive:
        for path in files:
            archive.add(path, arcname="patchloop/" + path.relative_to(ROOT).as_posix())
        data = (json.dumps(manifest, indent=2) + "\n").encode()
        entry = tarfile.TarInfo("patchloop/DEPLOYMENT_MANIFEST.json")
        entry.size = len(data)
        archive.addfile(entry, io.BytesIO(data))
    checksum = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(target.suffix + ".sha256").write_text(
        f"{checksum}  {target.name}\n", encoding="ascii"
    )
    print(
        json.dumps(
            {
                "path": str(target),
                "files": len(files),
                "bytes": target.stat().st_size,
                "sha256": checksum,
                "credentials_included": False,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
