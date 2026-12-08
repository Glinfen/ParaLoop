"""Real-store scenarios shared by frozen baseline generation and regression tests."""

import json

from paraloop.domain import Task, TaskBudget, TaskExecutionConfig, TaskRuntimeCondition, ToolCall
from paraloop.events import EventLogger
from paraloop.execution.approvals import ApprovalService
from paraloop.persistence import SQLiteStore
from paraloop.providers import FakeProvider, ModelResponse
from paraloop.security import RiskLevel
from paraloop.session.models import Turn, TurnRole
from paraloop.tools import PermissionLevel, ReadFileTool, ToolContext, ToolGateway, ToolPolicy
from tests.support.layered_harness_fixtures import bound_fake
from tests.support.runtime_equivalence import FROZEN_SANDBOX_IMAGE, trace
from tests.support.session_faults import AuditedExternalWriteTool, FaultBarrier


def freeze_boundary_environment(monkeypatch):
    from paraloop.context import layered_workflow

    environment = layered_workflow.ExecutionEnvironmentV1

    def fixed_environment(**fields):
        fields.update(cwd="equivalence-repository", workspace_ref="equivalence-repository")
        return environment(**fields)

    monkeypatch.setattr(layered_workflow, "ExecutionEnvironmentV1", fixed_environment)


def boundary_trace(runtime_type, root, scenario):
    repository = root / "equivalence-repository"
    repository.mkdir()
    (repository / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    audit = root / "audit.jsonl"
    events = EventLogger(root / "events.jsonl")

    class BoundaryStore(SQLiteStore):
        armed = True

        def commit_effect(self, effect, **kwargs):
            if self.armed and scenario.startswith("transaction_"):
                self.armed = False
                if scenario == "transaction_before":
                    raise KeyboardInterrupt("before result transaction")
                super().commit_effect(effect, **kwargs)
                raise KeyboardInterrupt("after result transaction")
            return super().commit_effect(effect, **kwargs)

        def claim_effect(self, effect_id, **kwargs):
            if self.armed and scenario == "input_supersede":
                self.armed = False
                owned = self.get_task(kwargs["lease_guard"].task_id)
                self.append_turn(
                    Turn(
                        session_id=owned.session_id,
                        role=TurnRole.USER,
                        content="Do not write the stale result.",
                        client_submission_id="constraint",
                    )
                )
            return super().claim_effect(effect_id, **kwargs)

    store = BoundaryStore(root / "state.db")
    write = ToolCall(id="write", name="legacy_external_write", arguments={"path": "audit.txt"})
    responses = [ModelResponse(tool_calls=[write]), ModelResponse(content="Finished.")]
    if scenario == "bounded_review":
        responses = [
            ModelResponse(content="Draft: locate the definition."),
            ModelResponse(
                tool_calls=[ToolCall(id="read", name="read_file", arguments={"path": "app.py"})]
            ),
            ModelResponse(content="VALUE is defined in app.py:1."),
        ]
    bounded = scenario == "bounded_review"
    provider = bound_fake(responses) if bounded else FakeProvider(responses)
    policy = ToolPolicy(
        frozenset(
            {PermissionLevel.READ} if bounded else {PermissionLevel.READ, PermissionLevel.WRITE}
        ),
        approval_threshold=RiskLevel.MEDIUM if scenario == "approval_resume" else None,
        require_plan_for_mutations=False,
    )
    task = Task(
        id="boundary",
        goal="Inspect VALUE and record the result.",
        repository=str(repository),
        budget=TaskBudget(max_steps=6, max_logical_tool_calls=1),
        execution=TaskExecutionConfig(
            sandbox_image=FROZEN_SANDBOX_IMAGE,
            prompt_cache_layout="append_only" if bounded else "legacy",
            append_only_optimization="layered_v1" if bounded else "baseline_v1",
            tool_contract_version="recovery_v1" if bounded else "legacy_v1",
            exploration_policy="bounded_v1" if scenario == "bounded_review" else "legacy_v1",
            exploration_completion_policy="verify_once_v1"
            if scenario == "bounded_review"
            else "legacy_v1",
        ),
    )

    def make_runtime():
        gateway = ToolGateway(
            ToolContext(repository),
            [ReadFileTool()]
            if bounded
            else [ReadFileTool(), AuditedExternalWriteTool(FaultBarrier(audit), "action")],
            events,
            policy=policy,
        )
        return runtime_type(provider, gateway, events, store, owner_id="fixture-owner")

    runtime = make_runtime()
    boundaries = []

    def capture():
        boundaries.append(
            {
                "task": store.get_task(task.id).model_dump(mode="json"),
                "checkpoint": store.get_checkpoint(task.id).model_dump(mode="json"),
                "effects": [e.model_dump(mode="json") for e in store.list_effects(task.id)],
                "requests": len(provider.requests),
            }
        )

    try:
        result = runtime.run(task)
    except KeyboardInterrupt:
        capture()
        runtime = make_runtime()
        result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    if scenario == "approval_resume":
        assert result.runtime_condition is TaskRuntimeCondition.WAITING_FOR_APPROVAL
        capture()
        approval = store.list_approvals(task.id)[0]
        ApprovalService(store).decide(
            approval.id,
            approved=True,
            source="fixture",
            expected_version=approval.version,
            workspace_ref=task.repository,
            policy_version=policy.version,
            config_version="1",
        )
        runtime = make_runtime()
        result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    capture()
    audit_records = (
        [json.loads(line) for line in audit.read_text().splitlines()] if audit.exists() else []
    )
    # The audit clock belongs to the test harness, outside the production trace.
    for record in audit_records:
        record.pop("timestamp")
    # Approval identity includes the workspace path. Recompute only these known
    # derived values from normalized input, validating the real binding first.
    # No arbitrary hash or identity is dropped from the trace.
    from paraloop.execution.approvals import stable_approval_id
    from paraloop.execution.models import Effect

    identities = {}
    for approval in store.list_approvals(task.id):
        effect = store.get_effect(approval.effect_id)
        assert approval.effect_fingerprint == effect.content_fingerprint()
        assert approval.id == stable_approval_id(
            effect, policy_version=approval.policy_version, config_version=approval.config_version
        )
        normalized = Effect.model_validate_json(
            effect.model_dump_json().replace(json.dumps(str(root))[1:-1], "<ROOT>")
        )
        identities[approval.effect_fingerprint] = normalized.content_fingerprint()
        identities[approval.id] = stable_approval_id(
            normalized,
            policy_version=approval.policy_version,
            config_version=approval.config_version,
        )
    return trace(
        result,
        provider,
        runtime.gateway,
        events,
        root,
        store.get_checkpoint(task.id),
        identities=identities,
        extra={
            "states": boundaries,
            "audit": audit_records,
            "external_file": (repository / "audit.txt").read_text()
            if (repository / "audit.txt").exists()
            else None,
            "steps": [s.model_dump(mode="json") for s in store.list_steps(task.id)],
            "approvals": [a.model_dump(mode="json") for a in store.list_approvals(task.id)],
        },
    )
