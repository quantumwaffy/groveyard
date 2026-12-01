"""Smoke tests for the transport, protocol and board layers."""

from __future__ import annotations

import asyncio

import pytest

from gates import GatedTransport, cancel_repeatedly, settle_loop
from groveyard.board import Board
from groveyard.devices.base import AnalogInputDevice, DigitalOutputDevice
from groveyard.errors import (
    DeviceNotReadyError,
    NotConnectedError,
    PortInUseError,
    ProtocolError,
    TransportError,
)
from groveyard.ports import AnalogPort, DigitalPort, PinMode
from groveyard.protocol.commands import DHT_SETTLE_SECONDS, DIGITAL_LOW, ULTRASONIC_SETTLE_SECONDS, BridgeCommand
from groveyard.testing.firmware import FakeBridgeFirmware
from groveyard.transport.fake import FakeTransport


async def test_connect_performs_version_handshake(board: Board, firmware: FakeBridgeFirmware) -> None:
    assert board.is_connected
    assert str(board.firmware_version) == str(firmware.version)
    assert firmware.commands[0][0] == BridgeCommand.FIRMWARE_VERSION


async def test_operations_require_a_connection(transport: FakeTransport) -> None:
    board = Board(transport)
    with pytest.raises(NotConnectedError):
        await board.digital_read(DigitalPort.D2)


async def test_command_frames_are_four_bytes(board: Board, firmware: FakeBridgeFirmware) -> None:
    await board.set_pin_mode(DigitalPort.D4, PinMode.OUTPUT)
    assert all(len(frame) == 4 for frame in firmware.commands)
    assert firmware.pin_modes[DigitalPort.D4] == PinMode.OUTPUT


async def test_analog_read_decodes_a_16_bit_word(board: Board, firmware: FakeBridgeFirmware) -> None:
    firmware.analog_inputs[AnalogPort.A1] = 831
    assert await board.analog_read(AnalogPort.A1) == 831


async def test_write_only_commands_are_not_read_back(board: Board, transport: FakeTransport) -> None:
    before = len([event for event in transport.events if type(event).__name__ == "BusRead"])
    await board.digital_write(DigitalPort.D4, 1)
    after = len([event for event in transport.events if type(event).__name__ == "BusRead"])
    assert after == before


async def test_not_ready_sentinel_is_retried(board: Board, firmware: FakeBridgeFirmware) -> None:
    firmware.not_ready_replies = 2
    firmware.analog_inputs[AnalogPort.A0] = 512
    assert await board.analog_read(AnalogPort.A0) == 512


async def test_persistent_not_ready_surfaces_an_error(board: Board, firmware: FakeBridgeFirmware) -> None:
    firmware.not_ready_replies = 99
    with pytest.raises(DeviceNotReadyError):
        await board.analog_read(AnalogPort.A0)


async def test_wrong_echo_byte_is_a_protocol_error(board: Board, transport: FakeTransport) -> None:
    transport.queue_reply(bytes([BridgeCommand.DIGITAL_READ + 1, 1]))
    with pytest.raises(ProtocolError):
        await board.digital_read(DigitalPort.D2)


async def test_slow_commands_wait_inside_the_transaction(board: Board, transport: FakeTransport) -> None:
    await board.ultrasonic_read(DigitalPort.D5)
    await board.dht_read(DigitalPort.D6)
    assert ULTRASONIC_SETTLE_SECONDS in transport.delays
    assert DHT_SETTLE_SECONDS in transport.delays


async def test_dht_reading_is_decoded(board: Board, firmware: FakeBridgeFirmware) -> None:
    firmware.dht_readings[DigitalPort.D7] = (23.5, 61.0)
    temperature, humidity = await board.dht_read(DigitalPort.D7)
    assert temperature == pytest.approx(23.5)
    assert humidity == pytest.approx(61.0)


async def test_two_devices_cannot_share_a_port(board: Board) -> None:
    DigitalOutputDevice(board, DigitalPort.D4)
    with pytest.raises(PortInUseError):
        DigitalOutputDevice(board, DigitalPort.D4)


async def test_digital_and_analog_ports_do_not_collide(board: Board, firmware: FakeBridgeFirmware) -> None:
    """``D2`` and ``A2`` share a pin number but are different sockets."""
    output = DigitalOutputDevice(board, DigitalPort.D2)
    sensor = AnalogInputDevice(board, AnalogPort.A2)
    firmware.analog_inputs[AnalogPort.A2] = 700
    await output.on()
    assert await sensor.read_raw() == 700


async def test_concurrent_transactions_never_interleave(board: Board, transport: FakeTransport) -> None:
    async with asyncio.TaskGroup() as tasks:
        for port in (AnalogPort.A0, AnalogPort.A1, AnalogPort.A2):
            tasks.create_task(board.analog_read(port))
            tasks.create_task(board.analog_read(port))
    assert not transport.has_interleaved_sessions()


async def test_closing_an_actuator_leaves_it_off(board: Board, firmware: FakeBridgeFirmware) -> None:
    relay = DigitalOutputDevice(board, DigitalPort.D8)
    await relay.on()
    assert firmware.digital_outputs[DigitalPort.D8] == 1
    await relay.close()
    assert firmware.digital_outputs[DigitalPort.D8] == 0
    assert relay.is_closed


async def test_disconnect_shuts_actuators_down(transport: FakeTransport, firmware: FakeBridgeFirmware) -> None:
    board = Board(transport)
    await board.connect()
    relay = DigitalOutputDevice(board, DigitalPort.D3)
    await relay.on()
    await board.disconnect()
    assert firmware.digital_outputs[DigitalPort.D3] == 0
    assert not transport.is_open


async def test_cancellation_does_not_leak_the_device_lock(board: Board) -> None:
    device = DigitalOutputDevice(board, DigitalPort.D5)
    task = asyncio.create_task(device.on())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await device.on()
    assert device.is_on


async def wait_for_events(transport: FakeTransport, count: int) -> None:
    """Let the loop run until the transport has recorded ``count`` events.

    The fake suspends on every bus operation, so polling the event log interrupts
    a task genuinely in mid-transaction, instead of guessing how many scheduler
    turns a code path takes.
    """
    for _ in range(1000):
        if len(transport.events) >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"transport recorded {len(transport.events)} events, expected {count}")


async def test_a_cancelled_close_leaves_the_device_open_for_another_try(
    board: Board,
    transport: FakeTransport,
    firmware: FakeBridgeFirmware,
) -> None:
    """A cancelled shutdown must not strand an energised actuator.

    Marking the device closed here would make every later ``close()`` — and the
    board's own disconnect sweep — skip it, leaving the relay on for good.
    """
    relay = DigitalOutputDevice(board, DigitalPort.D8)
    await relay.on()
    marker = len(transport.events)

    task = asyncio.create_task(relay.close())
    await wait_for_events(transport, marker + 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not relay.is_closed
    await relay.close()
    assert relay.is_closed
    assert firmware.digital_outputs[DigitalPort.D8] == 0


async def test_a_cancelled_disconnect_still_shuts_everything_down(
    transport: FakeTransport,
    firmware: FakeBridgeFirmware,
) -> None:
    """Ctrl-C during shutdown must not leave actuators live and the bus open."""
    board = Board(transport)
    await board.connect()
    first = DigitalOutputDevice(board, DigitalPort.D3)
    second = DigitalOutputDevice(board, DigitalPort.D6)
    await first.on()
    await second.on()
    marker = len(transport.events)

    task = asyncio.create_task(board.disconnect())
    await wait_for_events(transport, marker + 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert firmware.digital_outputs[DigitalPort.D3] == 0
    assert firmware.digital_outputs[DigitalPort.D6] == 0
    assert not board.is_connected
    assert not transport.is_open


async def test_concurrent_connects_perform_one_handshake(transport: FakeTransport) -> None:
    board = Board(transport)
    async with asyncio.TaskGroup() as tasks:
        for _ in range(5):
            tasks.create_task(board.connect())
    handshakes = [frame for frame in transport.writes if frame.payload[0] == BridgeCommand.FIRMWARE_VERSION]
    assert len(handshakes) == 1
    await board.disconnect()


async def test_a_closed_transport_refuses_new_sessions(transport: FakeTransport, board: Board) -> None:
    """The fake must behave like the real transport, or tests prove the wrong thing."""
    await board.disconnect()
    with pytest.raises(TransportError):
        async with transport.session():
            pass


@pytest.mark.parametrize("cancellations", [1, 2, 3])
async def test_a_repeatedly_cancelled_disconnect_still_shuts_everything_down(
    firmware: FakeBridgeFirmware,
    cancellations: int,
) -> None:
    """One cancellation must not use up the protection: the sweep survives any number."""
    transport = GatedTransport(responder=firmware)
    board = Board(transport)
    await board.connect()
    ports = (DigitalPort.D3, DigitalPort.D6, DigitalPort.D8)
    relays = [DigitalOutputDevice(board, port) for port in ports]
    for relay in relays:
        await relay.on()

    with transport.hold(BridgeCommand.DIGITAL_WRITE, ports[0], DIGITAL_LOW) as gate:
        task = asyncio.create_task(board.disconnect())
        await gate.reached()
        await cancel_repeatedly(task, cancellations)
        assert not task.done()
        assert transport.is_open

    with pytest.raises(asyncio.CancelledError):
        await task

    assert {port: firmware.digital_outputs[port] for port in ports} == dict.fromkeys(ports, DIGITAL_LOW)
    assert all(relay.is_closed and not relay.is_on for relay in relays)
    assert not board.is_connected
    assert not transport.is_open


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_a_task_waiting_for_the_bus_is_cancelled_promptly(
    firmware: FakeBridgeFirmware,
    cancellations: int,
) -> None:
    """Only a transaction that owns the bus is uninterruptible; the queue is not."""
    transport = GatedTransport(responder=firmware)
    async with Board(transport) as board:
        with transport.hold(BridgeCommand.DHT_READ) as gate:
            reader = asyncio.create_task(board.dht_read(DigitalPort.D7))
            await gate.reached()
            waiter = asyncio.create_task(board.digital_write(DigitalPort.D4, 1))
            await settle_loop()

            await cancel_repeatedly(waiter, cancellations)

            assert waiter.cancelled()
            assert not reader.done()
        await reader
        await settle_loop()
        assert DigitalPort.D4 not in firmware.digital_outputs
        assert not any(frame[0] == BridgeCommand.DIGITAL_WRITE for frame in firmware.commands)
        await board.digital_write(DigitalPort.D4, 1)
        assert firmware.digital_outputs[DigitalPort.D4] == 1


async def test_a_bus_fault_during_a_cancelled_exchange_becomes_the_cause(firmware: FakeBridgeFirmware) -> None:
    transport = GatedTransport(responder=firmware)
    async with Board(transport) as board:
        with transport.hold(BridgeCommand.DHT_READ) as gate:
            reader = asyncio.create_task(board.dht_read(DigitalPort.D7))
            await gate.reached()
            transport.queue_reply(b"")  # the wrong length: the read fails as a bus fault
            await cancel_repeatedly(reader, 2)
            assert not reader.done()
        with pytest.raises(asyncio.CancelledError) as caught:
            await reader
        assert isinstance(caught.value.__cause__, TransportError)
        assert await board.digital_read(DigitalPort.D2) == 0


@pytest.mark.parametrize("cancels", [1, 2])
async def test_a_cancelled_connect_closes_the_bus(transport: FakeTransport, cancels: int) -> None:
    """Nobody will disconnect a board that never connected, so connect must clean up."""
    board = Board(transport)
    task = asyncio.create_task(board.connect())
    await wait_for_events(transport, 1)
    for _ in range(cancels):
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not board.is_connected
    assert not transport.is_open
    async with board:
        assert board.is_connected


async def test_a_failing_close_does_not_replace_a_cancelled_connect(
    transport: FakeTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_close() -> None:
        raise TransportError("close failed")

    monkeypatch.setattr(transport, "close", failing_close)
    task = asyncio.create_task(Board(transport).connect())
    await wait_for_events(transport, 1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_cancelled_write_that_landed_is_recorded() -> None:
    """The cache must follow the hardware, or toggle() repeats the same level."""
    firmware = FakeBridgeFirmware()
    transport = GatedTransport(responder=firmware)
    async with Board(transport) as board:
        relay = DigitalOutputDevice(board, DigitalPort.D8)
        with transport.hold(BridgeCommand.DIGITAL_WRITE, DigitalPort.D8) as gate:
            task = asyncio.create_task(relay.on())
            await gate.reached()
            task.cancel()
            await settle_loop()
            assert not task.done()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert firmware.digital_outputs[DigitalPort.D8] == 1
        assert relay.is_on
        assert await relay.toggle() is False
        assert firmware.digital_outputs[DigitalPort.D8] == 0


async def test_a_write_cancelled_before_it_was_sent_is_not_recorded() -> None:
    transport = GatedTransport(responder=FakeBridgeFirmware())
    async with Board(transport) as board:
        relay = DigitalOutputDevice(board, DigitalPort.D8)
        async with transport.session():
            task = asyncio.create_task(relay.on())
            await settle_loop()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not relay.is_on


class _TimeLimitedRelay(DigitalOutputDevice):
    """An actuator whose shutdown uses a timeout, as a user's driver may."""

    timed_out = False

    async def _shutdown_locked(self) -> None:
        try:
            async with asyncio.timeout(0.01):
                await asyncio.Event().wait()
        except TimeoutError:
            self.timed_out = True
        await super()._shutdown_locked()


async def test_a_device_shutdown_may_use_a_timeout(transport: FakeTransport) -> None:
    board = Board(transport)
    await board.connect()
    device = _TimeLimitedRelay(board, DigitalPort.D8)
    await device.on()

    async with asyncio.timeout(5.0):
        await board.disconnect()

    assert device.timed_out
    assert not device.is_on


def test_a_disconnect_caught_by_loop_teardown_still_switches_everything_off() -> None:
    """``asyncio.run`` cancels every task directly, as a second Ctrl-C does."""
    firmware = FakeBridgeFirmware()
    transport = FakeTransport(responder=firmware)
    background: set[asyncio.Task[None]] = set()
    devices: list[DigitalOutputDevice] = []

    async def main() -> None:
        board = Board(transport)
        await board.connect()
        for port in (DigitalPort.D3, DigitalPort.D6):
            devices.append(DigitalOutputDevice(board, port))
            await devices[-1].on()
        marker = len(transport.events)
        background.add(asyncio.create_task(board.disconnect()))
        await wait_for_events(transport, marker + 1)

    asyncio.run(main())

    assert firmware.digital_outputs[DigitalPort.D3] == 0
    assert firmware.digital_outputs[DigitalPort.D6] == 0
    assert all(device.is_closed for device in devices)
    assert not transport.is_open


async def test_a_failed_write_is_not_recorded(
    board: Board,
    firmware: FakeBridgeFirmware,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relay = DigitalOutputDevice(board, DigitalPort.D8)
    await relay.off()

    def fail(address: int, payload: bytes) -> None:
        raise TransportError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(firmware, "observe_write", fail)
        with pytest.raises(TransportError):
            await relay.on()
    assert not relay.is_on


def test_ultrasonic_settle_outlasts_the_firmware_echo_timeout() -> None:
    assert ULTRASONIC_SETTLE_SECONDS > 0.075


class _BrokenRelay(DigitalOutputDevice):
    """An actuator whose shutdown raises whatever the test asks for."""

    error: BaseException
    attempts = 0

    async def _shutdown_locked(self) -> None:
        self.attempts += 1
        raise self.error


@pytest.mark.parametrize(
    ("error", "attempts"),
    [(RuntimeError("bug"), 1), (TimeoutError(), 1), (asyncio.CancelledError(), 2)],
)
async def test_a_broken_device_does_not_strand_the_ones_after_it(
    transport: FakeTransport,
    firmware: FakeBridgeFirmware,
    error: BaseException,
    attempts: int,
) -> None:
    board = Board(transport)
    await board.connect()
    broken = _BrokenRelay(board, DigitalPort.D2)
    broken.error = error
    relay = DigitalOutputDevice(board, DigitalPort.D4)
    await relay.on()

    await board.disconnect()

    assert broken.attempts == attempts
    assert relay.is_closed
    assert firmware.digital_outputs[DigitalPort.D4] == 0
    assert not transport.is_open
