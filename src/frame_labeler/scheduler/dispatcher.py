"""All-path CAS batch lease dispatcher with view affinity and health-epoch cooldowns."""

from __future__ import annotations

import json
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from threading import RLock
from typing import Any

from frame_labeler.config import utc_now
from frame_labeler.db.connection import Database
from frame_labeler.db.repositories import recompute_frame_aggregates
from frame_labeler.inference.guardrails import EvaluatedDetection, ViewJudgment


class _StaleLeaseRollback(Exception):
    """Internal control-flow signal causing Database.write_tx() to execute ROLLBACK."""


@dataclass(frozen=True)
class BatchLease:
    batch_id: int
    task_id: str
    frame_id: int
    tile_index: int
    batch_index: int
    target_ids: tuple[str, ...]
    result_revision: int
    lease_version: int
    attempt_id: str
    endpoint_id: str
    endpoint_config_ver: int
    health_epoch: int
    is_half_open_probe: bool = False


@dataclass(frozen=True)
class LeaseCommitResult:
    applied: bool
    new_status: str | None = None
    reclaimed_other_count: int = 0
    triggered_cooldown: bool = False


@dataclass
class EndpointHealthState:
    endpoint_id: str
    health_epoch: int = 1
    consecutive_failures: int = 0
    cooldown_until: float | None = None
    half_open_in_flight: bool = False
    config_mismatch: bool = False
    config_mismatch_task_id: str | None = None
    last_error: str | None = None
    in_flight_attempts: set[str] = field(default_factory=set)
    succeeded_count: int = 0
    failed_count: int = 0
    total_latency_ms: int = 0
    completed_timestamps: deque[float] = field(default_factory=deque)
    owned_views: set[tuple[int, int]] = field(default_factory=set)

    @property
    def in_flight(self) -> int:
        return len(self.in_flight_attempts)


class BatchDispatcher:
    """Transactional CAS lease manager for frame_batches across multiple endpoints."""

    def __init__(
        self,
        database: Database,
        *,
        default_cooldown_sec: float = 60.0,
        consecutive_failure_threshold: int = 3,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.database = database
        self.default_cooldown_sec = float(default_cooldown_sec)
        self.consecutive_failure_threshold = max(1, int(consecutive_failure_threshold))
        self._monotonic = monotonic_fn
        self._lock = RLock()
        self._health: dict[str, EndpointHealthState] = {}

    def get_health_state(self, endpoint_id: str) -> EndpointHealthState:
        with self._lock:
            state = self._health.get(endpoint_id)
            if state is None:
                state = EndpointHealthState(endpoint_id=endpoint_id)
                self._health[endpoint_id] = state
            return state

    def reset_endpoint_health(self, endpoint_ids: Sequence[str]) -> None:
        """Clear cooldowns and advance health_epoch so stale errors cannot pollute new state."""
        with self._lock:
            for endpoint_id in endpoint_ids:
                state = self.get_health_state(endpoint_id)
                state.health_epoch += 1
                state.consecutive_failures = 0
                state.cooldown_until = None
                state.half_open_in_flight = False
                state.config_mismatch = False
                state.config_mismatch_task_id = None
                state.last_error = None
                state.owned_views.clear()

    def clear_config_mismatch(self, endpoint_ids: Sequence[str]) -> None:
        """Clear task-scoped config mismatch flags before starting/resuming a task."""
        with self._lock:
            for endpoint_id in endpoint_ids:
                state = self.get_health_state(endpoint_id)
                if state.config_mismatch:
                    state.config_mismatch = False
                    state.config_mismatch_task_id = None
                    if state.last_error and "配置" in state.last_error:
                        state.last_error = None

    def clear_task_affinity(self, endpoint_ids: Sequence[str]) -> None:
        with self._lock:
            for endpoint_id in endpoint_ids:
                state = self._health.get(endpoint_id)
                if state is not None:
                    state.owned_views.clear()

    def is_endpoint_in_cooldown(self, endpoint_id: str) -> bool:
        with self._lock:
            state = self.get_health_state(endpoint_id)
            if state.cooldown_until is None:
                return False
            return self._monotonic() < state.cooldown_until

    def can_dispatch_to_endpoint(
        self, endpoint_id: str, *, task_id: str | None = None
    ) -> tuple[bool, int, bool]:
        """Check availability; return (allowed, health_epoch, is_half_open_probe)."""
        with self._lock:
            state = self.get_health_state(endpoint_id)
            if state.config_mismatch and (
                task_id is None or state.config_mismatch_task_id in (None, task_id)
            ):
                return False, state.health_epoch, False
            now = self._monotonic()
            if state.cooldown_until is not None:
                if now < state.cooldown_until:
                    return False, state.health_epoch, False
                if state.half_open_in_flight:
                    return False, state.health_epoch, False
                # Cooldown expired: reserve the single half-open probe slot; health_epoch
                # advances only once a real PENDING batch lease is actually acquired.
                state.half_open_in_flight = True
                return True, state.health_epoch, True
            return True, state.health_epoch, False

    def any_endpoint_available(
        self, endpoint_ids: Sequence[str], *, task_id: str | None = None
    ) -> bool:
        now = self._monotonic()
        with self._lock:
            for endpoint_id in endpoint_ids:
                state = self.get_health_state(endpoint_id)
                if state.config_mismatch and (
                    task_id is None or state.config_mismatch_task_id in (None, task_id)
                ):
                    continue
                if state.cooldown_until is None or now >= state.cooldown_until:
                    return True
            return False

    def _prune_rate_window(self, state: EndpointHealthState, now: float) -> None:
        cutoff = now - 60.0
        while state.completed_timestamps and state.completed_timestamps[0] < cutoff:
            state.completed_timestamps.popleft()

    def get_endpoint_metrics(
        self, endpoint_ids: Sequence[str], *, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        now = self._monotonic()
        result: list[dict[str, Any]] = []
        with self._lock:
            for endpoint_id in endpoint_ids:
                state = self.get_health_state(endpoint_id)
                self._prune_rate_window(state, now)
                remaining = (
                    max(0.0, state.cooldown_until - now)
                    if state.cooldown_until is not None and now < state.cooldown_until
                    else 0.0
                )
                is_mismatch = state.config_mismatch and (
                    task_id is None or state.config_mismatch_task_id in (None, task_id)
                )
                status = "HEALTHY"
                if is_mismatch:
                    status = "CONFIG_MISMATCH"
                elif remaining > 0.0:
                    status = "COOLDOWN"
                elif state.half_open_in_flight:
                    status = "HALF_OPEN"
                avg_latency = (
                    round(state.total_latency_ms / state.succeeded_count, 1)
                    if state.succeeded_count > 0
                    else None
                )
                result.append(
                    {
                        "endpoint_id": endpoint_id,
                        "status": status,
                        "config_mismatch": is_mismatch,
                        "health_epoch": state.health_epoch,
                        "consecutive_failures": state.consecutive_failures,
                        "cooldown_remaining_sec": round(remaining, 2),
                        "in_flight": state.in_flight,
                        "succeeded_count": state.succeeded_count,
                        "failed_count": state.failed_count,
                        "batches_per_min": len(state.completed_timestamps),
                        "avg_latency_ms": avg_latency,
                        "last_error": state.last_error,
                    }
                )
        return result

    def _release_probe_if_unleased(
        self, endpoint_id: str, health_epoch: int, is_probe: bool
    ) -> None:
        if not is_probe:
            return
        with self._lock:
            state = self.get_health_state(endpoint_id)
            if state.health_epoch == health_epoch:
                state.half_open_in_flight = False

    def _rollback_unregistered_lease(
        self,
        *,
        batch_id: int,
        lease_version: int,
        attempt_id: str,
    ) -> bool:
        """CAS-rollback an unregistered RUNNING lease back to PENDING without reclaim_count."""
        now = utc_now()
        with self.database.write_tx() as conn:
            updated = conn.execute(
                """
                UPDATE frame_batches
                SET status = 'PENDING',
                    lease_version = lease_version + 1,
                    attempt_id = NULL,
                    endpoint_id = NULL,
                    endpoint_config_ver = NULL,
                    leased_at = NULL,
                    updated_at = ?
                WHERE batch_id = ?
                  AND lease_version = ?
                  AND attempt_id = ?
                  AND status = 'RUNNING'
                  AND is_active = 1
                """,
                (now, batch_id, lease_version, attempt_id),
            ).rowcount
        return updated == 1

    def acquire_lease(
        self,
        *,
        task_id: str,
        expected_run_epoch: int,
        endpoint_snapshot: Mapping[str, Any],
    ) -> BatchLease | None:
        """Atomically acquire one PENDING active batch lease for an eligible endpoint."""
        endpoint_id = str(endpoint_snapshot["endpoint_id"])
        allowed, health_epoch, is_probe = self.can_dispatch_to_endpoint(
            endpoint_id, task_id=task_id
        )
        if not allowed:
            return None

        try:
            if is_probe:
                with self.database.read_snapshot() as rconn:
                    has_pending = rconn.execute(
                        """
                        SELECT 1
                        FROM frame_batches fb
                        JOIN frames f ON f.frame_id = fb.frame_id
                        WHERE fb.task_id = ?
                          AND fb.is_active = 1
                          AND fb.status = 'PENDING'
                          AND f.preprocess_status = 'RETAINED'
                        LIMIT 1
                        """,
                        (task_id,),
                    ).fetchone()
                if has_pending is None:
                    self._release_probe_if_unleased(endpoint_id, health_epoch, is_probe)
                    return None

            frozen_config_ver = int(endpoint_snapshot["config_version"])
            frozen_spec = (
                str(endpoint_snapshot["model"]),
                str(endpoint_snapshot["mode"]),
                str(endpoint_snapshot["parser_profile"]),
                int(endpoint_snapshot.get("max_image_edge", 0)),
            )
            now = utc_now()
            attempt_id = uuid.uuid4().hex

            now_mono = self._monotonic()
            with self._lock:
                owned_views = set(self.get_health_state(endpoint_id).owned_views)
                other_owned_views: set[tuple[int, int]] = set()
                for other_eid, other_state in self._health.items():
                    if other_eid == endpoint_id:
                        continue
                    if other_state.config_mismatch:
                        continue
                    if (
                        other_state.cooldown_until is not None
                        and now_mono < other_state.cooldown_until
                    ):
                        continue
                    other_owned_views.update(other_state.owned_views)

            selected_row: dict[str, Any] | None = None
            new_lease_version: int = 0
            config_mismatched = False

            with self.database.write_tx() as conn:
                task_row = conn.execute(
                    "SELECT status, run_epoch FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if (
                    task_row is None
                    or task_row["status"] != "RUNNING"
                    or task_row["run_epoch"] != expected_run_epoch
                ):
                    self._release_probe_if_unleased(endpoint_id, health_epoch, is_probe)
                    return None

                ep_row = conn.execute(
                    """
                    SELECT endpoint_id, model, mode, parser_profile, max_image_edge,
                           config_version, enabled, archived
                    FROM endpoints
                    WHERE endpoint_id = ?
                    """,
                    (endpoint_id,),
                ).fetchone()
                if (
                    ep_row is None
                    or ep_row["archived"] == 1
                    or ep_row["enabled"] != 1
                    or int(ep_row["config_version"]) != frozen_config_ver
                    or (
                        ep_row["model"],
                        ep_row["mode"],
                        ep_row["parser_profile"],
                        int(ep_row["max_image_edge"]),
                    )
                    != frozen_spec
                ):
                    config_mismatched = True
                else:
                    progressed_candidates = conn.execute(
                        """
                        SELECT fb.batch_id, fb.frame_id, fb.tile_index, fb.batch_index,
                               fb.target_ids_json, fb.result_revision, fb.lease_version,
                               1 AS frame_has_progress
                        FROM frame_batches fb
                        JOIN frames f ON f.frame_id = fb.frame_id
                        WHERE fb.task_id = ?
                          AND fb.is_active = 1
                          AND fb.status = 'PENDING'
                          AND f.preprocess_status = 'RETAINED'
                          AND EXISTS (
                              SELECT 1 FROM frame_batches other
                              WHERE other.frame_id = fb.frame_id
                                AND other.is_active = 1
                                AND other.status IN ('SUCCEEDED', 'FAILED')
                          )
                        ORDER BY fb.frame_id ASC, fb.tile_index ASC, fb.batch_index ASC
                        LIMIT 512
                        """,
                        (task_id,),
                    ).fetchall()
                    standard_candidates = conn.execute(
                        """
                        SELECT fb.batch_id, fb.frame_id, fb.tile_index, fb.batch_index,
                               fb.target_ids_json, fb.result_revision, fb.lease_version,
                               EXISTS (
                                   SELECT 1 FROM frame_batches other
                                   WHERE other.frame_id = fb.frame_id
                                     AND other.is_active = 1
                                     AND other.status IN ('SUCCEEDED', 'FAILED')
                               ) AS frame_has_progress
                        FROM frame_batches fb
                        JOIN frames f ON f.frame_id = fb.frame_id
                        WHERE fb.task_id = ?
                          AND fb.is_active = 1
                          AND fb.status = 'PENDING'
                          AND f.preprocess_status = 'RETAINED'
                        ORDER BY fb.frame_id ASC, fb.tile_index ASC, fb.batch_index ASC
                        LIMIT 512
                        """,
                        (task_id,),
                    ).fetchall()

                    candidates_by_id: dict[int, Any] = {}
                    for row in progressed_candidates:
                        candidates_by_id[int(row["batch_id"])] = row
                    for row in standard_candidates:
                        bid = int(row["batch_id"])
                        if bid not in candidates_by_id:
                            candidates_by_id[bid] = row
                    candidates = list(candidates_by_id.values())

                    if candidates:
                        chosen = min(
                            candidates,
                            key=lambda row: (
                                0
                                if (int(row["frame_id"]), int(row["tile_index"])) in owned_views
                                else 1,
                                0
                                if (int(row["frame_id"]), int(row["tile_index"]))
                                not in other_owned_views
                                else 1,
                                0 if int(row["frame_has_progress"]) == 1 else 1,
                                int(row["frame_id"]),
                                int(row["tile_index"]),
                                int(row["batch_index"]),
                            ),
                        )
                        updated = conn.execute(
                            """
                            UPDATE frame_batches
                            SET status = 'RUNNING',
                                lease_version = lease_version + 1,
                                attempt_id = ?,
                                endpoint_id = ?,
                                endpoint_config_ver = ?,
                                leased_at = ?,
                                updated_at = ?
                            WHERE batch_id = ?
                              AND is_active = 1
                              AND status = 'PENDING'
                            """,
                            (
                                attempt_id,
                                endpoint_id,
                                frozen_config_ver,
                                now,
                                now,
                                chosen["batch_id"],
                            ),
                        ).rowcount
                        if updated == 1:
                            selected_row = dict(chosen)
                            new_lease_version = int(chosen["lease_version"]) + 1

            if config_mismatched:
                with self._lock:
                    state = self.get_health_state(endpoint_id)
                    state.config_mismatch = True
                    state.config_mismatch_task_id = task_id
                    state.half_open_in_flight = False
                    state.last_error = (
                        "节点配置版本、启停状态或模型规格已变更，与任务冻结快照不一致"
                    )
                return None

            if selected_row is None:
                self._release_probe_if_unleased(endpoint_id, health_epoch, is_probe)
                return None

            lease_valid = False
            lease_health_epoch = health_epoch
            with self._lock:
                state = self.get_health_state(endpoint_id)
                is_mismatch = state.config_mismatch and (
                    state.config_mismatch_task_id in (None, task_id)
                )
                probe_ok = state.half_open_in_flight and (
                    state.cooldown_until is None or self._monotonic() >= state.cooldown_until
                )
                normal_ok = state.cooldown_until is None
                if (
                    state.health_epoch == health_epoch
                    and not is_mismatch
                    and (probe_ok if is_probe else normal_ok)
                ):
                    if is_probe:
                        state.health_epoch += 1
                    lease_health_epoch = state.health_epoch
                    state.in_flight_attempts.add(attempt_id)
                    state.owned_views.add(
                        (int(selected_row["frame_id"]), int(selected_row["tile_index"]))
                    )
                    lease_valid = True
                elif is_probe and state.health_epoch == health_epoch:
                    state.half_open_in_flight = False

            if not lease_valid:
                self._rollback_unregistered_lease(
                    batch_id=int(selected_row["batch_id"]),
                    lease_version=new_lease_version,
                    attempt_id=attempt_id,
                )
                return None

            lease = BatchLease(
                batch_id=int(selected_row["batch_id"]),
                task_id=task_id,
                frame_id=int(selected_row["frame_id"]),
                tile_index=int(selected_row["tile_index"]),
                batch_index=int(selected_row["batch_index"]),
                target_ids=tuple(json.loads(selected_row["target_ids_json"])),
                result_revision=int(selected_row["result_revision"]),
                lease_version=new_lease_version,
                attempt_id=attempt_id,
                endpoint_id=endpoint_id,
                endpoint_config_ver=frozen_config_ver,
                health_epoch=lease_health_epoch,
                is_half_open_probe=is_probe,
            )
            return lease
        except BaseException:
            self._release_probe_if_unleased(endpoint_id, health_epoch, is_probe)
            raise

    def _finish_in_flight(self, lease: BatchLease) -> None:
        with self._lock:
            state = self.get_health_state(lease.endpoint_id)
            state.in_flight_attempts.discard(lease.attempt_id)

    def _prune_completed_view(self, frame_id: int, tile_index: int) -> None:
        view_key = (frame_id, tile_index)
        with self._lock:
            for state in self._health.values():
                state.owned_views.discard(view_key)

    def _clear_half_open_if_matching(self, lease: BatchLease) -> None:
        if not lease.is_half_open_probe:
            return
        with self._lock:
            state = self.get_health_state(lease.endpoint_id)
            if state.health_epoch == lease.health_epoch:
                state.half_open_in_flight = False

    def release_lease_tracking(self, lease: BatchLease) -> None:
        """Idempotently clear in-flight tracking (e.g. if an attempt coroutine was cancelled)."""
        with self._lock:
            state = self.get_health_state(lease.endpoint_id)
            was_tracked = lease.attempt_id in state.in_flight_attempts
            state.in_flight_attempts.discard(lease.attempt_id)
            if (
                was_tracked
                and lease.is_half_open_probe
                and state.health_epoch == lease.health_epoch
            ):
                state.half_open_in_flight = False

    def commit_success(
        self,
        lease: BatchLease,
        *,
        actual_model: str,
        actual_parser_profile: str,
        latency_ms: int,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        raw_response_excerpt: str | None,
        detections: Sequence[EvaluatedDetection],
        judgments: Sequence[ViewJudgment],
    ) -> bool:
        """All-path CAS success commit: discard completely if (batch_id, lv, aid) is stale."""
        now = utc_now()
        view_completed = False
        try:
            try:
                with self.database.write_tx() as conn:
                    updated = conn.execute(
                        """
                        UPDATE frame_batches
                        SET status = 'SUCCEEDED',
                            actual_model = ?,
                            actual_parser_profile = ?,
                            latency_ms = ?,
                            prompt_tokens = ?,
                            completion_tokens = ?,
                            raw_response_excerpt = ?,
                            error_code = NULL,
                            error_message = NULL,
                            finished_at = ?,
                            updated_at = ?
                        WHERE batch_id = ?
                          AND lease_version = ?
                          AND attempt_id = ?
                          AND status = 'RUNNING'
                          AND is_active = 1
                        """,
                        (
                            actual_model,
                            actual_parser_profile,
                            latency_ms,
                            prompt_tokens,
                            completion_tokens,
                            raw_response_excerpt,
                            now,
                            now,
                            lease.batch_id,
                            lease.lease_version,
                            lease.attempt_id,
                        ),
                    ).rowcount

                    if updated != 1:
                        raise _StaleLeaseRollback()

                    if detections:
                        conn.executemany(
                            """
                            INSERT INTO detections (
                                task_id, frame_id, tile_index, batch_id, result_revision,
                                target_id, x, y, w, h, confidence, touches_tile_edge,
                                filtered_reason, suppressed_by, endpoint_id, created_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                            """,
                            [
                                (
                                    lease.task_id,
                                    lease.frame_id,
                                    lease.tile_index,
                                    lease.batch_id,
                                    lease.result_revision,
                                    det.target_id,
                                    det.x,
                                    det.y,
                                    det.w,
                                    det.h,
                                    det.confidence,
                                    1 if det.touches_tile_edge else 0,
                                    det.filtered_reason,
                                    lease.endpoint_id,
                                    now,
                                )
                                for det in detections
                            ],
                        )

                    if judgments:
                        conn.executemany(
                            """
                            INSERT INTO target_view_judgments (
                                task_id, frame_id, tile_index, target_id, batch_id,
                                result_revision, status, reason, created_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (
                                    lease.task_id,
                                    lease.frame_id,
                                    lease.tile_index,
                                    j.target_id,
                                    lease.batch_id,
                                    lease.result_revision,
                                    j.status,
                                    j.reason,
                                    now,
                                )
                                for j in judgments
                            ],
                        )

                    recompute_frame_aggregates(conn, lease.frame_id, lease.target_ids)
                    view_completed = (
                        conn.execute(
                            """
                            SELECT 1 FROM frame_batches
                            WHERE frame_id = ?
                              AND tile_index = ?
                              AND is_active = 1
                              AND status IN ('PENDING', 'RUNNING')
                            LIMIT 1
                            """,
                            (lease.frame_id, lease.tile_index),
                        ).fetchone()
                        is None
                    )
            except _StaleLeaseRollback:
                self._clear_half_open_if_matching(lease)
                return False
            except BaseException:
                self._clear_half_open_if_matching(lease)
                raise
        finally:
            self._finish_in_flight(lease)

        try:
            now_mono = self._monotonic()
            with self._lock:
                state = self.get_health_state(lease.endpoint_id)
                state.succeeded_count += 1
                state.total_latency_ms += max(0, int(latency_ms))
                self._prune_rate_window(state, now_mono)
                state.completed_timestamps.append(now_mono)
                if state.health_epoch == lease.health_epoch:
                    if state.cooldown_until is not None:
                        if lease.is_half_open_probe:
                            state.consecutive_failures = 0
                            state.cooldown_until = None
                            state.half_open_in_flight = False
                            state.last_error = None
                    else:
                        state.consecutive_failures = 0
                        state.last_error = None
                if view_completed:
                    view_key = (lease.frame_id, lease.tile_index)
                    for other_state in self._health.values():
                        other_state.owned_views.discard(view_key)
        except BaseException:
            self._clear_half_open_if_matching(lease)
            raise
        return True

    def commit_failure_or_retry(
        self,
        lease: BatchLease,
        *,
        error_code: str,
        error_message: str,
        max_retries: int,
        raw_response_excerpt: str | None = None,
        record_endpoint_failure: bool = True,
        cooldown_sec: float | None = None,
        reenter_cooldown_on_probe: bool = True,
    ) -> LeaseCommitResult:
        """All-path CAS failure/retry commit: discards completely if lease is stale."""
        now = utc_now()
        new_status: str | None = None
        applied = False
        view_completed = False

        try:
            try:
                with self.database.write_tx() as conn:
                    current = conn.execute(
                        """
                        SELECT retry_count, target_ids_json
                        FROM frame_batches
                        WHERE batch_id = ?
                          AND lease_version = ?
                          AND attempt_id = ?
                          AND status = 'RUNNING'
                          AND is_active = 1
                        """,
                        (lease.batch_id, lease.lease_version, lease.attempt_id),
                    ).fetchone()

                    if current is None:
                        raise _StaleLeaseRollback()

                    next_retry = int(current["retry_count"]) + 1
                    if next_retry <= max_retries:
                        updated = conn.execute(
                            """
                            UPDATE frame_batches
                            SET status = 'PENDING',
                                lease_version = lease_version + 1,
                                attempt_id = NULL,
                                endpoint_id = NULL,
                                leased_at = NULL,
                                retry_count = retry_count + 1,
                                error_code = ?,
                                error_message = ?,
                                updated_at = ?
                            WHERE batch_id = ?
                              AND lease_version = ?
                              AND attempt_id = ?
                              AND status = 'RUNNING'
                              AND is_active = 1
                            """,
                            (
                                error_code,
                                error_message,
                                now,
                                lease.batch_id,
                                lease.lease_version,
                                lease.attempt_id,
                            ),
                        ).rowcount
                        if updated != 1:
                            raise _StaleLeaseRollback()
                        new_status = "PENDING"
                        applied = True
                    else:
                        updated = conn.execute(
                            """
                            UPDATE frame_batches
                            SET status = 'FAILED',
                                retry_count = retry_count + 1,
                                error_code = ?,
                                error_message = ?,
                                raw_response_excerpt = ?,
                                finished_at = ?,
                                updated_at = ?
                            WHERE batch_id = ?
                              AND lease_version = ?
                              AND attempt_id = ?
                              AND status = 'RUNNING'
                              AND is_active = 1
                            """,
                            (
                                error_code,
                                error_message,
                                raw_response_excerpt,
                                now,
                                now,
                                lease.batch_id,
                                lease.lease_version,
                                lease.attempt_id,
                            ),
                        ).rowcount
                        if updated != 1:
                            raise _StaleLeaseRollback()

                        target_ids = json.loads(current["target_ids_json"])
                        conn.executemany(
                            """
                            INSERT INTO target_view_judgments (
                                task_id, frame_id, tile_index, target_id, batch_id,
                                result_revision, status, reason, created_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, 'UNJUDGED', ?, ?)
                            """,
                            [
                                (
                                    lease.task_id,
                                    lease.frame_id,
                                    lease.tile_index,
                                    str(tid),
                                    lease.batch_id,
                                    lease.result_revision,
                                    error_code,
                                    now,
                                )
                                for tid in target_ids
                            ],
                        )
                        recompute_frame_aggregates(conn, lease.frame_id, target_ids)
                        view_completed = (
                            conn.execute(
                                """
                                SELECT 1 FROM frame_batches
                                WHERE frame_id = ?
                                  AND tile_index = ?
                                  AND is_active = 1
                                  AND status IN ('PENDING', 'RUNNING')
                                LIMIT 1
                                """,
                                (lease.frame_id, lease.tile_index),
                            ).fetchone()
                            is None
                        )
                        new_status = "FAILED"
                        applied = True
            except _StaleLeaseRollback:
                self._clear_half_open_if_matching(lease)
                return LeaseCommitResult(applied=False)
            except BaseException:
                self._clear_half_open_if_matching(lease)
                raise
        finally:
            self._finish_in_flight(lease)

        if not applied:
            return LeaseCommitResult(applied=False)

        if view_completed:
            self._prune_completed_view(lease.frame_id, lease.tile_index)

        triggered_cooldown = False
        reclaimed_others = 0
        if record_endpoint_failure or (lease.is_half_open_probe and reenter_cooldown_on_probe):
            try:
                with self._lock:
                    state = self.get_health_state(lease.endpoint_id)
                    if state.health_epoch == lease.health_epoch:
                        if record_endpoint_failure:
                            state.failed_count += 1
                            state.consecutive_failures += 1
                        state.last_error = f"{error_code}: {error_message}"
                        if lease.is_half_open_probe or (
                            record_endpoint_failure
                            and state.consecutive_failures >= self.consecutive_failure_threshold
                        ):
                            cd = (
                                self.default_cooldown_sec
                                if cooldown_sec is None
                                else float(cooldown_sec)
                            )
                            state.health_epoch += 1
                            state.cooldown_until = self._monotonic() + cd
                            state.half_open_in_flight = False
                            state.owned_views.clear()
                            triggered_cooldown = True
            except BaseException:
                self._clear_half_open_if_matching(lease)
                raise

            if triggered_cooldown:
                reclaimed_others = self.reclaim_endpoint_batches(
                    lease.task_id,
                    lease.endpoint_id,
                    enter_cooldown=False,
                )
        elif lease.is_half_open_probe:
            self._clear_half_open_if_matching(lease)

        return LeaseCommitResult(
            applied=True,
            new_status=new_status,
            reclaimed_other_count=reclaimed_others,
            triggered_cooldown=triggered_cooldown,
        )

    def reclaim_single_lease(self, lease: BatchLease) -> bool:
        """CAS-reclaim one RUNNING batch back to PENDING without consuming retry_count."""
        now = utc_now()
        try:
            try:
                with self.database.write_tx() as conn:
                    updated = conn.execute(
                        """
                        UPDATE frame_batches
                        SET status = 'PENDING',
                            lease_version = lease_version + 1,
                            attempt_id = NULL,
                            endpoint_id = NULL,
                            leased_at = NULL,
                            reclaim_count = reclaim_count + 1,
                            updated_at = ?
                        WHERE batch_id = ?
                          AND lease_version = ?
                          AND attempt_id = ?
                          AND status = 'RUNNING'
                          AND is_active = 1
                        """,
                        (now, lease.batch_id, lease.lease_version, lease.attempt_id),
                    ).rowcount
                    if updated != 1:
                        raise _StaleLeaseRollback()
            except _StaleLeaseRollback:
                self._clear_half_open_if_matching(lease)
                return False
            except BaseException:
                self._clear_half_open_if_matching(lease)
                raise
        finally:
            self._finish_in_flight(lease)

        self._clear_half_open_if_matching(lease)
        return True

    def reclaim_single_attempt_timeout(
        self,
        lease: BatchLease,
        *,
        max_retries: int,
        error_message: str = "单次尝试超时回收",
        cooldown_sec: float | None = None,
    ) -> LeaseCommitResult:
        """Timeout reclaim strictly bound to (batch_id, lease_version, attempt_id)."""
        return self.commit_failure_or_retry(
            lease,
            error_code="TIMEOUT",
            error_message=error_message,
            max_retries=max_retries,
            record_endpoint_failure=True,
            cooldown_sec=cooldown_sec,
        )

    def handle_endpoint_fault(
        self,
        lease: BatchLease,
        *,
        error_code: str,
        error_message: str,
        cooldown_sec: float | None = None,
    ) -> LeaseCommitResult:
        """Handle node connection error / HTTP 429 with strict CAS + reclaim (NEVER retry_count).

        Verifies the failing attempt still owns the active lease via ALL 5 CAS predicates
        before reclaiming or entering cooldown, preventing stale 429/disconnect callbacks
        from polluting new attempts or new health_epochs.
        """
        now = utc_now()
        try:
            try:
                with self.database.write_tx() as conn:
                    updated = conn.execute(
                        """
                        UPDATE frame_batches
                        SET status = 'PENDING',
                            lease_version = lease_version + 1,
                            attempt_id = NULL,
                            endpoint_id = NULL,
                            leased_at = NULL,
                            reclaim_count = reclaim_count + 1,
                            updated_at = ?
                        WHERE batch_id = ?
                          AND lease_version = ?
                          AND attempt_id = ?
                          AND status = 'RUNNING'
                          AND is_active = 1
                        """,
                        (now, lease.batch_id, lease.lease_version, lease.attempt_id),
                    ).rowcount

                    if updated != 1:
                        raise _StaleLeaseRollback()
            except _StaleLeaseRollback:
                self._clear_half_open_if_matching(lease)
                return LeaseCommitResult(applied=False)
            except BaseException:
                self._clear_half_open_if_matching(lease)
                raise
        finally:
            self._finish_in_flight(lease)

        triggered_cooldown = False
        reclaimed_others = 0
        try:
            with self._lock:
                state = self.get_health_state(lease.endpoint_id)
                if state.health_epoch == lease.health_epoch:
                    cd = self.default_cooldown_sec if cooldown_sec is None else float(cooldown_sec)
                    state.health_epoch += 1
                    state.failed_count += 1
                    state.consecutive_failures += 1
                    state.cooldown_until = self._monotonic() + cd
                    state.half_open_in_flight = False
                    state.last_error = f"{error_code}: {error_message}"
                    state.owned_views.clear()
                    triggered_cooldown = True
        except BaseException:
            self._clear_half_open_if_matching(lease)
            raise

        if triggered_cooldown:
            reclaimed_others = self.reclaim_endpoint_batches(
                lease.task_id,
                lease.endpoint_id,
                enter_cooldown=False,
            )

        return LeaseCommitResult(
            applied=True,
            new_status="PENDING",
            reclaimed_other_count=reclaimed_others,
            triggered_cooldown=triggered_cooldown,
        )

    def reclaim_endpoint_batches(
        self,
        task_id: str,
        endpoint_id: str | None,
        *,
        enter_cooldown: bool = True,
        cooldown_sec: float | None = None,
        error_message: str | None = None,
        expected_health_epoch: int | None = None,
    ) -> int:
        """Bulk-reclaim RUNNING batches for an endpoint/task without touching retry_count."""
        if endpoint_id is not None and enter_cooldown:
            with self._lock:
                state = self.get_health_state(endpoint_id)
                if (
                    expected_health_epoch is not None
                    and state.health_epoch != expected_health_epoch
                ):
                    return 0
                cd = self.default_cooldown_sec if cooldown_sec is None else float(cooldown_sec)
                state.health_epoch += 1
                state.cooldown_until = self._monotonic() + cd
                state.half_open_in_flight = False
                state.owned_views.clear()
                if error_message:
                    state.last_error = error_message

        now = utc_now()
        with self.database.write_tx() as conn:
            reclaimed = conn.execute(
                """
                UPDATE frame_batches
                SET status = 'PENDING',
                    lease_version = lease_version + 1,
                    attempt_id = NULL,
                    endpoint_id = NULL,
                    leased_at = NULL,
                    reclaim_count = reclaim_count + 1,
                    updated_at = ?
                WHERE task_id = ?
                  AND (? IS NULL OR endpoint_id = ?)
                  AND status = 'RUNNING'
                  AND is_active = 1
                """,
                (now, task_id, endpoint_id, endpoint_id),
            ).rowcount
        return reclaimed
