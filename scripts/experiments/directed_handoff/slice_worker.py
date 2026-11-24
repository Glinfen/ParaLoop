"""Study-only admission and private draft transfer. The project publishes only A and B."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import threading
import urllib.request
from pathlib import PurePosixPath

from patchloop.project.shared_work import SharedWork, text_merge

MODES = ("serial", "free", "split", "sense", "refs")


def named_calls(goal):
    names = re.findall(r"(?<![\w.])([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*)\s*\(", goal)
    return {
        n
        for n in names
        if n.rsplit(".", 1)[-1][0].islower()
        and n not in {"if", "for", "and", "or", "with", "e.g", "i.e"}
    }


def tracked(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args]).decode("utf-8")


def relevant_source(repo, sha, a, b):
    """Only the pristine tree and explicitly named or symbol-matching Python files."""
    names = sorted(tracked(repo, "ls-tree", "-r", "--name-only", sha).splitlines())
    names = [p for p in names if p.endswith(".py") and not p.startswith(".")]
    goal = a + "\n" + b
    mentioned = re.findall(r"[\w./-]+\.py\b", goal)
    paths = [p for p in names if any(p == q or p.endswith("/" + q) for q in mentioned)]
    words = set(re.findall(r"\b[A-Za-z_]\w*\b", goal))
    if not paths:
        paths = [p for p in names if PurePosixPath(p).stem in words][:4]
    result = {}
    for path in paths[:4]:
        raw = tracked(repo, "show", sha + ":" + path)
        lines = raw.splitlines()
        module = ast.parse(raw)
        kept = set()
        for node in ast.walk(module):
            if (
                isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in words
            ):
                end = node.lineno + 2 if isinstance(node, ast.ClassDef) else node.end_lineno
                kept.update(range(node.lineno - 1, min(len(lines), end)))
        result[path] = "\n".join(f"{i + 1}: {lines[i]}" for i in sorted(kept))[:7200]
    layout = sorted(
        {str(PurePosixPath(p).parent) for p in names if len(PurePosixPath(p).parts) <= 4}
    )
    return {"excerpts": result, "existing_python_directories": layout[:100]}


def completion(instructions, data):
    body = {
        "model": "deepseek-flash",
        "reasoning_effort": "high",
        "thinking": {"type": "enabled"},
        "stream": False,
        "max_tokens": 16384,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
    }
    req = urllib.request.Request(
        "http://127.0.0.1:8311/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer pilot-only", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=210) as response:
        obj = json.load(response)
    value = obj["choices"][0]
    if value.get("finish_reason") != "stop":
        raise ValueError("incomplete preparation response")
    text = value["message"]["content"].strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(text)


ROUTER = """PATCHLOOP_SLICE_ROUTER_V1. Using only the two public requests, determine whether
some implementation of B needs a changing contract that A owns. A shared file, class or
topic alone is insufficient. Return a JSON object with depends (boolean), quote_a, quote_b
(exact substrings of the corresponding request), defer (the dependent B operation), and
independent (what B could actually build before A). If independent, leave defer empty."""

DRAFT = """PATCHLOOP_SLICE_DRAFT_V1. You are the early part of worker B. A is still developing.
Prepare only independent, reusable B code or tests on the common base. The later B agent
will do the wiring on A's verified version. Do not implement A, duplicate its public entry
point, guess its final signature, or edit existing files. You may draft up to three new
Python source/test files under existing directories, or zero if none add value. Use viable
package imports and test conventions. Return one JSON object with files (array of
{path, content}, full UTF-8 files), done (short explanation), deferred (what needs A).
These are unverified private drafts. Do not claim that tests ran."""


def semantic(a, b):
    vote = completion(ROUTER, {"A": a, "B": b})
    if type(vote["depends"]) is not bool:
        raise ValueError("classifier returned an invalid decision")
    if vote["depends"] and not all(
        isinstance(vote.get(k), str) and vote[k].strip() for k in ("quote_a", "quote_b", "defer")
    ):
        raise ValueError("missing evidence for a dependency")
    if vote["depends"] and (vote["quote_a"] not in a or vote["quote_b"] not in b):
        raise ValueError("dependency quotes do not match the requests")
    return vote


SCOPED_REFERENCES = """PATCHLOOP_SCOPED_REFERENCES_V1. Judge the owner of each part of B in
the FINAL combined revision. Name B's independently implementable work and the concrete B
integration operation, if any. For that operation, ask what A changes about the implementation
surface or contract it must ultimately use. A standalone implementation of B on the old
revision can pass all B tests and still need to redo that integration. Separately changing
methods of the same class or using a stable interface does not require deferring either task.
Return one JSON object with depends (boolean for deferring the integration operation),
evidence_a and evidence_b (arrays of up to four supplied IDs from the corresponding task),
defer (only the operation whose final implementation needs A's change, empty when none),
and independent (concrete B work that can start now). Cite the items that directly support
your decision. Do not invent a dependency merely because goals are related."""


def evidence_units(prefix, goal):
    parts = re.split(r"\n+|(?<=[.!?])\s+(?=[A-Z])", goal)
    text = [part.strip() for part in parts if part.strip()]
    return {f"{prefix}{i:02}": part for i, part in enumerate(text, 1)}


def referenced_semantic(a, b):
    sources = {"A": evidence_units("A", a), "B": evidence_units("B", b)}
    vote = completion(SCOPED_REFERENCES, sources)
    if type(vote.get("depends")) is not bool:
        raise ValueError("missing dependency decision")
    for field in ("defer", "independent"):
        if not isinstance(vote.get(field), str) or (vote["depends"] and not vote[field].strip()):
            raise ValueError("missing work boundary")
    evidence = {}
    for label, units in sources.items():
        ids = vote.get("evidence_" + label.lower())
        if (
            not isinstance(ids, list)
            or len(ids) > 4
            or (vote["depends"] and not ids)
            or any(not isinstance(i, str) or i not in units for i in ids)
            or len(ids) != len(set(ids))
        ):
            raise ValueError("unavailable public evidence ID")
        evidence.update({i: units[i] for i in ids})
    return {**vote, "source_quotes": evidence}


def validate_files(draft, tree):
    existing = set(tree)
    parents = {str(PurePosixPath(p).parent) for p in existing if p.endswith(".py")}
    files = {}
    entries = draft["files"]
    if not isinstance(entries, list) or len(entries) > 3:
        raise ValueError("invalid draft file count")
    for item in entries:
        path, content = item["path"], item["content"]
        p = PurePosixPath(path)
        if (
            not re.fullmatch(r"[\w/-]+\.py", path)
            or p.is_absolute()
            or p.as_posix() != path
            or path in existing
            or path in files
            or str(p.parent) not in parents
            or not isinstance(content, str)
            or len(content.encode()) > 32768
        ):
            raise ValueError("invalid draft path or size")
        ast.parse(content)
        files[path] = content
    return files


class Admission:
    def __init__(self, worker, mode):
        self.worker, self.mode = worker, mode
        self.started = False
        self.route, self.handles, self.note = None, {}, ""
        self.ready = threading.Event()
        self.routed = threading.Event()
        self.released = False
        self.peer = ""

    def early(self, a, b, sha):
        try:
            names = sorted(named_calls(a) & named_calls(b))
            vote = {"depends": bool(names), "shared_calls": names}
            if not names and self.mode == "sense":
                vote = semantic(a, b)
            elif not names and self.mode == "refs":
                vote = referenced_semantic(a, b)
            self.route = bool(vote["depends"])
            self.worker.event("slice_route", mode=self.mode, vote=vote)
            self.routed.set()
            if not self.route:
                return
            repo = self.worker.work
            data = {
                "A": a,
                "B": b,
                "dependency_evidence": vote,
                "common_base": relevant_source(repo, sha, a, b),
            }
            self.worker.event("slice_preparation_started", base=sha)
            draft = completion(DRAFT, data)
            files = validate_files(
                draft, tracked(repo, "ls-tree", "-r", "--name-only", sha).splitlines()
            )
            self.peer = hashlib.sha256((sha + "\0" + b).encode()).hexdigest()[:32]
            self.handles = {
                path: (i, content) for i, (path, content) in enumerate(files.items(), 1)
            }
            entries = [
                {"artifact": i, "path": p, "sha256": hashlib.sha256(s.encode()).hexdigest()}
                for p, (i, s) in self.handles.items()
            ]
            self.note = (
                "Your own private preparation on the common base is available below. "
                "Inspect the current worktree and adopt useful files by calling apply_shared_work "
                "with peer, artifact and path below. Verify these drafts against this version. "
                "You own the original goal and must verify the combined behavior.\n"
                + json.dumps(
                    {
                        "peer": self.peer,
                        "files": entries,
                        "done": str(draft.get("done", ""))[:1600],
                        "deferred": str(draft.get("deferred", ""))[:1600],
                    }
                )
            )
            self.worker.event(
                "slice_draft_ready",
                files=entries,
                done=draft.get("done"),
                deferred=draft.get("deferred"),
            )
        except Exception as exc:
            self.worker.event(
                "slice_preparation_error", error=type(exc).__name__, detail=str(exc)[:280]
            )
        finally:
            self.routed.set()
            self.ready.set()

    def admit(self, job_a):
        terminal = bool(job_a and job_a.status.value in self.worker.terminal)
        if self.mode == "free":
            return True
        if self.mode == "serial":
            return terminal
        if not self.started:
            a, b = (
                json.loads((self.worker.pub / (k + ".json")).read_bytes())["goal"]
                for k in ("A", "B")
            )
            sha = tracked(self.worker.work, "rev-parse", "HEAD").strip()
            self.started = True
            if not terminal:
                threading.Thread(target=self.early, args=(a, b, sha), daemon=True).start()
        if terminal or (self.routed.is_set() and not self.route):
            self.released = True
            self.worker.event(
                "slice_release",
                predecessor=job_a.status.value if job_a else None,
                draft_ready=self.ready.is_set(),
                dependency=self.route,
            )
            return True
        return False

    def spec(self, label, spec):
        if label == "B" and self.ready.is_set() and self.note:
            return spec.model_copy(
                update={"plan_text": "\n".join(filter(None, (spec.plan_text, self.note)))}
            )
        return spec

    def install(self):
        old = SharedWork.target

        def target(channel, peer_id, n, path, local):
            if self.peer and peer_id == self.peer:
                entry = self.handles.get(path)
                if channel.job.request_id != "B" or not self.released or not entry or entry[0] != n:
                    raise ValueError("no matching private draft for this worker")
                return text_merge(None, local, entry[1])
            return old(channel, peer_id, n, path, local)

        SharedWork.target = target
        self.worker.slice_admit = self.admit
        self.worker.slice_spec = self.spec


def adapt_driver(source):
    admission = '(mode=="parallel" or (jA and jA.status.value in terminal))'
    submission = "j=store.projects.submit(project.id,n,s)"
    if source.count(admission) != 1 or source.count(submission) != 1:
        raise ValueError("pinned worker no longer has the measured admission points")
    return source.replace(admission, "slice_admit(jA)").replace(
        submission, "j=store.projects.submit(project.id,n,slice_spec(n,s))"
    )
