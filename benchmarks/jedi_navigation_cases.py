"""Frozen small navigation cases and name-index comparison (no model calls)."""

import argparse
import hashlib
import json
from pathlib import Path

from benchmarks.jedi_navigation_probe import Query, probe
from patchloop.intelligence.index import RepositoryIndexer

LIB = "def work():\n    return 1\n"
CLASSES = "class A:\n    def run(self):\n        pass\nclass B:\n    def run(self):\n        pass\n"
CASES = [
    (
        "import_alias",
        {"lib.py": LIB, "main.py": "from lib import work as go\ngo()\n"},
        "main.py",
        2,
        "go",
        "definition",
        [("lib.py", 1)],
    ),
    (
        "module_alias",
        {"lib.py": LIB, "main.py": "import lib as x\nx.work()\n"},
        "main.py",
        2,
        "work",
        "definition",
        [("lib.py", 1)],
    ),
    (
        "cross_file",
        {"lib.py": LIB, "main.py": "from lib import work\nwork()\n"},
        "main.py",
        2,
        "work",
        "definition",
        [("lib.py", 1)],
    ),
    (
        "receiver_a",
        {"main.py": CLASSES + "a = A()\na.run()\n"},
        "main.py",
        8,
        "run",
        "definition",
        [("main.py", 2)],
    ),
    (
        "receiver_b",
        {"main.py": CLASSES + "b = B()\nb.run()\n"},
        "main.py",
        8,
        "run",
        "definition",
        [("main.py", 5)],
    ),
    (
        "inheritance",
        {"main.py": CLASSES + "class C(A):\n    pass\nC().run()\n"},
        "main.py",
        9,
        "run",
        "definition",
        [("main.py", 2)],
    ),
    (
        "shadow",
        {"main.py": "x = 1\ndef f():\n    x = 2\n    return x\n"},
        "main.py",
        4,
        "x",
        "definition",
        [("main.py", 3)],
    ),
    (
        "reexport",
        {
            "lib.py": LIB,
            "bridge.py": "from lib import work\n",
            "main.py": "from bridge import work\nwork()\n",
        },
        "main.py",
        2,
        "work",
        "definition",
        [("lib.py", 1)],
    ),
    (
        "relative_import",
        {
            "pkg/__init__.py": "",
            "pkg/lib.py": LIB,
            "pkg/main.py": "from .lib import work\nwork()\n",
        },
        "pkg/main.py",
        2,
        "work",
        "definition",
        [("pkg/lib.py", 1)],
    ),
    (
        "references",
        {"lib.py": LIB, "main.py": "from lib import work\nwork()\n"},
        "lib.py",
        1,
        "work",
        "references",
        [("lib.py", 1), ("main.py", 1), ("main.py", 2)],
    ),
    (
        "ambiguous_receiver",
        {"main.py": CLASSES + "def call(flag):\n    obj = A() if flag else B()\n    obj.run()\n"},
        "main.py",
        9,
        "run",
        "definition",
        [("main.py", 2), ("main.py", 5)],
    ),
    (
        "dynamic_attribute",
        {"main.py": "def call(obj, name):\n    getattr(obj, name)()\n"},
        "main.py",
        2,
        "getattr",
        "definition",
        [],
    ),
]


def setup_case(directory: Path, case: tuple) -> Query:
    _, files, path, line, token, operation, _ = case
    directory.mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    column = files[path].splitlines()[line - 1].rindex(token)
    return Query(path=path, line=line, column=column, operation=operation)


def name_candidates(root: Path, query: Query, token: str) -> list[dict]:
    snapshot = RepositoryIndexer(root).build()
    symbols = {symbol.id: symbol for file in snapshot.files for symbol in file.symbols}
    targets = {
        target
        for file in snapshot.files
        for ref in file.references
        if ref.path == query.path and ref.line == query.line and ref.name == token
        for target in ref.target_symbol_ids
    }
    return [
        {"path": symbols[key].path, "line": symbols[key].start_line, "name": symbols[key].name}
        for key in sorted(targets)
    ]


def evaluate(root: Path) -> dict:
    if root.exists():
        raise ValueError("use a new output directory; existing fixtures are never overwritten")
    rows = []
    for case in CASES:
        name, files, _, _, token, operation, expected = case
        directory = root / name
        query = setup_case(directory, case)
        result = probe(directory, query)
        actual = {(item["path"], item["line"]) for item in result["candidates"]}
        baseline = name_candidates(directory, query, token) if operation == "definition" else None
        rows.append(
            {
                "case": name,
                "expected": expected,
                "jedi": result,
                "matches_expected": actual == set(expected)
                and result["status"] == ("ok" if expected else "unresolved"),
                "name_candidates": baseline,
                "name_matches_expected": None
                if baseline is None
                else {(item["path"], item["line"]) for item in baseline} == set(expected),
                "fixture_sha256": {
                    path: hashlib.sha256(text.encode()).hexdigest() for path, text in files.items()
                },
            }
        )
    return {
        "schema_version": "patchloop.jedi-cases.v1",
        "cases": rows,
        "decision": "adopt_candidate" if all(row["matches_expected"] for row in rows) else "defer",
        "production_enabled": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    result = evaluate(args.output_dir)
    with (args.output_dir / "report.json").open("x", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    print(
        json.dumps(
            {
                "decision": result["decision"],
                "passed": sum(row["matches_expected"] for row in result["cases"]),
                "total": len(CASES),
            }
        )
    )


if __name__ == "__main__":
    main()
