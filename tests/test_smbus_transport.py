"""Tests for SMBusTransport's process-wide same-bus-number guard.

``smbus2`` is faked via ``sys.modules`` injection rather than installed, so
these tests exercise the real ``_open()``/``_close()`` code path (including
the deferred ``import smbus2``) without depending on real hardware or the
optional ``hardware`` extra.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from unittest.mock import MagicMock

import pytest

from gates import cancel_repeatedly, settle_loop
from groveyard.errors import TransportError
from groveyard.transport.base import RetryPolicy
from groveyard.transport.i2c import SMBusTransport

BUS_A = 1
BUS_B = 2

REGISTRY_RACE_WINDOW_SECONDS = 0.05
"""How long to stretch the registry's check-then-add window in the race test."""

BARRIER_TIMEOUT_SECONDS = 5.0
JOIN_TIMEOUT_SECONDS = 10.0

HELD_CALL_TIMEOUT_SECONDS = 5.0
"""Upper bound on a held bus call, so a broken test fails instead of hanging."""

ADDRESS = 0x04
FIRST = b"first"
SECOND = b"second"


@pytest.fixture(autouse=True)
def _clean_bus_registry() -> None:
    """Reset the process-wide registry so tests cannot see each other's state.

    ``SMBusTransport._open_bus_numbers`` is a ``ClassVar``, shared across every
    instance and every test in this process — a leak from one test would make
    the next one see a bus number as already open for no reason of its own.
    """
    SMBusTransport._open_bus_numbers.clear()


@pytest.fixture
def fake_smbus2(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Inject a fake ``smbus2`` module so ``import smbus2`` succeeds.

    ``SMBus(...)`` returns a fresh mock handle each call; nothing here touches
    real hardware.
    """
    module = MagicMock(name="smbus2")
    module.SMBus.side_effect = lambda bus_number: MagicMock(name=f"SMBus({bus_number})")
    monkeypatch.setitem(sys.modules, "smbus2", module)
    return module


async def test_opening_the_same_bus_number_twice_is_rejected(fake_smbus2: MagicMock) -> None:
    first = SMBusTransport(bus_number=BUS_A)
    second = SMBusTransport(bus_number=BUS_A)

    await first.open()
    with pytest.raises(TransportError, match=f"bus {BUS_A} is already open"):
        await second.open()

    assert first.is_open
    assert not second.is_open
    await first.close()


async def test_different_bus_numbers_do_not_conflict(fake_smbus2: MagicMock) -> None:
    first = SMBusTransport(bus_number=BUS_A)
    second = SMBusTransport(bus_number=BUS_B)

    await first.open()
    await second.open()

    assert first.is_open
    assert second.is_open
    await first.close()
    await second.close()


async def test_closing_releases_the_bus_number_for_reuse(fake_smbus2: MagicMock) -> None:
    first = SMBusTransport(bus_number=BUS_A)
    await first.open()
    await first.close()

    second = SMBusTransport(bus_number=BUS_A)
    await second.open()  # would raise if the registry still thought BUS_A was taken

    assert second.is_open
    await second.close()


async def test_a_failed_open_releases_the_reservation(fake_smbus2: MagicMock) -> None:
    fake_smbus2.SMBus.side_effect = OSError("no such device")
    failed = SMBusTransport(bus_number=BUS_A)

    with pytest.raises(TransportError, match="cannot open I2C bus"):
        await failed.open()
    assert not failed.is_open
    assert BUS_A not in SMBusTransport._open_bus_numbers

    fake_smbus2.SMBus.side_effect = lambda bus_number: MagicMock(name=f"SMBus({bus_number})")
    retry = SMBusTransport(bus_number=BUS_A)
    await retry.open()  # would raise "already open" if the failed attempt had leaked its reservation

    assert retry.is_open
    await retry.close()


async def test_reopening_the_same_instance_is_a_no_op(fake_smbus2: MagicMock) -> None:
    transport = SMBusTransport(bus_number=BUS_A)
    await transport.open()
    await transport.open()  # idempotent: must not raise "already open" against itself

    assert fake_smbus2.SMBus.call_count == 1
    await transport.close()


async def test_a_failed_close_still_releases_the_reservation(fake_smbus2: MagicMock) -> None:
    handle = MagicMock(name="SMBus(1)")
    handle.close.side_effect = OSError("already gone")
    fake_smbus2.SMBus.side_effect = None
    fake_smbus2.SMBus.return_value = handle

    transport = SMBusTransport(bus_number=BUS_A)
    await transport.open()

    with pytest.raises(TransportError, match="did not close cleanly") as caught:
        await transport.close()

    assert isinstance(caught.value.__cause__, OSError)
    assert not transport.is_open
    assert BUS_A not in SMBusTransport._open_bus_numbers

    fake_smbus2.SMBus.return_value = MagicMock(name="SMBus(1) retry")
    retry = SMBusTransport(bus_number=BUS_A)
    await retry.open()  # would raise "already open" if the failed close had leaked the reservation
    await retry.close()


class SlowMembershipSet(set[int]):
    """A set whose membership test is slow, widening the check-then-add window.

    The window between "is this bus number taken?" and "claim it" exists in
    production too — it is just nanoseconds wide, so two threads almost never
    land in it and a plain race test passes on a broken implementation just as
    happily as on a correct one. Stretching that same window turns a
    probabilistic race into a deterministic one, without changing what is being
    tested.
    """

    def __contains__(self, item: object) -> bool:
        """Report membership, slowly."""
        time.sleep(REGISTRY_RACE_WINDOW_SECONDS)
        return super().__contains__(item)


def test_two_event_loops_in_two_threads_cannot_both_open_one_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard must hold across threads, not just across tasks in one event loop.

    This is the case an :class:`asyncio.Lock` cannot cover, which is why the
    registry uses a :class:`threading.Lock`: an ``asyncio.Lock``'s uncontended
    path is a plain non-atomic check-and-set, and its contended path parks a
    future on whichever event loop reached it first, so a release from the other
    thread never wakes it. Verified by injecting the old design here: it hangs
    one of the two threads outright.

    Exactly one thread must win, the other must be rejected, and neither may
    hang.
    """
    module = MagicMock(name="smbus2")
    module.SMBus.side_effect = lambda bus_number: MagicMock(name=f"SMBus({bus_number})")
    monkeypatch.setitem(sys.modules, "smbus2", module)
    monkeypatch.setattr(SMBusTransport, "_open_bus_numbers", SlowMembershipSet())

    start = threading.Barrier(2)
    outcomes: list[str] = []
    outcomes_lock = threading.Lock()

    async def open_it() -> str:
        transport = SMBusTransport(bus_number=BUS_A)
        try:
            await transport.open()
        except TransportError:
            return "rejected"
        return "opened"

    def worker() -> None:
        start.wait(timeout=BARRIER_TIMEOUT_SECONDS)  # both threads enter the registry together
        result = asyncio.run(open_it())  # a fresh event loop per thread
        with outcomes_lock:
            outcomes.append(result)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=JOIN_TIMEOUT_SECONDS)

    assert not any(thread.is_alive() for thread in threads), "a thread hung — the registry deadlocked"
    assert sorted(outcomes) == ["opened", "rejected"]


class LabelledMessages:
    """Builds messages that are simply the bytes they carry."""

    def read(self, address: int, length: int) -> bytes:
        """Build a read message already holding ``length`` zero bytes."""
        return bytes(length)

    def write(self, address: int, data: bytes) -> bytes:
        """Build a write message."""
        return data


class HeldBusHandle:
    """A bus handle whose call for ``FIRST`` blocks its thread until released.

    ``log`` records the start and end of every call, so an overlap between two
    calls is visible in it.
    """

    def __init__(self, failures: int = 0) -> None:
        """Create a handle whose first ``failures`` calls end in ``OSError``."""
        self.log: list[str] = []
        self.started = threading.Event()
        self.release = threading.Event()
        self._failures = failures

    def i2c_rdwr(self, *messages: object) -> None:
        """Run one blocking transfer."""
        (message,) = messages
        assert isinstance(message, bytes)
        label = message.decode()
        self.log.append(f"start {label}")
        if message == FIRST:
            self.started.set()
            assert self.release.wait(HELD_CALL_TIMEOUT_SECONDS), "the test never released the bus call"
        self.log.append(f"end {label}")
        if self._failures:
            self._failures -= 1
            raise OSError("remote I/O error")

    def write_byte_data(self, address: int, register: int, value: int) -> None:
        """Satisfy the structural type; unused here."""
        raise NotImplementedError

    def close(self) -> None:
        """Record the close."""
        self.log.append("close")


async def open_on(handle: HeldBusHandle, smbus2: MagicMock) -> SMBusTransport:
    """Open a transport driving ``handle``, with three immediate attempts per call."""
    smbus2.SMBus.side_effect = None
    smbus2.SMBus.return_value = handle
    smbus2.i2c_msg = LabelledMessages()
    transport = SMBusTransport(bus_number=BUS_A, retry_policy=RetryPolicy(attempts=3, backoff_seconds=0.0))
    await transport.open()
    return transport


async def transfer(transport: SMBusTransport, payload: bytes) -> None:
    """Write one payload in a session of its own."""
    async with transport.session() as bus:
        await bus.write(ADDRESS, payload)


async def wait_until_held(handle: HeldBusHandle) -> None:
    """Wait until a worker thread is inside the held bus call."""
    assert await asyncio.to_thread(handle.started.wait, HELD_CALL_TIMEOUT_SECONDS)


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_a_cancelled_call_keeps_the_bus_until_its_thread_is_done(
    fake_smbus2: MagicMock,
    cancellations: int,
) -> None:
    handle = HeldBusHandle()
    transport = await open_on(handle, fake_smbus2)
    first = asyncio.create_task(transfer(transport, FIRST))
    try:
        await wait_until_held(handle)
        second = asyncio.create_task(transfer(transport, SECOND))
        await settle_loop()

        await cancel_repeatedly(first, cancellations)

        assert not first.done()
        assert not second.done()
        assert transport._bus_lock.locked()
        assert handle.log == ["start first"]
    finally:
        handle.release.set()

    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert handle.log == ["start first", "end first", "start second", "end second"]
    assert not transport._bus_lock.locked()
    await transport.close()


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_closing_waits_for_a_cancelled_call(fake_smbus2: MagicMock, cancellations: int) -> None:
    handle = HeldBusHandle()
    transport = await open_on(handle, fake_smbus2)
    first = asyncio.create_task(transfer(transport, FIRST))
    try:
        await wait_until_held(handle)
        closing = asyncio.create_task(transport.close())
        await settle_loop()

        await cancel_repeatedly(first, cancellations)

        assert not first.done()
        assert not closing.done()
        assert transport.is_open
    finally:
        handle.release.set()

    with pytest.raises(asyncio.CancelledError):
        await first
    await closing
    assert handle.log == ["start first", "end first", "close"]


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_a_call_that_fails_while_cancelled_is_not_retried(
    fake_smbus2: MagicMock,
    cancellations: int,
) -> None:
    handle = HeldBusHandle(failures=1)
    transport = await open_on(handle, fake_smbus2)
    first = asyncio.create_task(transfer(transport, FIRST))
    try:
        await wait_until_held(handle)
        await cancel_repeatedly(first, cancellations)
        assert not first.done()
    finally:
        handle.release.set()

    with pytest.raises(asyncio.CancelledError) as caught:
        await first
    assert isinstance(caught.value.__cause__, OSError)
    assert handle.log == ["start first", "end first"]

    await transfer(transport, SECOND)  # the bus lock was not leaked
    await transport.close()


async def test_an_uncancelled_call_is_retried_until_it_succeeds(fake_smbus2: MagicMock) -> None:
    handle = HeldBusHandle(failures=2)
    transport = await open_on(handle, fake_smbus2)
    await transfer(transport, SECOND)
    assert handle.log == ["start second", "end second"] * 3
    await transport.close()


async def test_a_permanently_failing_call_is_a_transport_error(fake_smbus2: MagicMock) -> None:
    handle = HeldBusHandle(failures=99)
    transport = await open_on(handle, fake_smbus2)
    with pytest.raises(TransportError, match=r"after 3 attempt\(s\)") as caught:
        await transfer(transport, SECOND)
    assert isinstance(caught.value.__cause__, OSError)
    assert handle.log == ["start second", "end second"] * 3
    await transport.close()


async def test_a_cancelled_open_keeps_the_handle_it_was_opening(fake_smbus2: MagicMock) -> None:
    """The worker thread cannot be cancelled, so its handle must not be lost."""
    started = threading.Event()
    release = threading.Event()
    handle = MagicMock(name="SMBus")

    def slow_open(bus_number: int) -> MagicMock:
        started.set()
        assert release.wait(BARRIER_TIMEOUT_SECONDS)
        return handle

    fake_smbus2.SMBus.side_effect = slow_open
    transport = SMBusTransport(bus_number=BUS_A)
    task = asyncio.create_task(transport.open())
    try:
        assert await asyncio.to_thread(started.wait, BARRIER_TIMEOUT_SECONDS)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(TransportError, match="already open"):
            await SMBusTransport(bus_number=BUS_A).open()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert transport.is_open
    await transport.close()
    handle.close.assert_called_once_with()
    assert BUS_A not in SMBusTransport._open_bus_numbers


async def test_a_cancellation_during_the_retry_backoff_names_the_failure(fake_smbus2: MagicMock) -> None:
    handle = MagicMock(name="SMBus")
    failed = threading.Event()

    def fail(address: int, register: int, value: int) -> None:
        failed.set()
        raise OSError("injected")

    handle.write_byte_data.side_effect = fail
    fake_smbus2.SMBus.side_effect = lambda bus_number: handle
    transport = SMBusTransport(bus_number=BUS_A, retry_policy=RetryPolicy(attempts=2, backoff_seconds=60.0))
    await transport.open()

    async def write() -> None:
        async with transport.session() as bus:
            await bus.write_register(0x3E, 0x80, 0x01)

    task = asyncio.create_task(write())
    assert await asyncio.to_thread(failed.wait, BARRIER_TIMEOUT_SECONDS)
    for _ in range(50):
        await asyncio.sleep(0.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task

    assert isinstance(caught.value.__cause__, OSError)
    assert handle.write_byte_data.call_count == 1
    await transport.close()
