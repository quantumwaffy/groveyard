"""Tests for Uninterruptible.run: cancellation is deferred, never lost, never early."""

from __future__ import annotations

import asyncio
import gc

import pytest

from gates import cancel_repeatedly, settle_loop
from groveyard.uninterruptible import Uninterruptible

RESULT = 42


class Work:
    """A controllable piece of work that records how it ended."""

    def __init__(self, error: Exception | None = None) -> None:
        """Create work that returns ``RESULT``, or raises ``error``."""
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = False
        self.was_cancelled = False
        self._error = error

    async def run(self) -> int:
        """Wait for the test's permission, then finish."""
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.was_cancelled = True
            raise
        self.finished = True
        if self._error is not None:
            raise self._error
        return RESULT


async def start(work: Work) -> asyncio.Task[int]:
    """Run the work uninterruptibly in its own task, up to its first suspension."""
    task = asyncio.create_task(Uninterruptible.run(work.run()))
    await work.started.wait()
    return task


async def test_the_result_of_the_work_is_returned() -> None:
    work = Work()
    work.release.set()
    assert await Uninterruptible.run(work.run()) == RESULT


async def test_an_already_finished_future_is_accepted() -> None:
    future = asyncio.get_running_loop().create_future()
    future.set_result(RESULT)
    assert await Uninterruptible.run(future) == RESULT


async def test_an_exception_propagates_unchanged() -> None:
    error = ValueError("broken")
    work = Work(error)
    work.release.set()
    with pytest.raises(ValueError) as caught:
        await Uninterruptible.run(work.run())
    assert caught.value is error


@pytest.mark.parametrize("cancellations", [1, 2, 5])
async def test_cancellation_is_delivered_only_after_the_work_finished(cancellations: int) -> None:
    work = Work()
    task = await start(work)

    await cancel_repeatedly(task, cancellations)
    assert not task.done()
    assert not work.was_cancelled

    work.release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert task.cancelled()
    assert work.finished
    assert not work.was_cancelled
    assert caught.value.__cause__ is None


async def test_cancellations_in_one_scheduler_turn_are_deferred_too() -> None:
    work = Work()
    task = await start(work)
    task.cancel()
    task.cancel()
    await settle_loop()
    assert not task.done()
    work.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert work.finished


async def test_a_cancellation_racing_the_end_of_the_work_is_not_lost() -> None:
    work = Work()
    task = await start(work)
    work.release.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert work.finished


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_a_failure_during_cancellation_becomes_the_cause(cancellations: int) -> None:
    unhandled: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unhandled.append(context))
    error = ValueError("broken")
    work = Work(error)
    task = await start(work)
    await cancel_repeatedly(task, cancellations)
    work.release.set()

    with pytest.raises(asyncio.CancelledError) as caught:
        await task

    assert caught.value.__cause__ is error
    del task, work, caught
    await settle_loop()
    gc.collect()  # an unretrieved task exception is reported when the task is collected
    assert unhandled == []


async def test_work_that_is_itself_cancelled_raises_without_hanging() -> None:
    work = Work()
    inner = asyncio.create_task(work.run())
    outer = asyncio.create_task(Uninterruptible.run(inner))
    await work.started.wait()
    inner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert outer.cancelling() == 0
    assert work.was_cancelled


async def test_work_and_caller_both_cancelled_raises_the_callers_cancellation() -> None:
    work = Work()
    inner = asyncio.create_task(work.run())
    outer = asyncio.create_task(Uninterruptible.run(inner))
    await work.started.wait()
    outer.cancel("caller")
    await settle_loop()
    inner.cancel("work")
    with pytest.raises(asyncio.CancelledError) as caught:
        await outer
    assert caught.value.args == ("caller",)
    assert caught.value.__cause__ is None
    assert outer.cancelling() == 1


@pytest.mark.parametrize("error", [None, ValueError("broken")])
async def test_a_timeout_fires_after_the_work_and_stays_a_timeout(error: Exception | None) -> None:
    work = Work(error)
    timed_out = asyncio.Event()

    async def guarded() -> int:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await Uninterruptible.run(work.run())
        timed_out.set()
        current = asyncio.current_task()
        assert current is not None
        return current.cancelling()

    task = asyncio.create_task(guarded())
    await work.started.wait()
    await settle_loop()
    assert not timed_out.is_set()

    work.release.set()
    assert await task == 0  # the timeout consumed its own cancellation
    assert work.finished


async def test_an_outer_cancellation_is_not_mistaken_for_a_timeout() -> None:
    work = Work()

    async def guarded() -> None:
        async with asyncio.timeout(3600):
            await Uninterruptible.run(work.run())

    task = asyncio.create_task(guarded())
    await work.started.wait()
    await cancel_repeatedly(task, 2)
    assert not task.done()
    work.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_collapsing_task_group_waits_for_the_work() -> None:
    work = Work()
    failure = ValueError("sibling failed")

    async def failing_sibling() -> None:
        await work.started.wait()
        raise failure

    async def group() -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(Uninterruptible.run(work.run()))
            tasks.create_task(failing_sibling())

    task = asyncio.create_task(group())
    await work.started.wait()
    await settle_loop()
    assert not task.done()

    work.release.set()
    with pytest.raises(ExceptionGroup) as caught:
        await task
    assert caught.value.exceptions == (failure,)
    assert work.finished
    assert not work.was_cancelled


async def test_a_cancelled_task_group_waits_for_the_work_and_stays_cancelled() -> None:
    work = Work()

    async def group() -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(Uninterruptible.run(work.run()))

    task = asyncio.create_task(group())
    await work.started.wait()
    await cancel_repeatedly(task, 2)
    assert not task.done()
    work.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert work.finished


def test_work_survives_event_loop_teardown() -> None:
    """``asyncio.run`` cancels every remaining task, the work's own included."""
    finished: list[bool] = []

    async def work() -> None:
        for _ in range(20):
            await asyncio.sleep(0)
        finished.append(True)

    background: set[asyncio.Task[None]] = set()

    async def main() -> None:
        background.add(asyncio.create_task(Uninterruptible.run(work())))
        for _ in range(3):
            await asyncio.sleep(0)
        assert not finished

    asyncio.run(main())

    assert finished == [True]
