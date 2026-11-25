"""Durable provider calls shared by agent steps and context compression."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from time import monotonic
from typing import Protocol, cast

from patchloop.context.engine import ContextEngine
from patchloop.context.presentation import semantic_hash
from patchloop.domain import Task
from patchloop.execution.model_call_contracts import (
    ModelAccountingState,
    ModelCallEvents,
    ModelCallPolicy,
    RequestAdmissionPolicy,
)
from patchloop.persistence_contracts import (
    InputRevisionConflict,
    LeaseGuard,
    LeaseLost,
    ModelCallStore,
    ProviderAttemptOutcome,
    ProviderAttemptRecord,
    ProviderAttemptStatus,
    ProviderRequestConflict,
    ProviderRequestRecord,
    ProviderRequestStatus,
    ProviderUsageStatus,
    RequestHistory,
    can_retry_provider_request,
    requires_provider_reconciliation,
)
from patchloop.providers.base import (
    ControlAction,
    EncodedRequest,
    ModelProvider,
    ModelResponse,
    ProviderEvent,
    ProviderEventObserver,
    ProviderEventType,
    ProviderGateway,
    ProviderRequest,
    ProviderRequestPurpose,
)
from patchloop.providers.base import ProviderGateway as ProviderGatewayPort
from patchloop.providers.context_budget import (
    admit_context,
    context_safety_units,
    input_fingerprint,
    projection_units,
)
from patchloop.providers.continuation import ContinuationCodec
from patchloop.providers.contracts import (
    ChatDialect,
    ProviderAuth,
    ProviderBinding,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorKind,
    ProviderGeneration,
    ProviderProtocol,
    ProviderTransportConfig,
    termination_details,
)
from patchloop.providers.factory import effective_request_header
from patchloop.providers.gateway import LegacyProviderAdapter
from patchloop.providers.transport import TransportControlError
from patchloop.providers.usage import UsageNormalizer

_interactive_pause = ContextVar("interactive_provider_pause", default=False)


@contextmanager
def pause_provider_on_keyboard_interrupt() -> Iterator[None]:
    token = _interactive_pause.set(True)
    try:
        yield
    finally:
        _interactive_pause.reset(token)


class RequestWriter(Protocol):
    def begin_provider_request(
        self,
        record: ProviderRequestRecord,
        *,
        lease_guard: LeaseGuard,
        request_history: RequestHistory | None = None,
        explicit_retry: bool = False,
    ) -> ProviderRequestRecord: ...


class ModelCallService:
    def __init__(
        self,
        gateway: ProviderGateway,
        binding: ProviderBinding,
        *,
        store: ModelCallStore | None,
        request_writer: RequestWriter | None = None,
        provider_name: str,
        lease_guard: Callable[[], LeaseGuard | None],
        assert_ownership: Callable[[], None],
        control: Callable[[], ControlAction | None],
        observer: ProviderEventObserver | None = None,
        clock: Callable[[], float] = monotonic,
        acknowledged_unknown_attempt_ids: frozenset[str] = frozenset(),
    ) -> None:
        self._provider_gateway = gateway
        self.provider_binding = binding
        self.state_store = store
        self._request_writer = request_writer or store
        self._provider_name = provider_name
        self._lease_guard = lease_guard
        self._assert_ownership = assert_ownership
        self._provider_request_control = control
        self._provider_event_observer = observer
        self._clock = clock
        self._accounting = ModelAccountingState()
        self._authorized_retry_request_id: str | None = None
        self._acknowledged_unknown_attempt_ids = acknowledged_unknown_attempt_ids

    def authorize_request_retry(self, request_id: str, *, task_id: str) -> frozenset[str]:
        """Authorize one explicit resume, without changing the failed attempt or its usage."""
        self._assert_ownership()
        request = self.get_request(request_id)
        attempts = self.list_attempts(request_id)
        guard = self._lease_guard()
        # A crash can leave the old attempt RUNNING. Ownership has already been
        # acquired here, so a different execution ID cannot still hold the lease.
        # begin_provider_attempt atomically records that old attempt as interrupted.
        if guard is None or not can_retry_provider_request(
            request, attempts, task_id=task_id, active_execution_id=guard.execution_id
        ):
            raise ValueError("explicit provider retry requires the exact failed transport request")
        self._authorized_retry_request_id = request_id
        self._acknowledged_unknown_attempt_ids |= frozenset(a.attempt_id for a in attempts)
        return self._acknowledged_unknown_attempt_ids

    def check_retry_target(self, request_id: str | None) -> None:
        if self._authorized_retry_request_id not in {None, request_id}:
            raise ProviderError(
                ProviderErrorKind.TRUNCATED,
                "the frozen retry request changed; resume without a retry ID",
            )

    def snapshot(self) -> ModelAccountingState:
        return self._accounting.model_copy(deep=True)

    def restore(self, snapshot: ModelAccountingState, *, task_id: str | None = None) -> None:
        self._accounting = snapshot.model_copy(deep=True)
        if not (task_id and self.state_store):
            return
        attempts = self.state_store.list_task_provider_attempts(task_id)
        accounted = set(snapshot.accounted_provider_attempt_ids)
        for request_id in dict.fromkeys(
            a.request_id for a in attempts if a.attempt_id not in accounted
        ):
            if self.get_request(request_id).status is ProviderRequestStatus.INVALIDATED:
                self.account_interrupted_request(request_id)
        if not snapshot.unknown_usage_attempts:
            return
        if not any(
            a.rejected_credentials
            and a.usage_status is ProviderUsageStatus.UNKNOWN
            and a.attempt_id in accounted
            for a in attempts
        ):
            return
        # Older writers charged a reservation for plain HTTP authentication refusals.
        # Bound the cached totals by the remaining possible charges, also on repeat restore.
        outstanding = [
            a
            for a in attempts
            if not a.rejected_credentials
            and a.request_sent is not False
            and (
                a.usage_status is ProviderUsageStatus.UNKNOWN
                or (a.usage is not None and a.usage.cost_status == "unknown")
                or a.status is ProviderAttemptStatus.RUNNING
            )
        ]
        state = self._accounting
        state.unknown_usage_attempts = min(state.unknown_usage_attempts, len(outstanding))
        state.reserved_cost_usd = min(
            state.reserved_cost_usd, sum(a.budget_reservation_usd for a in outstanding)
        )
        if state.unknown_model_usage_steps:
            steps = {
                rid: self.get_request(rid).step_index for rid in {a.request_id for a in attempts}
            }
            refused_steps = {steps[a.request_id] for a in attempts if a.rejected_credentials}
            unresolved_steps = {steps[a.request_id] for a in attempts if not a.usage_resolved}
            resolved = refused_steps - unresolved_steps
            state.unknown_model_usage_steps = [
                s for s in state.unknown_model_usage_steps if s not in resolved
            ]
        if (
            not outstanding
            and not state.unknown_model_usage_steps
            and state.cost_status == "unknown"
        ):
            state.cost_status = (
                "estimated"
                if any(a.usage and a.usage.cost_status == "estimated" for a in attempts)
                else "legacy"
            )

    def get_request(self, request_id: str) -> ProviderRequestRecord:
        if self.state_store is None:
            raise KeyError(request_id)
        return self.state_store.get_provider_request(request_id)

    def list_attempts(self, request_id: str) -> list[ProviderAttemptRecord]:
        return (
            [] if self.state_store is None else self.state_store.list_provider_attempts(request_id)
        )

    def account_response(
        self,
        request_id: str,
        response: ModelResponse,
        *,
        step_index: int | None = None,
        ordinary: bool = False,
    ) -> bool:
        state = self._accounting
        if request_id in state.accounted_provider_request_ids:
            return False
        if (
            ordinary
            and not state.accounted_provider_request_ids
            and step_index in state.accounted_model_response_steps
        ):
            return False
        state.record_usage(response.usage)
        if step_index is not None:
            if (
                response.usage.input_tokens_reported is False
                or response.usage.output_tokens_reported is False
            ) and step_index not in state.unknown_model_usage_steps:
                state.unknown_model_usage_steps.append(step_index)
            if ordinary:
                state.accounted_model_response_steps.append(step_index)
        if not ordinary or self.request_exists(request_id):
            state.accounted_provider_request_ids.append(request_id)
            self.account_attempts(request_id)
        return True

    def account_interrupted_request(self, request_id: str) -> None:
        state = self._accounting
        if request_id not in state.accounted_provider_request_ids:
            state.provider_requests = max(
                state.provider_requests, len(state.accounted_provider_request_ids) + 1
            )
            state.accounted_provider_request_ids.append(request_id)
        self.account_attempts(request_id)

    def execute(
        self,
        policy: ModelCallPolicy,
        request: ProviderRequest,
        admission_policy: RequestAdmissionPolicy | None,
        *,
        emit: ModelCallEvents,
    ) -> ModelResponse:
        """Run or recover one logical provider request without committing partial output."""

        self.check_retry_target(request.request_id)
        if not self.request_exists(request.request_id):
            if admission_policy is None:
                raise ValueError("a new request requires an admission policy")
            admission = admit_context(request, self.provider_binding, **asdict(admission_policy))
            emit(
                "context.admission",
                {
                    **admission.model_dump(mode="json"),
                    "purpose": request.purpose.value,
                    "generation_purpose": "finalization"
                    if request.purpose is ProviderRequestPurpose.AGENT_STEP
                    and policy.finalization_pending
                    else request.purpose.value,
                    "input_fingerprint": input_fingerprint(request),
                    "request_sent": False,
                    "request_id": request.request_id,
                    "window_source": policy.context_budget_policy
                    if policy.context_budget_policy != "legacy_v1"
                    else "task_context_plus_fixed_reserve",
                },
            )
            if not admission.fits:
                raise ProviderError(
                    ProviderErrorKind.CONTEXT_LIMIT,
                    "request cannot fit before freezing or usage reservation",
                    details=admission.model_dump(mode="json"),
                )

        if policy.append_only_optimization == "layered_v1":
            deadline = policy.deadline_monotonic
            remaining = policy.budget.max_seconds if deadline is None else deadline - self._clock()
            if remaining <= 0:
                raise ProviderError(
                    ProviderErrorKind.BUDGET_EXCEEDED,
                    "task time budget is exhausted before provider request",
                    details={"timeout_layer": "task"},
                )
            request = request.model_copy(
                update={
                    "total_timeout_seconds": min(
                        remaining, self.provider_binding.transport.total_timeout_seconds
                    )
                }
            )

        emit(
            "provider.timeout_budget",
            {
                "request_id": request.request_id,
                "task_remaining_seconds": max(
                    0.0,
                    policy.budget.max_seconds
                    if policy.deadline_monotonic is None
                    else policy.deadline_monotonic - self._clock(),
                ),
                "request_seconds": request.total_timeout_seconds
                or self.provider_binding.transport.total_timeout_seconds,
                "attempt_seconds": self.provider_binding.transport.attempt_timeout_seconds,
                "idle_seconds": self.provider_binding.transport.idle_timeout_seconds,
                "max_retries": self.provider_binding.transport.max_retries,
                "retry_delay_seconds": self.provider_binding.transport.retry_delay_seconds,
            },
        )

        if policy.task_binding is None:
            raise ProviderError(
                ProviderErrorKind.CONFIGURATION,
                "task has no provider binding",
            )
        if policy.task_binding.fingerprint != self.provider_binding.fingerprint:
            raise ProviderError(
                ProviderErrorKind.CONFIGURATION,
                "runtime provider does not match the task provider binding",
            )

        prior_request = (
            self.get_request(request.request_id)
            if self.request_exists(request.request_id)
            else None
        )
        guard = self._lease_guard() if self.state_store is not None else None
        prior_attempts: list[ProviderAttemptRecord] = []
        if self.state_store is not None:
            if guard is None:
                raise LeaseLost(policy.task_id)
            if prior_request is not None:
                prior_attempts = self.state_store.list_provider_attempts(request.request_id)
                if (
                    prior_request.response is None
                    and prior_request.binding_fingerprint == self.provider_binding.fingerprint
                    and self._authorized_retry_request_id != request.request_id
                    and any(
                        attempt.execution_id != guard.execution_id
                        and requires_provider_reconciliation(attempt)
                        for attempt in prior_attempts
                    )
                ):
                    self.account_attempts(
                        request.request_id, owning_execution_id=guard.execution_id
                    )
                    raise ProviderError(
                        ProviderErrorKind.TRUNCATED,
                        "prior provider request has no committed response; reconciliation required",
                        request_sent=False,
                        usage_unknown=any(not attempt.usage_resolved for attempt in prior_attempts),
                    )
        if prior_request is not None and prior_request.response is None:
            # A new transport attempt must use the previously admitted request bytes.
            project = getattr(self.state_store, "project_provider_request", None)
            if project is not None:
                try:
                    archived = project(request.request_id, for_replay=True)
                except KeyError:
                    pass  # V1 boundaries are authenticated by the original digest below.
                except ProviderRequestConflict as exc:
                    raise ProviderError(
                        ProviderErrorKind.TRUNCATED,
                        "the frozen request cannot be replayed; resume with new input",
                        request_sent=False,
                    ) from exc
                else:
                    if self._authorized_retry_request_id == request.request_id and (
                        archived.input_revision != request.input_revision
                        or archived.tools != request.tools
                    ):
                        raise ProviderError(
                            ProviderErrorKind.TRUNCATED, "the frozen retry request changed"
                        )
                    request = archived.model_copy(
                        update={"total_timeout_seconds": request.total_timeout_seconds}
                    )
        record = ProviderRequestRecord(
            request_id=request.request_id,
            task_id=request.task_id,
            purpose=request.purpose,
            step_index=request.step_index,
            epoch_generation=request.epoch_generation,
            input_revision=request.input_revision,
            compression_part=request.compression_part,
            binding_fingerprint=self.provider_binding.fingerprint,
            # A durable response is bound to the original logical request. Reading it
            # does not transmit the (possibly redacted) historical input again.
            input_digest=prior_request.input_digest
            if prior_request is not None and prior_request.response is not None
            else ContinuationCodec.input_digest(
                request.model_dump(mode="json", exclude={"request_id", "total_timeout_seconds"})
            ),
        )
        request_existed = prior_request is not None
        if policy.exploration_policy == "bounded_v1":
            emit(
                "retrieval.request_projection",
                {
                    "request_id": request.request_id,
                    "input_fingerprint": record.input_digest,
                    "stage": "prepared",
                    "presentations": [
                        message.model_dump(mode="json")
                        for message in request.messages
                        if message.role == "tool"
                    ],
                },
            )
        if not request_existed or (
            request.request_id not in self._accounting.accounted_provider_request_ids
            and self._accounting.provider_requests
            <= len(self._accounting.accounted_provider_request_ids)
        ):
            self._accounting.provider_requests += 1
        if not request_existed:
            emit(
                "provider.request.started",
                {
                    "request_id": request.request_id,
                    "purpose": request.purpose.value,
                    "model": self.provider_binding.model,
                    "binding_fingerprint": self.provider_binding.fingerprint,
                    "endpoint_fingerprint": hashlib.sha256(
                        self.provider_binding.base_url.encode("utf-8")
                    ).hexdigest(),
                    "input_budget": policy.budget.max_context_tokens,
                    "pricing_version": (
                        self.provider_binding.pricing.version
                        if self.provider_binding.pricing
                        else None
                    ),
                    "step": request.step_index,
                    "epoch_generation": request.epoch_generation,
                    "input_revision": request.input_revision,
                },
            )
        if self.state_store is not None:
            assert guard is not None
            assert self._request_writer is not None
            if self._authorized_retry_request_id == request.request_id:
                try:
                    stored = self._request_writer.begin_provider_request(
                        record, lease_guard=guard, explicit_retry=True
                    )
                except (InputRevisionConflict, ProviderRequestConflict) as exc:
                    raise ProviderError(
                        ProviderErrorKind.TRUNCATED,
                        "the frozen retry request changed; resume without a retry ID",
                    ) from exc
                self._authorized_retry_request_id = None
                emit(
                    "provider.request.retry_authorized",
                    {
                        "request_id": request.request_id,
                        "prior_attempt_ids": [a.attempt_id for a in prior_attempts],
                        "input_digest": stored.input_digest,
                        "source": "explicit_resume",
                        "usage_remains_unknown": True,
                    },
                )
            elif not request_existed:
                binding = self.provider_binding
                history = RequestHistory(
                    effective_request_header(binding, request),
                    {
                        "profile": binding.profile_id,
                        "route": semantic_hash({"base_url": binding.base_url}),
                        "model": binding.model,
                        "protocol": binding.protocol.value,
                        "window": binding.capabilities.context_window_tokens,
                        "input_window": policy.budget.max_context_tokens,
                        "prompt_layout": policy.prompt_cache_layout,
                        "prompt_optimization": policy.append_only_optimization,
                    },
                    request=request,
                )
                stored = self._request_writer.begin_provider_request(
                    record, lease_guard=guard, request_history=history
                )
            else:
                stored = self._request_writer.begin_provider_request(record, lease_guard=guard)
            if stored.status in {
                ProviderRequestStatus.RESPONSE_READY,
                ProviderRequestStatus.COMPLETED,
            }:
                if stored.response is None:
                    raise RuntimeError("completed provider request has no response")
                self._release_succeeded_reservations(request.request_id)
                return ContinuationCodec().validate_for_replay(
                    stored.response,
                    binding=self.provider_binding,
                    binding_fingerprint=stored.binding_fingerprint,
                    response_sha256=stored.response_sha256,
                )

        active_attempt_id: str | None = None
        visible_text: list[str] = []
        budget_error: ProviderError | None = None

        def observe(event: ProviderEvent) -> None:
            nonlocal active_attempt_id, budget_error
            if (
                event.timeout_layer == "request"
                and policy.deadline_monotonic is not None
                and self._clock() >= policy.deadline_monotonic
            ):
                event = event.model_copy(update={"timeout_layer": "task"})
            if event.type is ProviderEventType.ATTEMPT_STARTED:
                if event.attempt_id is None:
                    raise RuntimeError("attempt_started event has no attempt ID")
                active_attempt_id = event.attempt_id
                visible_text.clear()
                if (
                    policy.append_only_optimization == "layered_v1"
                    and policy.budget.max_cost_usd is not None
                    and self.provider_binding.pricing is None
                    and self._provider_name != "fake"
                ):
                    self._accounting.cost_status = "unknown"
                    budget_error = ProviderError(
                        ProviderErrorKind.BUDGET_EXCEEDED,
                        "provider pricing is unavailable; cost cap cannot be reserved",
                    )
                    raise TransportControlError("budget")
                reservation = self.reservation(request)
                token_reservation: tuple[int, int] | None = None
                if policy.append_only_optimization == "layered_v1":
                    try:
                        token_reservation = self._layered_token_reservation(policy, request, emit)
                    except ProviderError as exc:
                        budget_error = exc
                        raise TransportControlError("budget") from None
                if (
                    policy.budget.max_cost_usd is not None
                    and self._accounting.cost_usd + self._accounting.reserved_cost_usd + reservation
                    > policy.budget.max_cost_usd
                ):
                    budget_error = ProviderError(
                        ProviderErrorKind.BUDGET_EXCEEDED,
                        f"provider cost reservation exceeds task budget "
                        f"(${policy.budget.max_cost_usd:.4f})",
                    )
                    raise TransportControlError("budget")
                self._accounting.provider_attempts += 1
                self._accounting.reserved_cost_usd += reservation
                self._accounting.attempt_reservations[event.attempt_id] = reservation
                emit(
                    "provider.attempt.started",
                    {
                        "request_id": request.request_id,
                        "attempt_id": event.attempt_id,
                        "budget_reservation_usd": reservation,
                        "timing": event.timing,
                    },
                )
                if self.state_store is not None:
                    try:
                        self._assert_ownership()
                        guard = self._lease_guard()
                        if guard is None:
                            raise LeaseLost(policy.task_id)
                        ordinal = (
                            len(self.state_store.list_provider_attempts(request.request_id)) + 1
                        )
                        self.state_store.begin_provider_attempt(
                            ProviderAttemptRecord(
                                attempt_id=event.attempt_id,
                                request_id=request.request_id,
                                execution_id=guard.execution_id,
                                ordinal=ordinal,
                                budget_reservation_usd=reservation,
                                input_reservation_tokens=(
                                    None if token_reservation is None else token_reservation[0]
                                ),
                                output_reservation_tokens=(
                                    None if token_reservation is None else token_reservation[1]
                                ),
                            ),
                            lease_guard=guard,
                        )
                    except LeaseLost:
                        raise TransportControlError("lease_lost") from None
            elif (
                event.type is ProviderEventType.TEXT_DELTA
                and active_attempt_id is not None
                and event.attempt_id == active_attempt_id
                and event.request_id == request.request_id
                and request.purpose is ProviderRequestPurpose.AGENT_STEP
            ):
                visible_text.append(event.delta or "")
            elif event.type is ProviderEventType.ATTEMPT_FAILED:
                if active_attempt_id is not None:
                    if (
                        event.attempt_id != active_attempt_id
                        or event.request_id != request.request_id
                    ):
                        raise TransportControlError("lease_lost")
                    if event.failed_response is not None and self.state_store is not None:
                        failed_guard = self._lease_guard()
                        if failed_guard is None:
                            raise TransportControlError("lease_lost")
                        self.state_store.record_provider_failed_response(
                            active_attempt_id, event.failed_response, lease_guard=failed_guard
                        )
                    emit(
                        "provider.attempt.finished",
                        {
                            "request_id": request.request_id,
                            "attempt_id": active_attempt_id,
                            "status": "failed",
                            "request_sent": event.request_sent,
                            "usage_unknown": event.usage_unknown,
                            "finish_reason": event.finish_reason,
                            "response_status": event.response_status,
                            "incomplete_reason": event.incomplete_reason,
                            "timeout_layer": event.timeout_layer,
                            "timing": event.timing,
                        },
                    )
                    self._finish_provider_attempt(
                        active_attempt_id,
                        ProviderError(
                            event.error_kind or ProviderErrorKind.CONNECTION,
                            event.safe_message or "provider attempt failed",
                            request_sent=event.request_sent is True,
                            usage_unknown=event.usage_unknown is True,
                            details={
                                key: value
                                for key, value in {
                                    "finish_reason": event.finish_reason,
                                    "response_status": event.response_status,
                                    "incomplete_reason": event.incomplete_reason,
                                    "timeout_layer": event.timeout_layer,
                                    "timing": event.timing,
                                }.items()
                                if value is not None
                            },
                        ),
                        interrupted_text="".join(visible_text)
                        if event.error_kind == ProviderErrorKind.CANCELLED
                        and self._provider_request_control() in {"pause", "cancel"}
                        else None,
                    )
                    active_attempt_id = None
            elif event.type is ProviderEventType.USAGE and event.attempt_id is not None:
                if event.attempt_id != active_attempt_id or event.request_id != request.request_id:
                    raise TransportControlError("lease_lost")
                usage = event.usage
                if event.usage_conflict:
                    self._accounting.attempt_usages.pop(event.attempt_id, None)
                    usage = None
                elif not (
                    event.usage_final
                    and usage is not None
                    and usage.input_tokens_reported is True
                    and usage.output_tokens_reported is True
                    and usage.usage_consistent
                ):
                    usage = None
                else:
                    self._accounting.attempt_usages[event.attempt_id] = usage
                if (event.usage_conflict or usage is not None) and self.state_store is not None:
                    guard = self._lease_guard()
                    if guard is None:
                        raise TransportControlError("lease_lost")
                    try:
                        self.state_store.record_provider_usage(
                            event.attempt_id,
                            usage,
                            lease_guard=guard,
                            diagnostics=termination_details(
                                finish_reason=event.finish_reason,
                                response_status=event.response_status,
                                incomplete_reason=event.incomplete_reason,
                            ),
                        )
                    except LeaseLost:
                        raise TransportControlError("lease_lost") from None
            if self._provider_event_observer is not None:
                self._provider_event_observer(event)

        try:
            self._assert_ownership()
            try:
                response = self._provider_gateway.complete_request(
                    request,
                    control=self._provider_request_control,
                    on_event=observe,
                )
            except KeyboardInterrupt:
                if (
                    _interactive_pause.get()
                    and active_attempt_id is not None
                    and request.purpose is ProviderRequestPurpose.AGENT_STEP
                ):
                    self._assert_ownership()
                    # The signal can arrive inside the observer, before its start
                    # transaction or after its terminal receipt has committed.
                    if self.state_store is None or any(
                        a.attempt_id == active_attempt_id
                        and a.status is ProviderAttemptStatus.RUNNING
                        for a in self.list_attempts(request.request_id)
                    ):
                        self._finish_provider_attempt(
                            active_attempt_id,
                            TransportControlError("pause"),
                            interrupted_text="".join(visible_text),
                        )
                raise
            self._assert_ownership()
            emit(
                "provider.request.completed",
                {
                    "request_id": request.request_id,
                    "attempt_id": active_attempt_id,
                    "purpose": request.purpose.value,
                    "input_fingerprint": record.input_digest,
                    "usage": response.usage.model_dump(mode="json"),
                },
            )
            if policy.exploration_policy == "bounded_v1":
                emit(
                    "retrieval.request_sent",
                    {
                        "request_id": request.request_id,
                        "input_fingerprint": record.input_digest,
                        "basis": "response_received",
                        "attempt_id": active_attempt_id,
                    },
                )
            if self.state_store is None and active_attempt_id is not None:
                if response.usage.cost_status == "unknown":
                    self._accounting.unknown_usage_attempts += 1
                    self._accounting.cost_status = "unknown"
                else:
                    reservation = self._accounting.attempt_reservations.pop(active_attempt_id, 0.0)
                    self._accounting.reserved_cost_usd = max(
                        0.0, self._accounting.reserved_cost_usd - reservation
                    )
            if self.provider_binding.profile_id == "legacy":
                response = response.model_copy(update={"request_id": None})
            return response
        except ProviderError as exc:
            if (
                exc.details.get("timeout_layer") == "request"
                and policy.deadline_monotonic is not None
                and self._clock() >= policy.deadline_monotonic
            ):
                exc.details["timeout_layer"] = "task"
            if isinstance(exc, TransportControlError) and exc.action == "budget":
                assert budget_error is not None
                raise budget_error from None
            if not (isinstance(exc, TransportControlError) and exc.action == "lease_lost"):
                self._finish_provider_attempt(
                    active_attempt_id,
                    exc,
                    interrupted_text="".join(visible_text)
                    if isinstance(exc, TransportControlError) and exc.action in {"pause", "cancel"}
                    else None,
                )
                if active_attempt_id is not None:
                    emit(
                        "provider.attempt.finished",
                        {
                            "request_id": request.request_id,
                            "attempt_id": active_attempt_id,
                            "status": "failed",
                            "request_sent": exc.request_sent,
                            "usage_unknown": exc.usage_unknown,
                        },
                    )
            raise

    def commit_response(self, request_id: str, response: ModelResponse) -> ModelResponse:
        if self.state_store is None:
            return response
        guard = self._lease_guard()
        if guard is None:
            raise LeaseLost(request_id)
        self._assert_ownership()
        committed = self.state_store.commit_provider_response(
            request_id,
            response,
            lease_guard=guard,
        )
        if committed.response is None:
            raise RuntimeError("committed provider response is missing")
        self._release_succeeded_reservations(request_id)
        return committed.response

    def _finish_provider_attempt(
        self,
        attempt_id: str | None,
        error: ProviderError,
        *,
        interrupted_text: str | None = None,
    ) -> None:
        if attempt_id is None:
            return
        reservation = self._accounting.attempt_reservations.pop(attempt_id, 0.0)
        usage = self._accounting.attempt_usages.pop(attempt_id, None)
        may_have_usage = error.request_sent and (
            error.kind is not ProviderErrorKind.AUTHENTICATION
            or error.usage_unknown
            or error.partial_output
            or usage is not None
        )
        diagnostics = termination_details(**error.details)
        if self.state_store is not None and (guard := self._lease_guard()) is not None:
            status = (
                ProviderAttemptStatus.CANCELLED
                if error.kind is ProviderErrorKind.CANCELLED
                else ProviderAttemptStatus.FAILED
            )
            usage_status = (
                ProviderUsageStatus.REPORTED
                if usage is not None
                else ProviderUsageStatus.UNKNOWN
                if may_have_usage
                else ProviderUsageStatus.UNREPORTED
            )
            finished = self.state_store.finish_provider_attempt(
                attempt_id,
                ProviderAttemptOutcome(
                    status=status,
                    interrupted_text=interrupted_text,
                    error_kind=error.kind.value,
                    safe_message=error.safe_message,
                    usage_status=usage_status,
                    request_sent=error.request_sent,
                    usage=usage,
                    finish_reason=diagnostics.get("finish_reason"),
                    response_status=diagnostics.get("response_status"),
                    incomplete_reason=diagnostics.get("incomplete_reason"),
                    timeout_layer=diagnostics.get("timeout_layer"),
                ),
                lease_guard=guard,
            )
            reservation = max(reservation, finished.budget_reservation_usd)
        if usage is not None and attempt_id not in self._accounting.accounted_provider_attempt_ids:
            self._accounting.record_usage(usage)
            self._accounting.accounted_provider_attempt_ids.append(attempt_id)
        if may_have_usage and (usage is None or usage.cost_status == "unknown"):
            self._accounting.attempt_reservations[attempt_id] = reservation
            self._accounting.unknown_usage_attempts += 1
            self._accounting.cost_status = "unknown"
        else:
            self._accounting.reserved_cost_usd = max(
                0.0, self._accounting.reserved_cost_usd - reservation
            )
        if attempt_id not in self._accounting.accounted_provider_attempt_ids:
            self._accounting.accounted_provider_attempt_ids.append(attempt_id)

    def account_attempts(self, request_id: str, *, owning_execution_id: str | None = None) -> None:
        if self.state_store is None:
            return
        for attempt in self.state_store.list_provider_attempts(request_id):
            status = attempt.status
            if (
                status is ProviderAttemptStatus.RUNNING
                and owning_execution_id is not None
                and attempt.execution_id != owning_execution_id
            ):
                # The old writer lost its execution lock. A later retry or superseding
                # input will close the attempt row, which must not count its usage twice.
                status = ProviderAttemptStatus.INTERRUPTED
            if (
                status is not ProviderAttemptStatus.RUNNING
                and attempt.attempt_id not in self._accounting.accounted_provider_attempt_ids
            ):
                if self._accounting.provider_attempts <= len(
                    self._accounting.accounted_provider_attempt_ids
                ):
                    self._accounting.provider_attempts += 1
                if (
                    status
                    in {
                        ProviderAttemptStatus.FAILED,
                        ProviderAttemptStatus.CANCELLED,
                        ProviderAttemptStatus.INTERRUPTED,
                    }
                    and attempt.usage is not None
                ):
                    self._accounting.record_usage(attempt.usage)
                if (
                    status
                    in {
                        ProviderAttemptStatus.FAILED,
                        ProviderAttemptStatus.CANCELLED,
                        ProviderAttemptStatus.INTERRUPTED,
                    }
                    and attempt.request_sent is not False
                    and not attempt.rejected_credentials
                    and (attempt.usage is None or attempt.usage.cost_status == "unknown")
                ):
                    self._accounting.cost_status = "unknown"
                    # Response reconciliation can already have reserved this stale
                    # attempt before its terminal receipt is accounted below.
                    if attempt.attempt_id not in self._accounting.attempt_reservations:
                        self._accounting.unknown_usage_attempts += 1
                        self._accounting.reserved_cost_usd += attempt.budget_reservation_usd
                        self._accounting.attempt_reservations[attempt.attempt_id] = (
                            attempt.budget_reservation_usd
                        )
                self._accounting.accounted_provider_attempt_ids.append(attempt.attempt_id)

    def _release_succeeded_reservations(self, request_id: str) -> None:
        if self.state_store is None:
            return
        for attempt in self.state_store.list_provider_attempts(request_id):
            if attempt.rejected_credentials:
                continue
            usage_unknown = attempt.usage_status is ProviderUsageStatus.UNKNOWN or (
                attempt.status is ProviderAttemptStatus.SUCCEEDED
                and (attempt.usage is None or attempt.usage.cost_status == "unknown")
            )
            if usage_unknown:
                if (
                    attempt.attempt_id not in self._accounting.attempt_reservations
                    and attempt.attempt_id not in self._accounting.accounted_provider_attempt_ids
                ):
                    self._accounting.reserved_cost_usd += attempt.budget_reservation_usd
                    self._accounting.attempt_reservations[attempt.attempt_id] = (
                        attempt.budget_reservation_usd
                    )
                    self._accounting.unknown_usage_attempts += 1
                self._accounting.cost_status = "unknown"
                continue
            if attempt.status is not ProviderAttemptStatus.SUCCEEDED:
                continue
            reservation = self._accounting.attempt_reservations.pop(
                attempt.attempt_id, attempt.budget_reservation_usd
            )
            self._accounting.reserved_cost_usd = max(
                0.0, self._accounting.reserved_cost_usd - reservation
            )

    def reservation(self, request: ProviderRequest) -> float:
        pricing = self.provider_binding.pricing
        if pricing is None:
            return 0.0
        body = request.model_dump(mode="json", exclude={"request_id"})
        body["max_output_tokens"] = (
            request.max_output_tokens or self.provider_binding.generation.max_output_tokens
        )
        encoded = EncodedRequest(path="/budget-reservation", body=body)
        return UsageNormalizer.reserve(encoded, body["max_output_tokens"], pricing)

    def _layered_token_reservation(
        self, policy: ModelCallPolicy, request: ProviderRequest, emit: ModelCallEvents
    ) -> tuple[int, int]:
        if policy.context_budget_policy == "separated_v2":
            input_tokens = projection_units(request, version="request_projection_v3")[0]
        elif policy.context_budget_policy == "harness_window_v2":
            input_tokens = projection_units(request)[0]
        else:
            input_tokens = ContextEngine.estimate_messages(list(request.messages))
            input_tokens += ContextEngine.estimate_tools(list(request.tools))
        output_tokens = (
            request.max_output_tokens or self.provider_binding.generation.max_output_tokens
        )
        pending_input = 0
        pending_output = 0
        if self.state_store is not None:
            for prior in self.state_store.list_task_provider_attempts(policy.task_id):
                if prior.status is ProviderAttemptStatus.RUNNING:
                    pending_input += prior.input_reservation_tokens or 0
                    pending_output += prior.output_reservation_tokens or 0
                elif (
                    prior.usage_status is ProviderUsageStatus.UNKNOWN
                    and not prior.rejected_credentials
                    and (prior.request_sent is not False)
                    and any(
                        limit is not None
                        for limit in (
                            policy.budget.max_cost_usd,
                            policy.budget.max_input_tokens,
                            policy.budget.max_output_tokens,
                        )
                    )
                    and (
                        self._provider_name != "fake"
                        or (
                            prior.usage is not None
                            and (
                                prior.usage.input_tokens_reported is False
                                or prior.usage.output_tokens_reported is False
                            )
                        )
                    )
                ):
                    raise ProviderError(
                        ProviderErrorKind.BUDGET_EXCEEDED,
                        "provider usage is unknown; automatic continuation is paused",
                    )
        if (
            policy.budget.max_input_tokens is not None
            and self._accounting.input_tokens + pending_input + input_tokens
            > policy.budget.max_input_tokens
        ):
            raise ProviderError(
                ProviderErrorKind.BUDGET_EXCEEDED,
                f"input token reservation exceeds task budget ({policy.budget.max_input_tokens})",
            )
        if (
            policy.budget.max_output_tokens is not None
            and self._accounting.output_tokens + pending_output + output_tokens
            > policy.budget.max_output_tokens
        ):
            raise ProviderError(
                ProviderErrorKind.BUDGET_EXCEEDED,
                f"output token reservation exceeds task budget ({policy.budget.max_output_tokens})",
            )
        emit(
            "provider.token_reservation",
            {
                "request_id": request.request_id,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "pending_input_tokens": pending_input,
                "pending_output_tokens": pending_output,
                "cumulative": {
                    name: {
                        "enabled": limit is not None,
                        "limit": limit,
                        "accounted": accounted,
                        "pending": pending,
                        "remaining": None if limit is None else limit - accounted - pending,
                    }
                    for name, limit, accounted, pending in (
                        (
                            "input",
                            policy.budget.max_input_tokens,
                            self._accounting.input_tokens,
                            pending_input,
                        ),
                        (
                            "output",
                            policy.budget.max_output_tokens,
                            self._accounting.output_tokens,
                            pending_output,
                        ),
                        (
                            "cost",
                            policy.budget.max_cost_usd,
                            self._accounting.cost_usd,
                            self._accounting.reserved_cost_usd,
                        ),
                    )
                },
                "generation_cap_source": "remaining_task_budget"
                if output_tokens
                < (
                    policy.harness_compaction_max_output_tokens
                    if request.purpose is ProviderRequestPurpose.EPOCH_COMPRESSION
                    and policy.harness_compaction_max_output_tokens is not None
                    else self.provider_binding.generation.max_output_tokens
                )
                else "configured",
                "purpose": request.purpose.value,
            },
        )
        return input_tokens, output_tokens

    def request_exists(self, request_id: str) -> bool:
        if self.state_store is None:
            return False
        try:
            self.state_store.get_provider_request(request_id)
        except KeyError:
            return False
        return True

    @staticmethod
    def request_id(
        task_id: str,
        *,
        purpose: ProviderRequestPurpose,
        step_index: int,
        epoch_generation: int,
        input_revision: int,
    ) -> str:
        identity = "\0".join(
            (
                task_id,
                purpose.value,
                str(step_index),
                str(epoch_generation),
                str(input_revision),
            )
        )
        return f"provider-request-{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"

    def final_output_reserve(self, policy: ModelCallPolicy) -> int:
        return min(
            8192,
            self.provider_binding.generation.max_output_tokens,
            policy.budget.max_output_tokens or self.provider_binding.generation.max_output_tokens,
        )

    def ordinary_output_limit(self, policy: ModelCallPolicy) -> int | None:
        if policy.context_budget_policy == "harness_window_v2":
            if (
                policy.exploration_policy == "bounded_v1"
                and policy.budget.max_output_tokens is not None
            ):
                if policy.finalization_pending:
                    return min(self.generation_limit(policy), self.final_output_reserve(policy))
                return self.generation_limit(
                    policy, reserved_output=self.final_output_reserve(policy)
                )
            return self.generation_limit(policy)
        assert policy.budget.max_output_tokens is not None
        if policy.context_budget_policy == "separated_v2":
            if policy.finalization_pending:
                return min(
                    self.final_output_reserve(policy),
                    max(1, policy.budget.max_output_tokens - self._accounting.output_tokens),
                )
            return self.provider_binding.generation.max_output_tokens
        remaining = policy.budget.max_output_tokens - self._accounting.output_tokens
        if policy.exploration_policy == "bounded_v1":
            if policy.finalization_pending:
                remaining = min(remaining, self.final_output_reserve(policy))
            else:
                remaining -= self.final_output_reserve(policy)
        if policy.compression_policy == "harness_v1":
            return min(self.provider_binding.generation.max_output_tokens, max(1, remaining))
        return min(
            self.provider_binding.generation.max_output_tokens,
            max(1, remaining),
            policy.budget.single_window_tokens
            - policy.budget.max_context_tokens
            - context_safety_units(self.provider_binding),
        )

    def generation_limit(
        self,
        policy: ModelCallPolicy,
        configured: int | None = None,
        *,
        reserved_output: int = 0,
    ) -> int:
        """Resolve G before freezing; reservation still checks every actual attempt."""
        cap = (
            configured
            if configured is not None
            else self.provider_binding.generation.max_output_tokens
        )
        if (
            not 0
            < cap
            <= min(
                self.provider_binding.generation.max_output_tokens,
                self.provider_binding.capabilities.max_output_tokens,
            )
        ):
            raise ProviderError(ProviderErrorKind.CAPABILITY, "invalid generation allowance")
        limit = policy.budget.max_output_tokens
        if limit is not None:
            pending = sum(
                a.output_reservation_tokens or 0
                for a in (
                    self.state_store.list_task_provider_attempts(policy.task_id)
                    if self.state_store is not None
                    else ()
                )
                if a.status is ProviderAttemptStatus.RUNNING
            )
            remaining = limit - self._accounting.output_tokens - pending - reserved_output
            if remaining <= 0:
                raise ProviderError(
                    ProviderErrorKind.BUDGET_EXCEEDED, "output token budget exhausted"
                )
            cap = min(cap, remaining)
        return cap


class ProviderBindingStore(Protocol):
    def update_task(
        self, task: Task, *, expected_version: int, lease_guard: LeaseGuard | None = None
    ) -> Task: ...


def adapt_provider(
    provider: ModelProvider | ProviderGatewayPort,
) -> ProviderGatewayPort:
    nested = getattr(provider, "gateway", None)
    if callable(getattr(nested, "complete_request", None)):
        return cast(ProviderGatewayPort, nested)
    if callable(getattr(provider, "complete_request", None)):
        return cast(ProviderGatewayPort, provider)
    return LegacyProviderAdapter(
        cast(ModelProvider, provider),
        validate_tool_names=False,
        check_control_after_complete=False,
    )


def binding_for_provider(
    provider: ModelProvider | ProviderGatewayPort,
    gateway: ProviderGatewayPort,
) -> ProviderBinding:
    for candidate in (gateway, provider):
        binding = getattr(candidate, "binding", None)
        if isinstance(binding, ProviderBinding):
            return binding
    return ProviderBinding(
        profile_id="legacy",
        protocol=ProviderProtocol.CHAT_COMPLETIONS,
        dialect=ChatDialect.STANDARD,
        model="legacy",
        base_url="https://legacy-provider.invalid",
        auth=ProviderAuth.NONE,
        capabilities=ProviderCapabilities(
            tools=True,
            multiple_tool_calls=True,
            streaming=False,
            context_window_tokens=1_000_000,
            max_output_tokens=100_000,
            usage_supported=True,
            cache_usage_supported=True,
        ),
        generation=ProviderGeneration(max_output_tokens=100_000),
        transport=ProviderTransportConfig(streaming=False, max_retries=0),
    )


def display_name_for_provider(provider: object) -> str:
    name = getattr(provider, "name", None)
    return name if isinstance(name, str) and name else "provider-gateway"


def bind_or_validate_provider(
    task: Task,
    binding: ProviderBinding,
    store: ProviderBindingStore | None,
    lease_guard: LeaseGuard | None,
) -> Task:
    current = task.execution.provider
    if current is not None:
        if current.fingerprint != binding.fingerprint:
            raise ProviderError(
                ProviderErrorKind.CONFIGURATION,
                "runtime provider does not match the task provider binding",
            )
        if (
            current.profile_id != "legacy"
            and current.pricing is None
            and task.budget.max_cost_usd is not None
        ):
            raise ProviderError(
                ProviderErrorKind.PRICING_REQUIRED,
                "provider pricing is required when a task has a dollar budget",
            )
        return task
    if (
        binding.profile_id != "legacy"
        and binding.pricing is None
        and task.budget.max_cost_usd is not None
    ):
        raise ProviderError(
            ProviderErrorKind.PRICING_REQUIRED,
            "provider pricing is required when a task has a dollar budget",
        )
    bound = task.model_copy(
        update={"execution": task.execution.model_copy(update={"provider": binding})}
    )
    if store is None:
        return bound
    updated = store.update_task(
        bound,
        expected_version=task.version,
        lease_guard=lease_guard,
    )
    return updated
