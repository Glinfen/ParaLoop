"""Independent Git objects and check receipts at the project delivery boundary."""

import subprocess
import sys
from pathlib import Path

import pytest

from patchloop.project.checks import CheckFailure, bind_check_sources, check_result
from patchloop.project.models import CheckSource, JointCheck, ProjectTask, TaskSpec, identifier
from patchloop.project.rework import same_failure
from patchloop.workspace.git import GitAdapter, GitCommandError, GitError, MergeConflict
from patchloop.workspace.models import VerificationRecord


def init_repository(root: Path) -> tuple[Path, str]:
    for args in (
        ("init", "-q"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.test"),
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / "accept.py").write_text(
        "from pathlib import Path\nassert Path('value').read_text().strip() == 'ok'\n"
    )
    (root / "value").write_text("ok\n")
    (root / "oracle").write_text("ok\n")
    (root / "noop.py").write_text("def never_called():\n    assert 1 == 2\n")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "trusted checks"], cwd=root, check=True)
    return root, GitAdapter().resolve_revision(root, "HEAD")


@pytest.fixture(scope="module")
def baseline(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    return init_repository(tmp_path_factory.mktemp("candidate"))


def test_text_conflict_is_distinct_from_git_failure_and_ref_drift(
    baseline: tuple[Path, str],
) -> None:
    root, base = baseline
    git = GitAdapter()
    first = git.build_commit(root, base, "first", {"value": (b"first\n", 0o100644)})
    second = git.build_commit(root, base, "second", {"value": (b"second\n", 0o100644)})
    with pytest.raises(MergeConflict) as conflict:
        git.merge_candidate(root, first, second, identifier())
    assert conflict.value.paths == ("value",)
    with pytest.raises(GitCommandError):
        git.merge_candidate(root, first, "0" * len(base), identifier())
    project = identifier()
    git.create_project_ref(root, project, base)
    git.publish_project_ref(root, project, base, first)
    with pytest.raises(GitError, match="expected publication base"):
        git.publish_project_ref(root, project, base, second)
    assert git.project_head(root, project) == first and git.revision(root).head == base


def test_only_files_requiring_a_configured_merge_driver_need_review(tmp_path: Path) -> None:
    root, base = init_repository(tmp_path)
    subprocess.run(["git", "config", "merge.custom.driver", "true"], cwd=root, check=True)
    (root / ".git" / "info" / "attributes").write_text("value merge=custom\n")
    git = GitAdapter()
    first = git.build_commit(root, base, "first", {"value": (b"first\n", 0o100644)})
    other = git.build_commit(root, base, "unrelated", {"extra": (b"extra", 0o100644)})
    candidate = git.merge_candidate(root, first, other, identifier())
    assert git.blob(root, candidate, "value") == b"first\n"
    second = git.build_commit(root, base, "second", {"value": (b"second\n", 0o100644)})
    with pytest.raises(GitCommandError):
        git.merge_candidate(root, first, second, identifier())


@pytest.mark.parametrize(
    "changed,content",
    [
        ("accept.py", (b"assert True\n", 0o100644)),
        ("accept.py", None),
        ("oracle", (b"skip\n", 0o100644)),
    ],
)
def test_registered_check_and_its_declared_inputs_cannot_be_weakened(
    baseline: tuple[Path, str],
    changed: str,
    content: tuple[bytes, int] | None,
) -> None:
    root, base = baseline
    git = GitAdapter()
    source = CheckSource(
        owner="task", revision=base, commands=((sys.executable, "accept.py"),), paths=("oracle",)
    )
    candidate = git.build_commit(root, base, "change acceptance", {changed: content})
    bind_check_sources(git, root, base, (source,))
    with pytest.raises(CheckFailure) as failure:
        bind_check_sources(git, root, candidate, (source,))
    assert failure.value.kind == "check_source_changed" and changed in str(failure.value)


@pytest.mark.parametrize(
    "argv",
    [
        ("echo", "accept.py"),
        (sys.executable, "-O", "accept.py"),
        (sys.executable, "noop.py"),
        (sys.executable, "-c", "print('1 passed')", "-m", "pytest"),
        ("pytest", "--collect-only"),
    ],
)
def test_task_needs_an_independent_executable_check(
    baseline: tuple[Path, str], argv: tuple[str, ...]
) -> None:
    root, base = baseline
    probe = CheckSource(owner="project", revision=base, commands=((sys.executable, "--version"),))
    task = CheckSource(owner="task", revision=base, commands=(argv,))
    with pytest.raises(CheckFailure) as failure:
        bind_check_sources(GitAdapter(), root, base, (probe, task))
    assert failure.value.kind == "unbound_check"


def test_joint_and_individual_checks_keep_separate_trust_requirements(
    baseline: tuple[Path, str],
) -> None:
    root, base = baseline
    git = GitAdapter()
    valid = (sys.executable, "accept.py")
    probe = (sys.executable, "--version")
    project = CheckSource(owner="project", revision=base, commands=(probe,))

    def source(single: tuple[str, ...], joint: tuple[str, ...]) -> CheckSource:
        spec = TaskSpec(
            goal="joint",
            checks=(single,),
            joint_checks=(JointCheck(with_session="peer", command=joint, check_paths=("oracle",)),),
        )
        job = ProjectTask(
            project_id="p",
            input_digest="d",
            sequence=2,
            request_id="b",
            spec=spec,
            checks_source_sha=base,
        )
        return CheckSource.for_candidate(job, {job.session_id, "peer"}, base)

    for single, joint in ((valid, probe), (probe, valid)):
        with pytest.raises(CheckFailure) as exc:
            bind_check_sources(git, root, base, (project, source(single, joint)))
        assert exc.value.kind == "unbound_check"
    changed = git.build_commit(root, base, "change joint fixture", {"oracle": (b"other", 0o100644)})
    with pytest.raises(CheckFailure, match="oracle") as exc:
        bind_check_sources(git, root, changed, (project, source(valid, valid)))
    assert exc.value.kind == "check_source_changed"


@pytest.mark.parametrize(
    "argv,code,output,kind",
    [
        (("pytest",), 5, "no tests ran", "no_tests"),
        ((sys.executable, "-m", "unittest"), 0, "Ran 0 tests in 0s\nOK", "no_tests"),
        (
            (sys.executable, "-m", "unittest"),
            0,
            "Ran 2 tests in 0s\nOK (skipped=2)",
            "no_test_evidence",
        ),
        (("pytest",), 0, "1 skipped", "no_test_evidence"),
        (
            ("pytest",),
            4,
            "ModuleNotFoundError: No module named 'fixture_dep'",
            "missing_dependency",
        ),
        (("pytest",), 1, "1 failed", "check_failed"),
        (("pytest",), 0, "2 passed, 1 skipped", None),
    ],
)
def test_receipt_distinguishes_executed_checks(
    argv: tuple[str, ...], code: int, output: str, kind: str | None
) -> None:
    record = VerificationRecord(
        workspace_id="candidate",
        effective_root=Path("candidate"),
        head="c",
        digest="state",
        command=list(argv),
        returncode=code,
        result_summary=output,
        policy_version="1",
        config_version="project-config",
    )
    if kind is None:
        check_result(record)
    else:
        with pytest.raises(CheckFailure) as failure:
            check_result(record)
        assert failure.value.kind == kind


def test_reproduction_matches_failure_location_across_detached_checkouts(tmp_path: Path) -> None:
    def failure(checkout: str, line: int) -> VerificationRecord:
        root = tmp_path / checkout
        return VerificationRecord(
            workspace_id=checkout,
            effective_root=root,
            head="candidate",
            digest="state",
            command=["python", "check.py"],
            returncode=1,
            config_version="frozen",
            policy_version="1",
            result_summary=f'  File "{root / "check.py"}", line {line}, in check\nAssertionError',
        )

    first = failure("first", 12)
    repeat = failure("repeat", 12)
    assert same_failure(first, repeat)
    assert not same_failure(first, failure("repeat", 15))
    assert not same_failure(first, repeat.model_copy(update={"config_version": "other"}))
