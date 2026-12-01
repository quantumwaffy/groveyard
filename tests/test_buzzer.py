"""Tests for the Buzzer driver, against the in-memory fake firmware."""

from __future__ import annotations

import asyncio

import pytest

from frames import CommandLog
from gates import GATE_TIMEOUT_SECONDS, GatedTransport, cancel_repeatedly, settle_loop
from groveyard.board import Board
from groveyard.devices.buzzer import Buzzer
from groveyard.errors import DeviceClosedError, TransportError
from groveyard.ports import DigitalPort, PinMode
from groveyard.protocol.commands import DIGITAL_HIGH, DIGITAL_LOW, BridgeCommand
from groveyard.testing.firmware import FakeBridgeFirmware
from groveyard.transport.fake import FakeTransport

PORT = DigitalPort.D2
SHORT_BEEP_SECONDS = 0.01
ENDLESS_BEEP_SECONDS = 60.0


async def start_beeping(buzzer: Buzzer, seconds: float) -> asyncio.Task[None]:
    """Start a beep in its own task and hand back control once it is sounding.

    The "on" write suspends several times (the fake transport models real bus
    latency), so the loop runs until the buzzer reports itself sounding rather
    than assuming a fixed number of scheduler turns.
    """
    task = asyncio.create_task(buzzer.beep(seconds))
    for _ in range(1000):
        if buzzer.is_on:
            return task
        await asyncio.sleep(0)
    raise AssertionError("the buzzer never started sounding")


async def test_beep_sounds_then_falls_silent(board: Board, firmware: FakeBridgeFirmware) -> None:
    buzzer = Buzzer(board, PORT)
    await buzzer.beep(SHORT_BEEP_SECONDS)
    assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_HIGH, DIGITAL_LOW]
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW
    assert not buzzer.is_on


async def test_switching_on_and_off_writes_the_expected_levels(
    board: Board,
    firmware: FakeBridgeFirmware,
) -> None:
    buzzer = Buzzer(board, PORT)
    await buzzer.on()
    assert firmware.digital_outputs[PORT] == DIGITAL_HIGH
    await buzzer.off()
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW


@pytest.mark.parametrize("seconds", [0.0, -1.0, float("nan")])
async def test_an_invalid_beep_duration_is_rejected(
    board: Board,
    firmware: FakeBridgeFirmware,
    seconds: float,
) -> None:
    buzzer = Buzzer(board, PORT)
    with pytest.raises(ValueError):
        await buzzer.beep(seconds)
    assert PORT not in firmware.digital_outputs
    assert not buzzer.is_on


async def test_the_output_mode_is_configured_once(board: Board, firmware: FakeBridgeFirmware) -> None:
    buzzer = Buzzer(board, PORT)
    await buzzer.beep(SHORT_BEEP_SECONDS)
    await buzzer.beep(SHORT_BEEP_SECONDS)
    assert CommandLog(firmware).pin_modes(PORT) == [PinMode.OUTPUT]


async def test_a_beep_holds_the_device_lock_for_its_whole_duration(
    board: Board,
    firmware: FakeBridgeFirmware,
    transport: FakeTransport,
) -> None:
    buzzer = Buzzer(board, PORT)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(buzzer.beep(SHORT_BEEP_SECONDS))
        for _ in range(1000):
            if buzzer.is_on:
                break
            await asyncio.sleep(0)
        assert buzzer.is_on
        tasks.create_task(buzzer.on())
    assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_HIGH, DIGITAL_LOW, DIGITAL_HIGH]
    assert buzzer.is_on
    assert not transport.has_interleaved_sessions()


async def test_concurrent_beeps_do_not_overlap(
    board: Board,
    firmware: FakeBridgeFirmware,
    transport: FakeTransport,
) -> None:
    buzzer = Buzzer(board, PORT)
    beeps = 3
    async with asyncio.TaskGroup() as tasks:
        for _ in range(beeps):
            tasks.create_task(buzzer.beep(SHORT_BEEP_SECONDS))
    assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_HIGH, DIGITAL_LOW] * beeps
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW
    assert not buzzer.is_on
    assert not transport.has_interleaved_sessions()


async def test_a_cancelled_beep_leaves_the_buzzer_silent(board: Board, firmware: FakeBridgeFirmware) -> None:
    buzzer = Buzzer(board, PORT)
    task = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_HIGH, DIGITAL_LOW]
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW
    assert not buzzer.is_on


async def test_the_device_lock_survives_a_cancelled_beep(board: Board, firmware: FakeBridgeFirmware) -> None:
    buzzer = Buzzer(board, PORT)
    task = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await buzzer.beep(SHORT_BEEP_SECONDS)
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW


async def test_closing_silences_the_buzzer(board: Board, firmware: FakeBridgeFirmware) -> None:
    buzzer = Buzzer(board, PORT)
    await buzzer.on()
    await buzzer.close()
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW
    assert not buzzer.is_on
    assert buzzer.is_closed
    with pytest.raises(DeviceClosedError):
        await buzzer.beep(SHORT_BEEP_SECONDS)


async def test_a_beep_cancelled_twice_still_falls_silent(
    board: Board,
    firmware: FakeBridgeFirmware,
) -> None:
    """The silencing write is uninterruptible, so a repeated cancel cannot abort it.

    A collapsing TaskGroup can cancel twice; if that reached the silencing write
    the buzzer would be left sounding.
    """
    buzzer = Buzzer(board, PORT)
    task = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)

    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    for _ in range(1000):
        if firmware.digital_outputs[PORT] == DIGITAL_LOW:
            break
        await asyncio.sleep(0)
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW


async def test_a_bus_failure_while_cancelling_does_not_replace_the_cancellation(
    board: Board,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Structured concurrency depends on the cancellation actually arriving.

    Reporting the bus failure instead would leave an enclosing TaskGroup or
    timeout believing the task ended for an unrelated reason.
    """
    buzzer = Buzzer(board, PORT)
    task = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)

    async def failing_write(*, state: bool) -> None:
        msg = "bus went away"
        raise TransportError(msg)

    monkeypatch.setattr(buzzer, "_set_state_locked", failing_write)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_a_beep_cancelled_during_its_on_write_ends_silent(
    firmware: FakeBridgeFirmware,
    cancellations: int,
) -> None:
    """The "on" reaches the firmware even though the task is being cancelled."""
    transport = GatedTransport(responder=firmware)
    async with Board(transport) as board:
        buzzer = Buzzer(board, PORT)
        with transport.hold(BridgeCommand.DIGITAL_WRITE, PORT, DIGITAL_HIGH) as gate:
            beep = asyncio.create_task(buzzer.beep(ENDLESS_BEEP_SECONDS))
            await gate.reached()
            await cancel_repeatedly(beep, cancellations)
            assert not beep.done()
            assert buzzer._lock.locked()
        with pytest.raises(asyncio.CancelledError):
            await beep
        assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_HIGH, DIGITAL_LOW]
        assert firmware.digital_outputs[PORT] == DIGITAL_LOW
        assert not buzzer.is_on
        assert not buzzer._lock.locked()


async def test_a_beep_cancelled_while_configuring_the_pin_ends_silent(firmware: FakeBridgeFirmware) -> None:
    transport = GatedTransport(responder=firmware)
    async with Board(transport) as board:
        buzzer = Buzzer(board, PORT)
        with transport.hold(BridgeCommand.PIN_MODE, PORT) as gate:
            beep = asyncio.create_task(buzzer.beep(ENDLESS_BEEP_SECONDS))
            await gate.reached()
            await cancel_repeatedly(beep, 1)
            assert not beep.done()
        with pytest.raises(asyncio.CancelledError):
            await beep
        assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_LOW]
        assert not buzzer.is_on


@pytest.mark.parametrize("cancelled_during_on_write", [True, False])
async def test_the_device_lock_is_held_until_the_silencing_write_is_done(
    firmware: FakeBridgeFirmware,
    cancelled_during_on_write: bool,
) -> None:
    """A queued ``on()`` is the last word; a leftover silencing write must not overtake it."""
    transport = GatedTransport(responder=firmware)
    async with Board(transport) as board:
        buzzer = Buzzer(board, PORT)
        with transport.hold(BridgeCommand.DIGITAL_WRITE, PORT, DIGITAL_LOW) as silencing:
            if cancelled_during_on_write:
                with transport.hold(BridgeCommand.DIGITAL_WRITE, PORT, DIGITAL_HIGH) as sounding:
                    beep = asyncio.create_task(buzzer.beep(ENDLESS_BEEP_SECONDS))
                    await sounding.reached()
                    await cancel_repeatedly(beep, 1)
            else:
                beep = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)
                beep.cancel()
            queued = asyncio.create_task(buzzer.on())
            await silencing.reached()

            await cancel_repeatedly(beep, 2)

            assert not beep.done()
            assert not queued.done()
            assert buzzer._lock.locked()

        with pytest.raises(asyncio.CancelledError):
            await beep
        await queued
        await settle_loop()
        assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_HIGH, DIGITAL_LOW, DIGITAL_HIGH]
        assert firmware.digital_outputs[PORT] == DIGITAL_HIGH
        assert buzzer.is_on
        assert not transport.has_interleaved_sessions()


async def test_a_beep_cancelled_twice_during_silencing_ends_silent(firmware: FakeBridgeFirmware) -> None:
    transport = GatedTransport(responder=firmware)
    async with Board(transport) as board:
        buzzer = Buzzer(board, PORT)
        with transport.hold(BridgeCommand.DIGITAL_WRITE, PORT, DIGITAL_LOW) as silencing:
            beep = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)
            beep.cancel()
            await silencing.reached()
            await cancel_repeatedly(beep, 2)
            assert not beep.done()
        with pytest.raises(asyncio.CancelledError):
            await beep
        # Immediately, with no grace period: the write finished before the task did.
        assert CommandLog(firmware).digital_writes(PORT) == [DIGITAL_HIGH, DIGITAL_LOW]
        assert not buzzer.is_on
        assert not buzzer._lock.locked()


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_silencing_survives_cancellation_while_it_waits_for_the_bus(
    board: Board,
    transport: FakeTransport,
    firmware: FakeBridgeFirmware,
    cancellations: int,
) -> None:
    buzzer = Buzzer(board, PORT)
    beep = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)
    async with transport.session():
        await cancel_repeatedly(beep, cancellations)
        assert not beep.done()
    with pytest.raises(asyncio.CancelledError):
        await beep
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW
    assert not buzzer.is_on


class AnnouncingBuzzer(Buzzer):
    """A buzzer that announces when the regular end of a beep starts switching off."""

    def __init__(self, board: Board, port: DigitalPort) -> None:
        """Create a buzzer that has not started switching off."""
        super().__init__(board, port)
        self.switching_off = asyncio.Event()

    async def _set_state_locked(self, *, state: bool) -> None:
        """Announce an "off", then drive the output as usual."""
        if not state:
            self.switching_off.set()
        await super()._set_state_locked(state=state)


async def test_a_beep_cancelled_before_its_regular_off_write_ends_silent(
    board: Board,
    transport: FakeTransport,
    firmware: FakeBridgeFirmware,
) -> None:
    """The regular end of a beep queues for the bus too, and must not be lost there."""
    buzzer = AnnouncingBuzzer(board, PORT)
    beep = await start_beeping(buzzer, SHORT_BEEP_SECONDS)
    async with transport.session():
        async with asyncio.timeout(GATE_TIMEOUT_SECONDS):
            await buzzer.switching_off.wait()
        await settle_loop()  # the off write is now queued behind our session
        await cancel_repeatedly(beep, 1)
    with pytest.raises(asyncio.CancelledError):
        await beep
    assert firmware.digital_outputs[PORT] == DIGITAL_LOW
    assert not buzzer.is_on


async def test_disconnect_cuts_running_and_queued_beeps_short(
    transport: FakeTransport,
    firmware: FakeBridgeFirmware,
) -> None:
    """A minute-long beep must not hold the shutdown of the whole board."""
    board = Board(transport)
    await board.connect()
    buzzer = Buzzer(board, DigitalPort.D2)
    running = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)
    queued = asyncio.create_task(buzzer.beep(ENDLESS_BEEP_SECONDS))
    await asyncio.sleep(0)

    async with asyncio.timeout(5.0):
        await board.disconnect()
        await asyncio.gather(running, queued)

    on_frame = bytes((BridgeCommand.DIGITAL_WRITE, DigitalPort.D2, 1, 0))
    assert firmware.commands.count(on_frame) == 1
    assert firmware.digital_outputs[DigitalPort.D2] == 0
    assert buzzer.is_closed
    with pytest.raises(DeviceClosedError):
        await buzzer.beep(1.0)


async def test_a_cancelled_close_leaves_the_buzzer_able_to_beep(board: Board, transport: FakeTransport) -> None:
    buzzer = Buzzer(board, DigitalPort.D2)
    async with transport.session():
        task = asyncio.create_task(buzzer.close())
        for _ in range(10):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    sounding = await start_beeping(buzzer, ENDLESS_BEEP_SECONDS)
    sounding.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sounding
    assert not buzzer.is_on


async def test_a_cancelled_close_does_not_undo_a_concurrent_disconnect() -> None:
    transport = GatedTransport(responder=FakeBridgeFirmware())
    board = Board(transport)
    await board.connect()
    buzzer = Buzzer(board, PORT)
    with transport.hold(BridgeCommand.DIGITAL_WRITE, PORT, DIGITAL_HIGH) as gate:
        beeping = asyncio.create_task(buzzer.beep(ENDLESS_BEEP_SECONDS))
        await gate.reached()
        closing = asyncio.create_task(buzzer.close())
        await settle_loop()
        disconnecting = asyncio.create_task(board.disconnect())
        await settle_loop()
        closing.cancel()
        await settle_loop()
    async with asyncio.timeout(GATE_TIMEOUT_SECONDS):
        await disconnecting
        await beeping
    assert buzzer.is_closed
    assert not buzzer.is_on
