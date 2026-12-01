"""Driver for the Grove piezo buzzer.

The buzzer is a plain digital output (``docs/protocol.md`` section 6): the
firmware's ``digital_write`` command ``2`` drives the socket high to sound it and
low to silence it (section 3). On top of on/off the driver offers a timed beep,
which is the one thing an actuator like this must get right under cancellation —
a task that is cancelled mid-beep must still leave the buzzer silent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Final

from groveyard.devices.base import DigitalOutputDevice
from groveyard.errors import GroveyardError
from groveyard.uninterruptible import Uninterruptible

if TYPE_CHECKING:
    from groveyard.board import Board
    from groveyard.ports import DigitalPort

MIN_BEEP_SECONDS: Final[float] = 0.0
"""Exclusive lower bound for a beep: a zero-length beep is a caller bug."""

_LOGGER: Final = logging.getLogger(__name__)


class Buzzer(DigitalOutputDevice):
    """A piezo buzzer on a digital socket.

    Beyond the inherited on/off it adds :meth:`beep`, a self-terminating sound.
    The whole beep runs under the device lock, so a concurrent task cannot switch
    the buzzer on behind its back and be silenced by the beep's own cleanup — or,
    worse, silence itself and leave the beep's "on" as the last word.

    Example:
        ```python
        buzzer = Buzzer(board, DigitalPort.D2)
        await buzzer.beep(0.2)
        ```
    """

    def __init__(self, board: Board, port: DigitalPort) -> None:
        """Claim the socket and assume the buzzer is silent.

        Args:
            board: The connection this device operates on.
            port: The socket the module is plugged into.

        Raises:
            PortInUseError: If another live device already holds that socket.
        """
        super().__init__(board, port)
        self._closing = asyncio.Event()
        self._closers = 0

    async def close(self) -> None:
        """Silence the buzzer and release its port, cutting a running beep short.

        Closing does not wait for a beep to play out; otherwise
        :meth:`~groveyard.board.Board.disconnect` could be held up for its whole
        duration. Beeps still queued behind it do not sound.

        Raises:
            GroveyardError: If the safe-state write failed. The device is still
                marked closed and its port released.
            asyncio.CancelledError: If the shutdown was cancelled. The device
                stays open and can be closed again.
        """
        self._closers += 1
        self._closing.set()
        try:
            await super().close()
        finally:
            self._closers -= 1
            # Another close may still be waiting for the beep to make way.
            if not self._closers and not self.is_closed:
                self._closing.clear()

    async def beep(self, seconds: float) -> None:
        """Sound the buzzer for a fixed time, then silence it.

        Two bridged ``digital_write`` commands with an awaited delay in between
        (``docs/protocol.md`` section 3); the delay is plain
        ``asyncio`` waiting, so the event loop stays free for other devices.

        The device lock is held for the whole beep, which makes the sound
        atomic with respect to other operations on *this* buzzer: concurrent calls
        queue instead of overlapping. Other devices are unaffected, because the bus
        is only held for the two writes themselves. :meth:`close` ends a beep early.

        Cancelling the beep is safe, including during the writes that start
        and end the sound. The silencing write is uninterruptible, so a second cancellation —
        a repeated ``Task.cancel``, a collapsing :class:`asyncio.TaskGroup` —
        cannot abort it and leave the buzzer screaming, and the device lock is held
        until it is done. If the bus is busy, the cancelled beep waits for it, even
        when the sound had not started yet. The cancellation is then re-raised: swallowing it would break
        structured concurrency for every enclosing task group and timeout. A
        transport failure during that write is logged rather than allowed to
        replace the cancellation.

        Args:
            seconds: How long to sound, in seconds. Must be greater than zero.

        Raises:
            ValueError: If ``seconds`` is not greater than zero, or is ``NaN``.
            DeviceClosedError: If the device has been closed.
            NotConnectedError: If the board is not connected.
            TransportError: If the bus failed while the beep was running normally.
        """
        self._validate_duration(seconds)
        async with self._lock:
            self._require_open()
            if self._closing.is_set():
                return
            try:
                await self._set_state_locked(state=True)
                await self._wait_for_end_of_beep(seconds)
                await self._set_state_locked(state=False)
            except asyncio.CancelledError:
                await Uninterruptible.run(self._silence_after_cancellation_locked())
                raise

    async def _wait_for_end_of_beep(self, seconds: float) -> None:
        """Wait until the beep has sounded long enough or the device is closing.

        Args:
            seconds: How long the beep should sound.
        """
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._closing.wait()

    async def _silence_after_cancellation_locked(self) -> None:
        """Silence the buzzer while the task is being cancelled. Lock held.

        Run uninterruptibly by :meth:`beep`, and tolerant of a bus failure: there
        is nothing useful left to do with that error at this point, and raising it
        would hide the cancellation the caller is waiting for.
        """
        try:
            await self._set_state_locked(state=False)
        except GroveyardError:
            _LOGGER.warning("%s could not be silenced after cancellation", self.describe(), exc_info=True)

    def _validate_duration(self, seconds: float) -> None:
        """Reject a beep duration that makes no physical sense.

        Checked before the lock is taken: an out-of-range argument is a caller bug
        (see :mod:`groveyard.errors`), so it should neither wait for the lock nor
        reach the bus. The comparison also rejects ``NaN``, which is no deadline.

        Args:
            seconds: Duration the caller asked for.

        Raises:
            ValueError: If ``seconds`` is not greater than zero, or is ``NaN``.
        """
        if not seconds > MIN_BEEP_SECONDS:
            msg = f"beep duration must be greater than {MIN_BEEP_SECONDS} seconds, got {seconds}"
            raise ValueError(msg)
