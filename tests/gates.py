"""Helpers for stopping a task at an exact point of a bus transaction."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import TYPE_CHECKING

from groveyard.transport.fake import FakeSession, FakeTransport

if TYPE_CHECKING:
    from collections.abc import Iterator

    from groveyard.transport.base import BusSession

SETTLING_TURNS = 50
"""Scheduler turns after which anything that was going to happen has happened.

Only ever used to show that something does *not* happen. Code that upholds the
contract passes whatever the number is, so it cannot make a test flaky.
"""

GATE_TIMEOUT_SECONDS = 5.0
"""Upper bound on waiting for a gate, so a broken test fails instead of hanging."""


async def settle_loop() -> None:
    """Give every runnable task ample scheduler turns."""
    for _ in range(SETTLING_TURNS):
        await asyncio.sleep(0)


async def cancel_repeatedly(task: asyncio.Task[object], times: int) -> None:
    """Cancel a task several times, letting each cancellation land before the next."""
    for _ in range(times):
        task.cancel()
        await settle_loop()


class Gate:
    """One point in a transaction where the bus is held until the test lets go."""

    def __init__(self, prefix: bytes) -> None:
        """Create a closed gate for frames starting with ``prefix``."""
        self.prefix = prefix
        self._reached = asyncio.Event()
        self._opened = asyncio.Event()

    async def reached(self) -> None:
        """Wait until a transaction is parked at this gate."""
        async with asyncio.timeout(GATE_TIMEOUT_SECONDS):
            await self._reached.wait()

    def open(self) -> None:
        """Let the parked transaction continue."""
        self._opened.set()

    async def park(self) -> None:
        """Announce arrival and stay until the gate is opened."""
        self._reached.set()
        await self._opened.wait()


class GatedSession(FakeSession):
    """A fake session that parks in ``settle`` after a gated frame was written."""

    _gate: Gate | None = None

    async def write(self, address: int, payload: bytes) -> None:
        """Record the write and remember whether the frame is gated."""
        await FakeSession.write(self, address, payload)
        assert isinstance(self.transport, GatedTransport)
        self._gate = self.transport.take_gate(payload)

    async def settle(self, seconds: float) -> None:
        """Park at the gate, if any, then record the delay."""
        gate, self._gate = self._gate, None
        if gate is not None:
            await gate.park()
        await FakeSession.settle(self, seconds)


class GatedTransport(FakeTransport):
    """A fake transport whose transactions can be held between write and read."""

    _gates: tuple[Gate, ...] = ()

    @contextmanager
    def hold(self, *prefix: int) -> Iterator[Gate]:
        """Park the next transaction whose frame starts with ``prefix``.

        The gate opens on leaving the block, so a failing assertion cannot strand
        a parked transaction and hang the board's teardown.
        """
        gate = Gate(bytes(prefix))
        self._gates = (*self._gates, gate)
        try:
            yield gate
        finally:
            self._gates = tuple(pending for pending in self._gates if pending is not gate)
            gate.open()

    def take_gate(self, payload: bytes) -> Gate | None:
        """Return the gate for this frame, if any; a gate stops only one frame."""
        for gate in self._gates:
            if payload.startswith(gate.prefix):
                self._gates = tuple(pending for pending in self._gates if pending is not gate)
                return gate
        return None

    def _create_session(self) -> BusSession:
        """Start a gated transaction."""
        session = super()._create_session()
        assert isinstance(session, FakeSession)
        return GatedSession(self, session.session_id)
