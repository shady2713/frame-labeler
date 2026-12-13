"""Process-wide per-endpoint async concurrency limiter shared across all traffic classes."""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from threading import RLock
from typing import Any


class TrafficClass(str, Enum):
    """Traffic classes sharing each model endpoint's max_concurrency budget."""

    MAIN_TASK = "MAIN_TASK"
    PLAYGROUND = "PLAYGROUND"
    SAMPLE_TEST = "SAMPLE_TEST"
    CONNECTIVITY_TEST = "CONNECTIVITY_TEST"


_ALL_TRAFFIC_CLASSES: tuple[TrafficClass, ...] = (
    TrafficClass.MAIN_TASK,
    TrafficClass.PLAYGROUND,
    TrafficClass.SAMPLE_TEST,
    TrafficClass.CONNECTIVITY_TEST,
)

_NON_MAIN_CLASSES: frozenset[TrafficClass] = frozenset(
    {
        TrafficClass.PLAYGROUND,
        TrafficClass.SAMPLE_TEST,
        TrafficClass.CONNECTIVITY_TEST,
    }
)


def coerce_traffic_class(category: str | TrafficClass) -> TrafficClass:
    """Validate and normalize a traffic class string or enum member."""
    if isinstance(category, TrafficClass):
        return category
    if isinstance(category, str):
        try:
            return TrafficClass(category)
        except ValueError as exc:
            raise ValueError(f"Unsupported traffic class: {category!r}") from exc
    raise TypeError(f"Expected str or TrafficClass, got {type(category).__name__}")


def _validate_max_concurrency(max_concurrency: Any) -> int:
    if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int):
        raise ValueError("max_concurrency must be an integer >= 1")
    if max_concurrency < 1:
        raise ValueError("max_concurrency must be >= 1")
    return max_concurrency


def _validate_endpoint_id(endpoint_id: Any) -> str:
    if not isinstance(endpoint_id, str) or not endpoint_id:
        raise ValueError("endpoint_id must be non-empty")
    return endpoint_id


def _validate_limit_version(version: Any) -> int | None:
    if version is None:
        return None
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError("version must be an integer >= 0")
    if version < 0:
        raise ValueError("version must be >= 0")
    return version


def compute_interactive_cap(max_concurrency: int) -> int:
    """Compute max concurrent non-main slots when MAIN_TASK is active.

    For max_concurrency >= 2: max(1, floor(max_concurrency * 0.25)), always leaving at least
    max_concurrency - interactive_cap >= 1 reserved slots for MAIN_TASK.
    For max_concurrency == 1: 1 (with strict priority queueing for MAIN_TASK).
    """
    validated = _validate_max_concurrency(max_concurrency)
    if validated == 1:
        return 1
    return max(1, math.floor(validated * 0.25))


@dataclass(frozen=True)
class EndpointLimiterSnapshot:
    """Point-in-time observability snapshot for one endpoint limiter."""

    endpoint_id: str
    max_concurrency: int
    in_flight_total: int
    in_flight_by_class: dict[TrafficClass, int]
    queued_total: int
    queued_by_class: dict[TrafficClass, int]
    main_task_active: bool
    interactive_cap: int | None
    peak_in_flight: int


@dataclass
class _Waiter:
    category: TrafficClass
    future: asyncio.Future[None]
    granted: bool = False
    cancelled: bool = False
    released: bool = False


def _waiter_is_alive(waiter: _Waiter) -> bool:
    if waiter.cancelled or waiter.future.done():
        return False
    try:
        return not waiter.future.get_loop().is_closed()
    except RuntimeError:
        return False


@dataclass
class _EndpointState:
    endpoint_id: str
    max_concurrency: int = 1
    explicit_limit: bool = False
    limit_version: int | None = None
    in_flight_total: int = 0
    in_flight_by_class: dict[TrafficClass, int] = field(
        default_factory=lambda: {cls: 0 for cls in _ALL_TRAFFIC_CLASSES}
    )
    peak_in_flight: int = 0
    manual_main_task_active: bool = False
    manual_main_task_owners: set[str] = field(default_factory=set)
    main_waiters: deque[_Waiter] = field(default_factory=deque)
    other_waiters: deque[_Waiter] = field(default_factory=deque)

    def non_main_in_flight(self) -> int:
        return sum(self.in_flight_by_class[cls] for cls in _NON_MAIN_CLASSES)

    def queued_by_class(self) -> dict[TrafficClass, int]:
        counts: dict[TrafficClass, int] = {cls: 0 for cls in _ALL_TRAFFIC_CLASSES}
        for waiter in self.main_waiters:
            if _waiter_is_alive(waiter):
                counts[waiter.category] += 1
        for waiter in self.other_waiters:
            if _waiter_is_alive(waiter):
                counts[waiter.category] += 1
        return counts

    def has_active_main_waiters(self) -> bool:
        for waiter in self.main_waiters:
            if _waiter_is_alive(waiter):
                return True
        return False


def _resolve_waiter_future(waiter: _Waiter) -> bool:
    """Resolve a waiter's Future safely from either its owning loop or another thread.

    Returns True when the future was resolved or scheduled on a live loop, and False when
    the waiter is already cancelled/done or its owning event loop is closed.
    """
    future = waiter.future
    if waiter.cancelled or future.done():
        return False
    try:
        target_loop = future.get_loop()
    except RuntimeError:
        return False
    if target_loop.is_closed():
        return False

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if running_loop is target_loop:
        try:
            if future.done():
                return False
            future.set_result(None)
            return True
        except (asyncio.InvalidStateError, RuntimeError):
            return False

    def _set_if_pending(fut: asyncio.Future[None] = future) -> None:
        if not fut.done():
            fut.set_result(None)

    try:
        target_loop.call_soon_threadsafe(_set_if_pending)
        return True
    except RuntimeError:
        return False


class EndpointLimiterPool:
    """Process-wide per-endpoint concurrency limiter for all 4 traffic classes.

    Hard invariants:
    - At any instant, total in-flight requests to ``endpoint_id`` across MAIN_TASK,
      PLAYGROUND, SAMPLE_TEST, and CONNECTIVITY_TEST never exceed ``max_concurrency``
      (respecting dynamic limit updates).
    - When MAIN_TASK is active (explicitly marked via ``set_main_task_active`` or
      automatically inferred from active MAIN_TASK holders/waiters), non-MAIN_TASK
      concurrency is capped to ``max(1, floor(max_concurrency * 0.25))`` when
      ``max_concurrency >= 2``, preserving a guaranteed slot floor for MAIN_TASK.
    - Queued MAIN_TASK requests always take priority over queued non-MAIN_TASK
      requests, preventing MAIN_TASK starvation even when ``max_concurrency == 1``.
    """

    def __init__(self) -> None:
        self._lock = RLock()
        self._endpoints: dict[str, _EndpointState] = {}
        self._global_main_task_active: bool = False
        self._global_main_task_owners: set[str] = set()

    def _is_global_main_active(self) -> bool:
        return self._global_main_task_active or bool(self._global_main_task_owners)

    def _get_or_create_state(
        self,
        endpoint_id: str,
        max_concurrency: int | None = None,
        *,
        authoritative: bool = False,
    ) -> _EndpointState:
        state = self._endpoints.get(endpoint_id)
        if state is None:
            initial_limit = 1 if max_concurrency is None else max_concurrency
            state = _EndpointState(
                endpoint_id=endpoint_id,
                max_concurrency=initial_limit,
                explicit_limit=authoritative and max_concurrency is not None,
            )
            self._endpoints[endpoint_id] = state
        elif max_concurrency is not None:
            if authoritative:
                state.max_concurrency = max_concurrency
                state.explicit_limit = True
            elif not state.explicit_limit:
                state.max_concurrency = max_concurrency
        return state

    def _is_state_main_active(self, state: _EndpointState) -> bool:
        return (
            self._is_global_main_active()
            or state.manual_main_task_active
            or bool(state.manual_main_task_owners)
            or state.in_flight_by_class[TrafficClass.MAIN_TASK] > 0
            or state.has_active_main_waiters()
        )

    def _can_grant_now(
        self, state: _EndpointState, category: TrafficClass, *, allow_bypass_queue: bool
    ) -> bool:
        if state.in_flight_total >= state.max_concurrency:
            return False

        if category is TrafficClass.MAIN_TASK:
            if allow_bypass_queue and state.has_active_main_waiters():
                return False
            return True

        # Non-MAIN_TASK must never overtake waiting MAIN_TASK requests.
        if state.has_active_main_waiters():
            return False

        if allow_bypass_queue:
            for waiter in state.other_waiters:
                if _waiter_is_alive(waiter):
                    return False

        if self._is_state_main_active(state) and state.max_concurrency >= 2:
            cap = compute_interactive_cap(state.max_concurrency)
            if state.non_main_in_flight() >= cap:
                return False

        return True

    def _record_acquire(self, state: _EndpointState, category: TrafficClass) -> None:
        state.in_flight_total += 1
        state.in_flight_by_class[category] += 1
        if state.in_flight_total > state.peak_in_flight:
            state.peak_in_flight = state.in_flight_total

    def _prune_waiters(self, queue: deque[_Waiter]) -> None:
        while queue and not _waiter_is_alive(queue[0]):
            queue.popleft()

    def _dispatch_waiters_locked(self, state: _EndpointState) -> list[_Waiter]:
        """Grant available slots to queued waiters; returns newly granted waiters to wake."""
        granted: list[_Waiter] = []

        # 1. Always serve queued MAIN_TASK requests first while capacity allows.
        while state.in_flight_total < state.max_concurrency:
            self._prune_waiters(state.main_waiters)
            if not state.main_waiters:
                break
            waiter = state.main_waiters.popleft()
            waiter.granted = True
            self._record_acquire(state, waiter.category)
            granted.append(waiter)

        # 2. Serve queued non-MAIN_TASK requests in FIFO order within interactive cap.
        while state.in_flight_total < state.max_concurrency:
            self._prune_waiters(state.main_waiters)
            if state.main_waiters:
                break
            self._prune_waiters(state.other_waiters)
            if not state.other_waiters:
                break
            if self._is_state_main_active(state) and state.max_concurrency >= 2:
                cap = compute_interactive_cap(state.max_concurrency)
                if state.non_main_in_flight() >= cap:
                    break
            waiter = state.other_waiters.popleft()
            waiter.granted = True
            self._record_acquire(state, waiter.category)
            granted.append(waiter)

        return granted

    def _wake_waiters(self, initial: list[tuple[_EndpointState, _Waiter]]) -> None:
        """Resolve newly granted waiters, releasing slots immediately if a waiter's loop closed."""
        pending: deque[tuple[_EndpointState, _Waiter]] = deque(initial)
        while pending:
            state, waiter = pending.popleft()
            if _resolve_waiter_future(waiter):
                continue
            with self._lock:
                if not waiter.granted or waiter.released:
                    continue
                waiter.released = True
                state.in_flight_total = max(0, state.in_flight_total - 1)
                state.in_flight_by_class[waiter.category] = max(
                    0, state.in_flight_by_class[waiter.category] - 1
                )
                more = self._dispatch_waiters_locked(state)
            for next_waiter in more:
                pending.append((state, next_waiter))

    def _release_slot(self, state: _EndpointState, category: TrafficClass) -> None:
        with self._lock:
            state.in_flight_total = max(0, state.in_flight_total - 1)
            state.in_flight_by_class[category] = max(0, state.in_flight_by_class[category] - 1)
            to_wake = [(state, w) for w in self._dispatch_waiters_locked(state)]
        if to_wake:
            self._wake_waiters(to_wake)

    def _remove_waiter_locked(self, state: _EndpointState, target: _Waiter) -> None:
        queue = (
            state.main_waiters
            if target.category is TrafficClass.MAIN_TASK
            else state.other_waiters
        )
        try:
            queue.remove(target)
        except ValueError:
            pass

    def set_main_task_active(
        self,
        active: bool,
        endpoint_id: str | None = None,
        *,
        owner: str | None = None,
    ) -> None:
        """Explicitly signal whether a main task is active globally or on one endpoint.

        When ``owner`` is supplied, active state is tracked per owner token so overlapping
        owners cannot clobber each other. Callers omitting ``owner`` keep full legacy
        boolean behavior.
        """
        if owner is not None and (not isinstance(owner, str) or not owner):
            raise ValueError("owner must be a non-empty string")
        active_flag = bool(active)
        to_wake: list[tuple[_EndpointState, _Waiter]] = []
        with self._lock:
            if endpoint_id is None:
                if owner is None:
                    self._global_main_task_active = active_flag
                elif active_flag:
                    self._global_main_task_owners.add(owner)
                else:
                    self._global_main_task_owners.discard(owner)
                for state in self._endpoints.values():
                    for waiter in self._dispatch_waiters_locked(state):
                        to_wake.append((state, waiter))
            else:
                validated_eid = _validate_endpoint_id(endpoint_id)
                if active_flag:
                    state = self._get_or_create_state(validated_eid)
                    if owner is None:
                        state.manual_main_task_active = True
                    else:
                        state.manual_main_task_owners.add(owner)
                else:
                    state = self._endpoints.get(validated_eid)
                    if state is not None:
                        if owner is None:
                            state.manual_main_task_active = False
                        else:
                            state.manual_main_task_owners.discard(owner)
                if state is not None:
                    for waiter in self._dispatch_waiters_locked(state):
                        to_wake.append((state, waiter))
        if to_wake:
            self._wake_waiters(to_wake)

    def set_limit(
        self,
        endpoint_id: str,
        max_concurrency: int,
        *,
        version: int | None = None,
    ) -> None:
        """Authoritatively update an endpoint's max_concurrency and wake eligible waiters.

        When ``version`` is provided, stale updates with ``version < state.limit_version``
        are ignored under ``self._lock`` so late cold-start initialization cannot clobber
        a newer persisted endpoint limit.
        """
        validated_eid = _validate_endpoint_id(endpoint_id)
        validated_limit = _validate_max_concurrency(max_concurrency)
        validated_version = _validate_limit_version(version)
        with self._lock:
            existing = self._endpoints.get(validated_eid)
            if (
                existing is not None
                and validated_version is not None
                and existing.limit_version is not None
                and validated_version < existing.limit_version
            ):
                return
            state = self._get_or_create_state(
                validated_eid, max_concurrency=validated_limit, authoritative=True
            )
            if validated_version is not None:
                state.limit_version = validated_version
            to_wake = [(state, w) for w in self._dispatch_waiters_locked(state)]
        if to_wake:
            self._wake_waiters(to_wake)

    def is_main_task_active(self, endpoint_id: str | None = None) -> bool:
        """Return whether MAIN_TASK is active globally or on the specified endpoint."""
        with self._lock:
            if endpoint_id is None:
                if self._is_global_main_active():
                    return True
                return any(
                    self._is_state_main_active(state) for state in self._endpoints.values()
                )
            state = self._endpoints.get(endpoint_id)
            if state is None:
                return self._is_global_main_active()
            return self._is_state_main_active(state)

    def snapshot(self, endpoint_id: str) -> EndpointLimiterSnapshot:
        """Return current in-flight counts, queue depth, and active cap for an endpoint."""
        with self._lock:
            state = self._endpoints.get(endpoint_id)
            if state is None:
                main_active = self._is_global_main_active()
                return EndpointLimiterSnapshot(
                    endpoint_id=endpoint_id,
                    max_concurrency=0,
                    in_flight_total=0,
                    in_flight_by_class={cls: 0 for cls in _ALL_TRAFFIC_CLASSES},
                    queued_total=0,
                    queued_by_class={cls: 0 for cls in _ALL_TRAFFIC_CLASSES},
                    main_task_active=main_active,
                    interactive_cap=None,
                    peak_in_flight=0,
                )
            main_active = self._is_state_main_active(state)
            queued_by_class = state.queued_by_class()
            cap = (
                compute_interactive_cap(state.max_concurrency)
                if main_active and state.max_concurrency >= 2
                else None
            )
            return EndpointLimiterSnapshot(
                endpoint_id=endpoint_id,
                max_concurrency=state.max_concurrency,
                in_flight_total=state.in_flight_total,
                in_flight_by_class=dict(state.in_flight_by_class),
                queued_total=sum(queued_by_class.values()),
                queued_by_class=queued_by_class,
                main_task_active=main_active,
                interactive_cap=cap,
                peak_in_flight=state.peak_in_flight,
            )

    def all_snapshots(self) -> dict[str, EndpointLimiterSnapshot]:
        """Return snapshots for all endpoints tracked by this pool."""
        with self._lock:
            endpoint_ids = list(self._endpoints.keys())
        return {eid: self.snapshot(eid) for eid in endpoint_ids}

    @asynccontextmanager
    async def acquire(
        self,
        endpoint_id: str,
        max_concurrency: int,
        category: str | TrafficClass,
    ) -> AsyncIterator[None]:
        """Acquire one concurrency slot for ``endpoint_id`` under the shared limit."""
        validated_eid = _validate_endpoint_id(endpoint_id)
        validated_limit = _validate_max_concurrency(max_concurrency)
        traffic_class = coerce_traffic_class(category)

        waiter: _Waiter | None = None
        to_wake: list[tuple[_EndpointState, _Waiter]] = []
        with self._lock:
            state = self._get_or_create_state(
                validated_eid, max_concurrency=validated_limit, authoritative=False
            )
            # If max_concurrency increased since previous calls, wake eligible queued waiters
            # first so FIFO/priority ordering is preserved before admitting this newcomer.
            for woken in self._dispatch_waiters_locked(state):
                to_wake.append((state, woken))
            if self._can_grant_now(state, traffic_class, allow_bypass_queue=True):
                self._record_acquire(state, traffic_class)
            else:
                loop = asyncio.get_running_loop()
                waiter = _Waiter(category=traffic_class, future=loop.create_future())
                if traffic_class is TrafficClass.MAIN_TASK:
                    state.main_waiters.append(waiter)
                else:
                    state.other_waiters.append(waiter)

        if waiter is None:
            try:
                if to_wake:
                    self._wake_waiters(to_wake)
                yield
            finally:
                self._release_slot(state, traffic_class)
            return

        if to_wake:
            self._wake_waiters(to_wake)

        try:
            await waiter.future
        except BaseException:
            release_needed = False
            wake_after_cancel: list[tuple[_EndpointState, _Waiter]] = []
            with self._lock:
                if waiter.granted:
                    if not waiter.released:
                        waiter.released = True
                        release_needed = True
                else:
                    waiter.cancelled = True
                    self._remove_waiter_locked(state, waiter)
                    wake_after_cancel = [
                        (state, w) for w in self._dispatch_waiters_locked(state)
                    ]
            if release_needed:
                self._release_slot(state, traffic_class)
            elif wake_after_cancel:
                self._wake_waiters(wake_after_cancel)
            raise

        try:
            yield
        finally:
            should_release = False
            with self._lock:
                if not waiter.released:
                    waiter.released = True
                    should_release = True
            if should_release:
                self._release_slot(state, traffic_class)
