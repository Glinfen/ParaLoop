from __future__ import annotations

from pathlib import Path

from tests.support.module_boundaries import imports

PROJECT_ROOT = Path(__file__).parents[2]
SOURCE_ROOT = PROJECT_ROOT / "src" / "paraloop"


def _absolute_imports(path: Path) -> set[str]:
    return set(imports(path))


def _files_under(relative_directory: str) -> list[Path]:
    return sorted((SOURCE_ROOT / relative_directory).rglob("*.py"))


def test_memory_and_providers_do_not_depend_on_prompt_cache() -> None:
    for relative_directory in ("memory", "providers"):
        imported = {
            name for path in _files_under(relative_directory) for name in _absolute_imports(path)
        }
        assert not any(
            name == "paraloop.prompt_cache" or name.startswith("paraloop.prompt_cache.")
            for name in imported
        )


def test_prompt_cache_does_not_depend_on_runtime_persistence_or_observability() -> None:
    imported = {name for path in _files_under("prompt_cache") for name in _absolute_imports(path)}
    forbidden = (
        "paraloop.runtime",
        "paraloop.agent_loop",
        "paraloop.persistence",
        "paraloop.observability",
    )
    assert not any(
        name == target or name.startswith(target + ".") for name in imported for target in forbidden
    )
