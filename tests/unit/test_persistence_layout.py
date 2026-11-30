"""Compatibility and dependency gates for the SQLite persistence package."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

import patchloop.persistence as persistence
import patchloop.persistence_contracts as contracts
from patchloop.persistence.checkpoint_models import RuntimeCheckpoint
from patchloop.persistence.sqlite_store import SQLiteStore
from patchloop.providers.continuation import ContinuationCodec
from patchloop.security import SecretRedactor
from patchloop.workspace.store import SQLiteWorkspaceMixin
from tests.support.module_boundaries import imports as _imports

ROOT = Path(__file__).resolve().parents[2] / "src" / "patchloop"


def test_compatibility_exports_refer_to_unique_definitions():
    assert persistence.SQLiteStore is SQLiteStore
    assert persistence.RuntimeCheckpoint is RuntimeCheckpoint
    assert persistence.CheckpointSchemaError is contracts.CheckpointSchemaError
    assert persistence.StateConsistencyError is contracts.StateConsistencyError
    assert persistence.RUNTIME_SCHEMA_VERSION == 15
    assert issubclass(SQLiteStore, SQLiteWorkspaceMixin)
    assert all(hasattr(persistence, name) for name in persistence.__all__)
    public_contracts = {
        node.name
        for node in ast.parse((ROOT / "persistence_contracts.py").read_text(encoding="utf-8")).body
        if isinstance(node, ast.ClassDef)
    }
    assert public_contracts <= set(contracts.__all__)
    assert all(hasattr(contracts, name) for name in contracts.__all__)
    assert not hasattr(contracts, "FakeStore")


@pytest.mark.parametrize("first", ["persistence_contracts", "persistence"])
def test_cold_imports_have_no_database_or_test_dependencies(tmp_path, first):
    script = f"""
import importlib
import sqlite3
import sys
def forbidden(*args, **kwargs):
    raise AssertionError('import attempted to open a database')
sqlite3.connect = forbidden
importlib.import_module('patchloop.{first}')
from patchloop.persistence import SQLiteStore, RuntimeCheckpoint
from patchloop.persistence.sqlite_store import SQLiteStore as Implementation
from patchloop.persistence.checkpoint_models import RuntimeCheckpoint as Model
assert SQLiteStore is Implementation and RuntimeCheckpoint is Model
assert not any(name == 'tests' or name.startswith('tests.') for name in sys.modules)
"""
    env = {**os.environ, "PYTHONPATH": str(ROOT.parent)}
    subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, check=True)
    assert list(tmp_path.iterdir()) == []


def test_resources_are_shared_and_properties_remain_assignable(tmp_path):
    store = SQLiteStore(tmp_path / "state.db")
    redactor = SecretRedactor()
    codec = ContinuationCodec(redactor)
    other = SQLiteStore(tmp_path / "other.db")
    for name, value in {
        "path": other.path,
        "redactor": redactor,
        "continuation_codec": codec,
        "memory": other.memory,
        "last_migration_backup": other.last_migration_backup,
    }.items():
        setattr(store, name, value)
        assert getattr(store, name) is value
        assert getattr(store._resources, name) is value
    assert vars(store) == {"_resources": store._resources}
    assert store.list_sessions() == []


def test_production_and_contract_dependency_boundaries():
    for path in ROOT.rglob("*.py"):
        assert not any(name == "tests" or name.startswith("tests.") for name in _imports(path)), (
            path
        )
    assert not any(
        name == "patchloop.persistence" or name.startswith("patchloop.persistence.")
        for name in _imports(ROOT / "persistence_contracts.py")
    )
    base = {
        "resources",
        "schema",
        "codec",
        "rows",
        "guards",
        "journal",
        "checkpoint_models",
        "projection",
    }
    for owner in base | {"migrations"}:
        for name in _imports(ROOT / "persistence" / f"{owner}.py"):
            if name.startswith("patchloop.persistence."):
                assert name.split(".")[2] in base, (owner, name)
    for path in (ROOT / "persistence").glob("*.py"):
        if path.name in {"__init__.py", "sqlite_store.py"}:
            continue
        assert not any(
            name in {"patchloop.persistence", "patchloop.persistence.sqlite_store"}
            or name.startswith(
                ("patchloop.runtime", "patchloop.agent_loop", "patchloop.context.service")
            )
            for name in _imports(path)
        ), path


def test_facade_contains_only_assembly_properties_and_explicit_delegation():
    tree = ast.parse((ROOT / "persistence" / "sqlite_store.py").read_text(encoding="utf-8"))
    store = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    assert len(store.bases) == 1 and ast.unparse(store.bases[0]) == "SQLiteWorkspaceMixin"
    # The mainline facade coordinates these transitions with its in-process caches
    # and the execution owner. SQL and transaction bodies remain inside the delegates.
    transitions = {
        "start_task_checkpoint": "checkpoints.save_checkpoint",
        "cancel_task": "self.request_cancel",
        "delete_task": "sessions.delete_task",
        "request_cancel": "recovery.request_cancel",
        "_finish_cancel_cleanup": "ExecutionOwnershipManager",
        "resolve_recovery": "recovery.resolve_recovery",
    }
    aliases = {"resume_checkpoint": "get_checkpoint", "get_session_event": "get_event"}
    for method in store.body:
        assert isinstance(method, ast.FunctionDef)
        if method.name == "__init__" or method.decorator_list:
            continue
        if method.name in transitions:
            calls = {ast.unparse(n.func) for n in ast.walk(method) if isinstance(n, ast.Call)}
            assert transitions[method.name] in calls
            assert not any(c.endswith((".execute", ".commit", ".rollback")) for c in calls)
            continue
        assert not method.name.startswith("_")
        assert len(method.body) == 1 and isinstance(method.body[0], ast.Return | ast.Expr)
        call = method.body[0].value
        assert isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
        assert call.func.attr == aliases.get(method.name, method.name)
        assert ast.unparse(call.args[0]) == "self._resources"


def test_transaction_helpers_do_not_open_or_commit_connections():
    for path in (ROOT / "persistence").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef) or not node.name.endswith("_tx"):
                continue
            assert "connection" in {arg.arg for arg in node.args.args}
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                name = (
                    call.func.id
                    if isinstance(call.func, ast.Name)
                    else getattr(call.func, "attr", "")
                )
                assert name not in {
                    "connect",
                    "connect_write",
                    "open_connection",
                    "commit",
                    "rollback",
                }
