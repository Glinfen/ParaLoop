from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path

import pytest

from benchmarks.audit_integration_stability import audit


def _inputs(tmp_path: Path):
    path = tmp_path / "pytest.xml"
    path.write_text(
        '<testsuites><testsuite><testcase classname="tests.test_contract" '
        'name="test_contract[a]"/><testcase classname="tests.test_contract" '
        'name="test_contract[b]"/></testsuite></testsuites>',
        encoding="utf-8",
    )
    matrix = {
        "scenarios": [
            {
                "scenario_id": f"M{i:02}",
                "chain": f"M{i:02}",
                "contract_ids": [f"C{j:02}" for j in range(1, 13)],
                "configuration": {"layout": "layered_v1"},
                "fault_point": "terminal",
                "invariants": ["no duplicate side effects"],
                "nodeids": ["tests/test_contract.py::test_contract"],
                "requires": ["localhost_http"],
                "coverage": "cross_module",
                "critical": True,
            }
            for i in range(1, 11)
        ]
    }
    run = {
        "junit": str(path),
        "source_revision": "revision-1",
        "junit_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "collected_nodeids": [f"tests/test_contract.py::test_contract[{p}]" for p in "ab"],
    }
    env = {
        "source_revision": "revision-1",
        "capabilities": ["localhost_http"],
        "runs": [run],
        "collected_nodeids": run["collected_nodeids"],
        "baseline_regressions": [],
        "checks": {"ruff": 0},
    }
    return matrix, path, env


def test_audit_expands_every_parameter_and_requires_full_contract_inventory(tmp_path):
    matrix, path, env = _inputs(tmp_path)
    report = audit(matrix, [path], [], env)
    assert report["offline_gate"]
    assert len(report["scenarios"][0]["nodeids"]) == 2
    matrix["scenarios"] = matrix["scenarios"][:1]
    assert not audit(matrix, [path], [], env)["offline_gate"]


@pytest.mark.parametrize("mutation", ["failure", "skip", "missing", "duplicate", "outside"])
def test_audit_rejects_missing_failed_skipped_duplicate_or_uncollected_results(tmp_path, mutation):
    matrix, path, env = _inputs(tmp_path)
    xml = path.read_text(encoding="utf-8")
    if mutation in {"failure", "skip"}:
        tag = "failure" if mutation == "failure" else "skipped"
        xml = xml.replace(
            'name="test_contract[a]"/>', f'name="test_contract[a]"><{tag}/></testcase>'
        )
    elif mutation == "missing":
        xml = xml.replace('<testcase classname="tests.test_contract" name="test_contract[b]"/>', "")
    elif mutation == "duplicate":
        xml = xml.replace("test_contract[b]", "test_contract[a]")
    else:
        xml = xml.replace("test_contract[b]", "test_other[b]")
    path.write_text(xml, encoding="utf-8")
    env["runs"][0]["junit_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    assert not audit(matrix, [path], [], env)["offline_gate"]


@pytest.mark.parametrize(
    "mutation", ["revision", "hash", "capability", "node", "issue", "regression", "provenance"]
)
def test_audit_rejects_false_provenance_and_unresolved_requirements(tmp_path, mutation):
    matrix, path, env = _inputs(tmp_path)
    issues = []
    if mutation == "revision":
        env["runs"][0]["source_revision"] = "old"
    elif mutation == "hash":
        env["runs"][0]["junit_sha256"] = "bad"
    elif mutation == "capability":
        env["capabilities"] = []
    elif mutation == "node":
        matrix["scenarios"][0]["nodeids"] = ["tests/missing.py::test_missing"]
    elif mutation == "issue":
        issues = [{"id": "S1-open", "severity": "S1", "status": "deferred"}]
    elif mutation == "regression":
        env["baseline_regressions"] = ["new failure"]
    else:
        env["runs"] = []
    assert not audit(matrix, [path], issues, env)["offline_gate"]


def test_audit_retains_same_revision_failure_even_after_later_pass(tmp_path):
    matrix, path, env = _inputs(tmp_path)
    failed = tmp_path / "failed.xml"
    failed.write_text(
        path.read_text().replace(
            'name="test_contract[a]"/>', 'name="test_contract[a]"><failure/></testcase>'
        ),
        encoding="utf-8",
    )
    run = deepcopy(env["runs"][0])
    run.update(junit=str(failed), junit_sha256=hashlib.sha256(failed.read_bytes()).hexdigest())
    env["runs"].append(run)
    assert not audit(matrix, [failed, path], [], env)["offline_gate"]
    assert not audit(matrix, [path, path], [], env)["offline_gate"]


def test_partial_parameter_selection_cannot_hide_unrun_members(tmp_path):
    matrix, path, env = _inputs(tmp_path)
    env["collected_nodeids"] = [
        *env["collected_nodeids"],
        "tests/test_contract.py::test_contract[c]",
    ]
    assert not audit(matrix, [path], [], env)["offline_gate"]
