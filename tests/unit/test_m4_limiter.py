"""Unit tests for M4-04 / C-16 process-wide shared EndpointLimiterPool."""

from __future__ import annotations

import asyncio
from enum import Enum

import pytest

from frame_labeler.inference.limiter import (
    EndpointLimiterPool,
    TrafficClass,
    compute_interactive_cap,
)


def test_traffic_class_is_py310_str_enum() -> None:
    assert issubclass(TrafficClass, str)
    assert issubclass(TrafficClass, Enum)
    assert TrafficClass.MAIN_TASK == "MAIN_TASK"
    assert TrafficClass.PLAYGROUND == "PLAYGROUND"
    assert TrafficClass.SAMPLE_TEST == "SAMPLE_TEST"
    assert TrafficClass.CONNECTIVITY_TEST == "CONNECTIVITY_TEST"
    assert compute_interactive_cap(1) == 1
    assert compute_interactive_cap(2) == 1
    assert compute_interactive_cap(4) == 1
    assert compute_interactive_cap(8) == 2
    assert compute_interactive_cap(12) == 3


@pytest.mark.asyncio
async def test_c16_four_way_shared_rate_limit_and_main_task_floor() -> None:
    pool = EndpointLimiterPool()
    endpoint_id = "ep_shared"
    max_concurrency = 4

    peak_total = 0
    peak_main = 0
    peak_non_main_when_main_active = 0
    completed_by_class: dict[TrafficClass, int] = {cls: 0 for cls in TrafficClass}

    async def worker(category: TrafficClass, count: int, hold_sec: float) -> None:
        nonlocal peak_total, peak_main, peak_non_main_when_main_active
        for _ in range(count):
            async with pool.acquire(endpoint_id, max_concurrency, category):
                snap = pool.snapshot(endpoint_id)
                assert snap.in_flight_total <= max_concurrency
                peak_total = max(peak_total, snap.in_flight_total)
                peak_main = max(peak_main, snap.in_flight_by_class[TrafficClass.MAIN_TASK])

                non_main = (
                    snap.in_flight_by_class[TrafficClass.PLAYGROUND]
                    + snap.in_flight_by_class[TrafficClass.SAMPLE_TEST]
                    + snap.in_flight_by_class[TrafficClass.CONNECTIVITY_TEST]
                )
                if snap.main_task_active:
                    peak_non_main_when_main_active = max(
                        peak_non_main_when_main_active, non_main
                    )
                    # Floor guarantee: non-main must stay capped at floor(4 * 0.25) = 1
                    # while MAIN_TASK is active, leaving >= 3 slots for MAIN_TASK.
                    assert non_main <= 1

                await asyncio.sleep(hold_sec)
                completed_by_class[category] += 1

    # Mark MAIN_TASK active during the 4-way burst to verify continuous floor reservation.
    pool.set_main_task_active(True, endpoint_id=endpoint_id)
    try:
        tasks = [
            *[asyncio.create_task(worker(TrafficClass.MAIN_TASK, 4, 0.015)) for _ in range(4)],
            *[asyncio.create_task(worker(TrafficClass.PLAYGROUND, 3, 0.01)) for _ in range(3)],
            *[asyncio.create_task(worker(TrafficClass.SAMPLE_TEST, 3, 0.01)) for _ in range(3)],
            *[
                asyncio.create_task(worker(TrafficClass.CONNECTIVITY_TEST, 3, 0.01))
                for _ in range(3)
            ],
        ]
        await asyncio.gather(*tasks)
    finally:
        pool.set_main_task_active(False, endpoint_id=endpoint_id)

    final_snap = pool.snapshot(endpoint_id)
    assert final_snap.in_flight_total == 0
    assert final_snap.queued_total == 0
    assert peak_total <= max_concurrency
    assert peak_total == max_concurrency
    assert peak_main >= 3
    assert peak_non_main_when_main_active <= 1
    assert completed_by_class == {
        TrafficClass.MAIN_TASK: 16,
        TrafficClass.PLAYGROUND: 9,
        TrafficClass.SAMPLE_TEST: 9,
        TrafficClass.CONNECTIVITY_TEST: 9,
    }


@pytest.mark.asyncio
async def test_c16_max_concurrency_one_gives_main_task_strict_priority() -> None:
    pool = EndpointLimiterPool()
    endpoint_id = "ep_single"
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()
    order: list[str] = []

    async def initial_playground() -> None:
        async with pool.acquire(endpoint_id, 1, TrafficClass.PLAYGROUND):
            order.append("initial_playground")
            holder_entered.set()
            await release_holder.wait()

    async def queued_worker(label: str, category: TrafficClass) -> None:
        async with pool.acquire(endpoint_id, 1, category):
            snap = pool.snapshot(endpoint_id)
            assert snap.in_flight_total == 1
            order.append(label)
            await asyncio.sleep(0.005)

    t0 = asyncio.create_task(initial_playground())
    await holder_entered.wait()

    # Queue interactive requests FIRST, then MAIN_TASK requests AFTER them.
    t_pg = asyncio.create_task(queued_worker("pg_1", TrafficClass.PLAYGROUND))
    t_sample = asyncio.create_task(queued_worker("sample_1", TrafficClass.SAMPLE_TEST))
    t_conn = asyncio.create_task(queued_worker("conn_1", TrafficClass.CONNECTIVITY_TEST))
    await asyncio.sleep(0.01)

    t_main_1 = asyncio.create_task(queued_worker("main_1", TrafficClass.MAIN_TASK))
    t_main_2 = asyncio.create_task(queued_worker("main_2", TrafficClass.MAIN_TASK))
    await asyncio.sleep(0.01)

    assert pool.snapshot(endpoint_id).queued_total == 5
    assert pool.snapshot(endpoint_id).main_task_active is True

    release_holder.set()
    await asyncio.gather(t0, t_pg, t_sample, t_conn, t_main_1, t_main_2)

    assert order[0] == "initial_playground"
    # Both MAIN_TASK waiters MUST overtake the earlier-queued non-main waiters.
    assert order[1:3] == ["main_1", "main_2"]
    assert order[3:] == ["pg_1", "sample_1", "conn_1"]
    assert pool.snapshot(endpoint_id).in_flight_total == 0


@pytest.mark.asyncio
async def test_interactive_cap_releases_waiters_when_main_task_becomes_inactive() -> None:
    pool = EndpointLimiterPool()
    endpoint_id = "ep_cap_8"
    pool.set_main_task_active(True)

    entered: list[int] = []
    release = asyncio.Event()

    async def pg_task(idx: int) -> None:
        async with pool.acquire(endpoint_id, 8, "PLAYGROUND"):
            entered.append(idx)
            await release.wait()

    tasks = [asyncio.create_task(pg_task(i)) for i in range(5)]
    await asyncio.sleep(0.02)

    # With max_concurrency=8 and MAIN_TASK active, interactive cap = floor(8 * 0.25) = 2.
    snap = pool.snapshot(endpoint_id)
    assert snap.interactive_cap == 2
    assert snap.in_flight_total == 2
    assert snap.queued_total == 3
    assert len(entered) == 2

    # Once MAIN_TASK finishes, all 3 queued PLAYGROUND waiters wake immediately.
    pool.set_main_task_active(False)
    await asyncio.sleep(0.02)
    snap2 = pool.snapshot(endpoint_id)
    assert snap2.in_flight_total == 5
    assert snap2.queued_total == 0

    release.set()
    await asyncio.gather(*tasks)
    assert pool.snapshot(endpoint_id).in_flight_total == 0


@pytest.mark.asyncio
async def test_dynamic_max_concurrency_decrease_and_increase() -> None:
    pool = EndpointLimiterPool()
    endpoint_id = "ep_dyn"
    release_first = [asyncio.Event() for _ in range(4)]
    entered_first = [asyncio.Event() for _ in range(4)]

    async def hold(idx: int) -> None:
        async with pool.acquire(endpoint_id, 4, TrafficClass.MAIN_TASK):
            entered_first[idx].set()
            await release_first[idx].wait()

    holders = [asyncio.create_task(hold(i)) for i in range(4)]
    for ev in entered_first:
        await ev.wait()
    assert pool.snapshot(endpoint_id).in_flight_total == 4

    # Dynamically shrink max_concurrency from 4 -> 2.
    entered_new = asyncio.Event()
    release_new = asyncio.Event()

    async def newcomer() -> None:
        async with pool.acquire(endpoint_id, 2, TrafficClass.MAIN_TASK):
            entered_new.set()
            await release_new.wait()

    t_new = asyncio.create_task(newcomer())
    await asyncio.sleep(0.02)
    assert not entered_new.is_set()

    # Releasing 2 of 4 leaves 2 in-flight, still at the new cap of 2 -> newcomer stays queued.
    release_first[0].set()
    release_first[1].set()
    await asyncio.sleep(0.02)
    assert pool.snapshot(endpoint_id).in_flight_total == 2
    assert not entered_new.is_set()

    # Releasing a 3rd drops in-flight to 1 < 2 -> newcomer immediately enters (total 2).
    release_first[2].set()
    await asyncio.wait_for(entered_new.wait(), timeout=1.0)
    assert pool.snapshot(endpoint_id).in_flight_total == 2

    # Dynamically increase limit back to 4 -> queued waiters wake immediately.
    entered_extra = asyncio.Event()

    async def extra() -> None:
        async with pool.acquire(endpoint_id, 2, TrafficClass.PLAYGROUND):
            entered_extra.set()

    t_extra = asyncio.create_task(extra())
    await asyncio.sleep(0.02)
    assert not entered_extra.is_set()

    pool.set_limit(endpoint_id, 4)
    await asyncio.wait_for(entered_extra.wait(), timeout=1.0)

    release_first[3].set()
    release_new.set()
    await asyncio.gather(*holders, t_new, t_extra)
    assert pool.snapshot(endpoint_id).in_flight_total == 0


@pytest.mark.asyncio
async def test_waiter_cancellation_does_not_leak_slots() -> None:
    pool = EndpointLimiterPool()
    endpoint_id = "ep_cancel"
    release_holder = asyncio.Event()
    holder_entered = asyncio.Event()

    async def holder() -> None:
        async with pool.acquire(endpoint_id, 1, TrafficClass.MAIN_TASK):
            holder_entered.set()
            await release_holder.wait()

    async def doomed_waiter() -> None:
        async with pool.acquire(endpoint_id, 1, TrafficClass.PLAYGROUND):
            await asyncio.sleep(1.0)

    t_hold = asyncio.create_task(holder())
    await holder_entered.wait()

    t_wait = asyncio.create_task(doomed_waiter())
    await asyncio.sleep(0.01)
    assert pool.snapshot(endpoint_id).queued_total == 1

    # Cancel while queued.
    t_wait.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_wait

    # Also test cancellation right after handoff occurs on the same loop turn.
    t_wait2 = asyncio.create_task(doomed_waiter())
    await asyncio.sleep(0.01)
    release_holder.set()
    t_wait2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_wait2
    await t_hold

    # Slot must not be leaked; next acquisition succeeds immediately.
    assert pool.snapshot(endpoint_id).in_flight_total == 0
    async with pool.acquire(endpoint_id, 1, TrafficClass.PLAYGROUND):
        assert pool.snapshot(endpoint_id).in_flight_total == 1
    assert pool.snapshot(endpoint_id).in_flight_total == 0


@pytest.mark.asyncio
async def test_invalid_inputs_and_per_endpoint_isolation() -> None:
    pool = EndpointLimiterPool()
    with pytest.raises(ValueError):
        async with pool.acquire("", 1, TrafficClass.PLAYGROUND):
            pass
    with pytest.raises(ValueError):
        async with pool.acquire("ep1", 0, TrafficClass.PLAYGROUND):
            pass
    with pytest.raises(ValueError):
        async with pool.acquire("ep1", 1, "UNKNOWN_CLASS"):
            pass

    # Holding ep_a's sole slot does not block ep_b.
    async with pool.acquire("ep_a", 1, TrafficClass.MAIN_TASK):
        async with pool.acquire("ep_b", 1, TrafficClass.PLAYGROUND):
            assert pool.snapshot("ep_a").in_flight_total == 1
            assert pool.snapshot("ep_b").in_flight_total == 1
    assert pool.all_snapshots()["ep_a"].in_flight_total == 0
    assert pool.all_snapshots()["ep_b"].in_flight_total == 0
