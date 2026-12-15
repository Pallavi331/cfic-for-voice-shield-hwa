"""Deterministic unit tests for ConcurrencyManager reliability (AUD-04)."""

import asyncio
import pytest

from app.core.concurrency import ConcurrencyManager
from app.core.errors import QueueTimeoutException, ServiceOverloadedException


@pytest.mark.asyncio
async def test_normal_slot_acquisition_and_release():
    mgr = ConcurrencyManager(max_concurrency=2, max_queue=2, queue_timeout=1.0)
    assert mgr.active_count == 0
    assert mgr.waiting_count == 0

    async with mgr.acquire_slot() as wait_ms:
        assert wait_ms >= 0.0
        assert mgr.active_count == 1
        assert mgr.waiting_count == 0

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_processed == 1


@pytest.mark.asyncio
async def test_concurrent_tasks_respect_max_concurrency_limit():
    mgr = ConcurrencyManager(max_concurrency=2, max_queue=10, queue_timeout=2.0)
    in_flight = 0
    peak_in_flight = 0
    gate = asyncio.Event()
    two_active = asyncio.Event()

    async def worker(idx: int):
        nonlocal in_flight, peak_in_flight
        async with mgr.acquire_slot():
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            assert mgr.active_count <= 2
            if in_flight == 2:
                two_active.set()
            if idx < 2:
                await gate.wait()
            else:
                await asyncio.sleep(0)
            in_flight -= 1

    tasks = [asyncio.create_task(worker(i)) for i in range(6)]
    await two_active.wait()
    await asyncio.sleep(0)
    assert mgr.active_count == 2
    assert mgr.waiting_count == 4

    gate.set()
    await asyncio.gather(*tasks)

    assert peak_in_flight == 2
    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_processed == 6


@pytest.mark.asyncio
async def test_cancellation_while_waiting_updates_counts_and_does_not_leak_permit():
    mgr = ConcurrencyManager(max_concurrency=1, max_queue=2, queue_timeout=2.0)
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()
    waiter_entered = asyncio.Event()

    async def holder():
        async with mgr.acquire_slot():
            holder_entered.set()
            await release_holder.wait()

    async def waiter():
        waiter_entered.set()
        async with mgr.acquire_slot():
            pass

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    t_waiter = asyncio.create_task(waiter())
    await waiter_entered.wait()
    await asyncio.sleep(0)

    assert mgr.active_count == 1
    assert mgr.waiting_count == 1

    t_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_waiter

    assert mgr.active_count == 1
    assert mgr.waiting_count == 0

    release_holder.set()
    await t_holder

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_processed == 1

    # Fresh request acquires cleanly without any leaked/stray permit
    async with mgr.acquire_slot():
        assert mgr.active_count == 1
    assert mgr.active_count == 0
    assert mgr.total_processed == 2


@pytest.mark.asyncio
async def test_timeout_while_waiting_cleans_waiting_count_and_allows_recovery():
    mgr = ConcurrencyManager(max_concurrency=1, max_queue=2, queue_timeout=0.03)
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder():
        async with mgr.acquire_slot():
            holder_entered.set()
            await release_holder.wait()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    with pytest.raises(QueueTimeoutException):
        async with mgr.acquire_slot():
            pass

    assert mgr.active_count == 1
    assert mgr.waiting_count == 0
    assert mgr.total_timeouts == 1

    release_holder.set()
    await t_holder

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0

    async with mgr.acquire_slot():
        assert mgr.active_count == 1
    assert mgr.active_count == 0
    assert mgr.total_processed == 2


@pytest.mark.asyncio
async def test_cancellation_after_acquiring_slot_releases_permit_to_waiter():
    mgr = ConcurrencyManager(max_concurrency=1, max_queue=2, queue_timeout=2.0)
    holder_entered = asyncio.Event()
    waiter_acquired = asyncio.Event()

    async def holder():
        async with mgr.acquire_slot():
            holder_entered.set()
            await asyncio.Future()

    async def waiter():
        async with mgr.acquire_slot():
            waiter_acquired.set()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    t_waiter = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert mgr.active_count == 1
    assert mgr.waiting_count == 1

    t_holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_holder

    await asyncio.wait_for(waiter_acquired.wait(), timeout=1.0)
    await t_waiter

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_processed == 2


@pytest.mark.asyncio
async def test_exception_inside_acquired_slot_releases_permit_to_waiter():
    mgr = ConcurrencyManager(max_concurrency=1, max_queue=2, queue_timeout=2.0)
    holder_entered = asyncio.Event()
    proceed_error = asyncio.Event()
    waiter_acquired = asyncio.Event()

    async def failing_holder():
        async with mgr.acquire_slot():
            holder_entered.set()
            await proceed_error.wait()
            raise RuntimeError("boom inside inference")

    async def waiter():
        async with mgr.acquire_slot():
            waiter_acquired.set()

    t_holder = asyncio.create_task(failing_holder())
    await holder_entered.wait()

    t_waiter = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert mgr.active_count == 1
    assert mgr.waiting_count == 1

    proceed_error.set()
    with pytest.raises(RuntimeError, match="boom inside inference"):
        await t_holder

    await asyncio.wait_for(waiter_acquired.wait(), timeout=1.0)
    await t_waiter

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_processed == 2


@pytest.mark.asyncio
async def test_queue_saturation_rejected_cleanly():
    mgr = ConcurrencyManager(max_concurrency=1, max_queue=1, queue_timeout=2.0)
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()
    waiter_done = asyncio.Event()

    async def holder():
        async with mgr.acquire_slot():
            holder_entered.set()
            await release_holder.wait()

    async def waiter():
        async with mgr.acquire_slot():
            waiter_done.set()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    t_waiter = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert mgr.waiting_count == 1

    with pytest.raises(ServiceOverloadedException):
        async with mgr.acquire_slot():
            pass

    assert mgr.total_rejected == 1
    assert mgr.waiting_count == 1
    assert mgr.active_count == 1

    release_holder.set()
    await t_holder
    await asyncio.wait_for(waiter_done.wait(), timeout=1.0)
    await t_waiter

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_processed == 2


@pytest.mark.asyncio
async def test_timeout_notifies_next_waiter_when_slot_frees_simultaneously():
    mgr = ConcurrencyManager(max_concurrency=1, max_queue=3, queue_timeout=0.03)
    holder_entered = asyncio.Event()
    release_holder = asyncio.Event()
    waiter2_acquired = asyncio.Event()

    async def holder():
        async with mgr.acquire_slot():
            holder_entered.set()
            await release_holder.wait()

    async def waiter1_short():
        async with mgr.acquire_slot():
            pass

    async def waiter2_long():
        mgr.queue_timeout = 2.0
        async with mgr.acquire_slot():
            waiter2_acquired.set()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    # Waiter 1 enters with 0.03s timeout, then Waiter 2 enters with 2.0s timeout
    t_w1 = asyncio.create_task(waiter1_short())
    await asyncio.sleep(0)
    t_w2 = asyncio.create_task(waiter2_long())
    await asyncio.sleep(0)
    assert mgr.waiting_count == 2

    # Waiter 1 times out; holder releases immediately so Waiter 2 must receive the slot
    with pytest.raises(QueueTimeoutException):
        await t_w1

    release_holder.set()
    await t_holder

    await asyncio.wait_for(waiter2_acquired.wait(), timeout=1.0)
    await t_w2

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_timeouts == 1

    # Fresh request acquires cleanly
    async with mgr.acquire_slot():
        assert mgr.active_count == 1
    assert mgr.active_count == 0


@pytest.mark.asyncio
async def test_double_cancellation_while_condition_lock_contended_still_releases_slot():
    mgr = ConcurrencyManager(max_concurrency=1, max_queue=2, queue_timeout=2.0)
    holder_entered = asyncio.Event()
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()

    async def holder():
        async with mgr.acquire_slot():
            holder_entered.set()
            await asyncio.Future()

    async def lock_contender():
        async with mgr._cond:
            lock_held.set()
            await release_lock.wait()

    t_holder = asyncio.create_task(holder())
    await holder_entered.wait()

    t_lock = asyncio.create_task(lock_contender())
    await lock_held.wait()

    # 1st cancellation: holder enters finally and blocks in _release_slot waiting for _cond
    t_holder.cancel()
    await asyncio.sleep(0)
    assert len(mgr._cleanup_tasks) == 1

    # 2nd cancellation while _cond is contended
    t_holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_holder

    # Release _cond so background _release_slot finishes
    release_lock.set()
    await t_lock
    if mgr._cleanup_tasks:
        await asyncio.gather(*list(mgr._cleanup_tasks))
    await asyncio.sleep(0)  # allow done_callback to discard finished task

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_processed == 1
    assert len(mgr._cleanup_tasks) == 0

    # Fresh request acquires cleanly
    async with mgr.acquire_slot():
        assert mgr.active_count == 1
    assert mgr.active_count == 0
    assert mgr.total_processed == 2


@pytest.mark.asyncio
async def test_mixed_timeouts_and_cancellations_with_concurrency_two():
    mgr = ConcurrencyManager(max_concurrency=2, max_queue=5, queue_timeout=2.0)
    holders_entered = 0
    both_holders_entered = asyncio.Event()
    release_holders = asyncio.Event()
    survivor_acquired = asyncio.Event()

    async def holder():
        nonlocal holders_entered
        async with mgr.acquire_slot():
            holders_entered += 1
            if holders_entered == 2:
                both_holders_entered.set()
            await release_holders.wait()

    async def cancelled_waiter():
        async with mgr.acquire_slot():
            pass

    async def timeout_waiter():
        mgr.queue_timeout = 0.03
        async with mgr.acquire_slot():
            pass

    async def surviving_waiter():
        mgr.queue_timeout = 2.0
        async with mgr.acquire_slot():
            survivor_acquired.set()

    t_h1 = asyncio.create_task(holder())
    t_h2 = asyncio.create_task(holder())
    await both_holders_entered.wait()
    assert mgr.active_count == 2

    t_cancel = asyncio.create_task(cancelled_waiter())
    await asyncio.sleep(0)
    t_timeout = asyncio.create_task(timeout_waiter())
    await asyncio.sleep(0)
    t_survive = asyncio.create_task(surviving_waiter())
    await asyncio.sleep(0)
    assert mgr.waiting_count == 3

    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel

    with pytest.raises(QueueTimeoutException):
        await t_timeout

    assert mgr.waiting_count == 1
    assert mgr.active_count == 2

    release_holders.set()
    await asyncio.gather(t_h1, t_h2)
    await asyncio.wait_for(survivor_acquired.wait(), timeout=1.0)
    await t_survive

    assert mgr.active_count == 0
    assert mgr.waiting_count == 0
    assert mgr.total_timeouts == 1
    assert mgr.total_processed == 3

    # Fresh request acquires cleanly
    async with mgr.acquire_slot():
        assert mgr.active_count == 1
    assert mgr.active_count == 0
