"""Running an awaitable to completion even while its caller is being cancelled.

Some steps must not be abandoned half-way: an ioctl that a worker thread is
already executing, a bridged transaction the firmware is still servicing, the
sweep that switches actuators off. :func:`asyncio.shield` alone is not enough for
these. It keeps the *work* alive, but the *caller* resumes immediately, leaves its
``async with lock:`` block, and the work carries on without the lock that was
supposed to protect it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable


class ProtectedTask[T](asyncio.Task[T]):
    """A task that ignores requests to cancel it.

    Event-loop teardown (:func:`asyncio.run` returning) cancels every remaining
    task directly and then waits for them all. Ignoring that request is what lets
    the work finish there too.

    The work must not rely on cancelling *itself*: :func:`asyncio.timeout` and
    :class:`asyncio.TaskGroup` do, so neither may be used directly inside it.
    """

    def cancel(self, msg: object | None = None) -> bool:
        """Ignore the request.

        Args:
            msg: Unused.

        Returns:
            Always ``False``: no cancellation was requested.
        """
        return False


class Uninterruptible:
    """Defers cancellation of the caller until a piece of work has finished.

    Use it only around work that is bounded in time, because the caller cannot be
    cancelled until that work is done.
    """

    @staticmethod
    async def run[T](work: Awaitable[T]) -> T:
        """Await ``work`` to its end, then deliver any cancellation received meanwhile.

        Any number of cancellations of the caller may arrive; none reaches ``work``.

        Args:
            work: What to finish. A coroutine runs in a :class:`ProtectedTask`, which
                survives event-loop teardown as well. Pass an :class:`asyncio.Task`
                for work that needs timeouts or task groups of its own; it is
                protected from the caller's cancellation only.

        Returns:
            Whatever ``work`` returned, if the caller was not cancelled.

        Raises:
            asyncio.CancelledError: If the caller was cancelled while waiting. It
                takes precedence over the outcome of ``work``; an exception from
                ``work`` becomes its cause.
        """
        pending = (
            ProtectedTask(work, loop=asyncio.get_running_loop())
            if isinstance(work, Coroutine)
            else asyncio.ensure_future(work)
        )
        cancellation: asyncio.CancelledError | None = None
        while not pending.done():
            try:
                await asyncio.wait({pending})
            except asyncio.CancelledError as error:
                cancellation = error
        if cancellation is None:
            return pending.result()
        cause = None if pending.cancelled() else pending.exception()
        raise cancellation from cause
