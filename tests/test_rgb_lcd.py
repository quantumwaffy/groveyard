"""Tests for the RGB LCD driver, against the in-memory fake transport."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from groveyard.board import Board
from groveyard.devices.rgb_lcd import (
    BACKLIGHT_ADDRESS,
    BACKLIGHT_BLUE_REGISTER,
    BACKLIGHT_GREEN_REGISTER,
    BACKLIGHT_MODE1_REGISTER,
    BACKLIGHT_MODE2_REGISTER,
    BACKLIGHT_MODE_NORMAL,
    BACKLIGHT_OFF,
    BACKLIGHT_OUTPUT_PWM,
    BACKLIGHT_OUTPUT_REGISTER,
    BACKLIGHT_RED_REGISTER,
    CLEAR_SETTLE_SECONDS,
    COLUMN_COUNT,
    COMMAND_CLEAR,
    COMMAND_DISPLAY_ON,
    COMMAND_ENTRY_MODE,
    COMMAND_REGISTER,
    COMMAND_RETURN_HOME,
    COMMAND_SECOND_ROW,
    COMMAND_TWO_LINE_MODE,
    DATA_REGISTER,
    DEFAULT_COLOR,
    TEXT_ADDRESS,
    RgbLcd,
)
from groveyard.errors import DeviceClosedError, PortInUseError, TransportError
from groveyard.ports import AnalogPort
from groveyard.testing.firmware import FakeBridgeFirmware
from groveyard.transport.fake import BusRegisterWrite, BusWait, FakeTransport

if TYPE_CHECKING:
    from collections.abc import Sequence

    from groveyard.transport.fake import BusEvent


CONFIGURE_EVENT_COUNT = 11
"""Events of one initialisation without a repaint: 4 text commands, 1 wait, 6 backlight writes."""

FIRST_BACKLIGHT_EVENT = 6
"""Position of the first backlight write in the sequence (1-based)."""

REPAINT_EVENT_COUNT = 2 + COLUMN_COUNT + 1 + COLUMN_COUNT
"""Events of one repaint: return-home, wait, top row, second-row command, bottom row."""

REINITIALISE_WAITS = [
    pytest.param(4, True, id="settle-after-clear"),
    pytest.param(CONFIGURE_EVENT_COUNT + 1, True, id="settle-after-return-home"),
]
"""Event counts at which a reinitialise is suspended inside one of its waits."""

CUT_POINTS = [
    *REINITIALISE_WAITS,
    pytest.param(1, False, id="first-text-command"),
    pytest.param(3, True, id="clear-in-flight"),
    pytest.param(FIRST_BACKLIGHT_EVENT, False, id="first-backlight-write"),
    pytest.param(CONFIGURE_EVENT_COUNT, True, id="return-home-in-flight"),
    pytest.param(CONFIGURE_EVENT_COUNT + 2, False, id="return-home-settled"),
    pytest.param(CONFIGURE_EVENT_COUNT + 10, False, id="mid-row"),
    pytest.param(CONFIGURE_EVENT_COUNT + REPAINT_EVENT_COUNT - 1, False, id="nearly-done"),
]
"""How many events of a reinitialise happen before it is interrupted, and whether
the text controller may then still be settling."""


class FailingFirmware(FakeBridgeFirmware):
    """Firmware whose bus fails register writes once a countdown runs out."""

    def __init__(self) -> None:
        super().__init__()
        self.writes_until_failure: int | None = None
        self.failing_address: int | None = None

    def observe_register_write(self, address: int, register: int, value: int) -> None:
        if address == self.failing_address:
            raise TransportError("injected controller failure")
        if self.writes_until_failure is not None:
            if self.writes_until_failure == 0:
                raise TransportError("injected bus failure")
            self.writes_until_failure -= 1
        super().observe_register_write(address, register, value)


@pytest.fixture
def firmware() -> FailingFirmware:
    """Replace the shared firmware with one that can be told to fail."""
    return FailingFirmware()


async def cancel_after_events(transport: FakeTransport, task: asyncio.Task[None], count: int) -> None:
    """Cancel ``task`` exactly when the transport has recorded ``count`` events."""
    await asyncio.sleep(0)  # let the task start, so that a count of zero is inside it
    await wait_for_events(transport, count)
    await cancel_now(transport, task, count)


async def cancel_inside_wait(lcd: RgbLcd, transport: FakeTransport, task: asyncio.Task[None], count: int) -> None:
    """Cancel ``task`` while it is suspended inside a bus-free wait.

    Holding the device lock without the bus lock means the task can only be in a
    wait: every other suspension point of the driver is inside a transaction.
    """
    await asyncio.sleep(0)
    await wait_for_events(transport, count)
    for _ in range(10):  # the transaction that sent the last command may still be closing
        if not transport._bus_lock.locked():
            break
        await asyncio.sleep(0)
    assert not transport._bus_lock.locked()
    assert lcd._lock.locked()
    await cancel_now(transport, task, count)


async def cancel_repeatedly(task: asyncio.Task[None]) -> None:
    """Cancel ``task`` on every turn of the loop until it ends as cancelled."""
    async with asyncio.timeout(1):
        while not task.done():
            task.cancel()
            await asyncio.sleep(0)
    assert task.cancelled()


async def cancel_clear_inside_its_wait(lcd: RgbLcd, transport: FakeTransport) -> int:
    """Leave a clear's settle pending, and return the event count reached."""
    before = len(transport.events)
    await cancel_inside_wait(lcd, transport, asyncio.create_task(lcd.clear()), before + 1)
    assert text_sequence(transport.events[before:]) == [("command", COMMAND_CLEAR)]
    return len(transport.events)


async def cancel_now(transport: FakeTransport, task: asyncio.Task[None], count: int) -> None:
    """Cancel ``task`` and assert that it recorded nothing more and was cancelled."""
    assert len(transport.events) == count
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(transport.events) == count


def assert_restored(events: Sequence[BusEvent], color: tuple[int, int, int], rows: tuple[str, str]) -> None:
    """Assert the events are one full initialisation followed by one repaint."""
    top, bottom = rows
    assert backlight_writes(events) == [
        (BACKLIGHT_MODE1_REGISTER, BACKLIGHT_MODE_NORMAL),
        (BACKLIGHT_MODE2_REGISTER, BACKLIGHT_MODE_NORMAL),
        (BACKLIGHT_OUTPUT_REGISTER, BACKLIGHT_OUTPUT_PWM),
        (BACKLIGHT_RED_REGISTER, color[0]),
        (BACKLIGHT_GREEN_REGISTER, color[1]),
        (BACKLIGHT_BLUE_REGISTER, color[2]),
    ]
    assert text_sequence(events) == [
        ("command", COMMAND_DISPLAY_ON),
        ("command", COMMAND_TWO_LINE_MODE),
        ("command", COMMAND_ENTRY_MODE),
        ("command", COMMAND_CLEAR),
        ("command", COMMAND_RETURN_HOME),
        *(("data", ord(character)) for character in top.ljust(COLUMN_COUNT)),
        ("command", COMMAND_SECOND_ROW),
        *(("data", ord(character)) for character in bottom.ljust(COLUMN_COUNT)),
    ]
    waits = [event for event in events if isinstance(event, BusWait)]
    assert [wait.seconds for wait in waits] == [CLEAR_SETTLE_SECONDS, CLEAR_SETTLE_SECONDS]


def shape(events: Sequence[BusEvent]) -> list[tuple[int, int, int] | float]:
    """Reduce events to register writes and the seconds of bus-free waits."""
    return [
        (event.address, event.register, event.value) if isinstance(event, BusRegisterWrite) else event.seconds
        for event in events
        if isinstance(event, BusRegisterWrite | BusWait)
    ]


def without_pending_settle(events: Sequence[BusEvent], *, pending: bool) -> Sequence[BusEvent]:
    """Assert the events open with a settle exactly if one was pending, and drop it."""
    assert (shape(events)[0] == CLEAR_SETTLE_SECONDS) is pending
    return events[1:] if pending else events


def assert_blanked_and_dark(events: Sequence[BusEvent], *, pending: bool = False) -> None:
    """Assert the events are exactly one safe shutdown: darken, clear, settle.

    A settle that was pending beforehand is served after darkening only.
    """
    assert shape(events) == [
        (BACKLIGHT_ADDRESS, BACKLIGHT_RED_REGISTER, 0),
        (BACKLIGHT_ADDRESS, BACKLIGHT_GREEN_REGISTER, 0),
        (BACKLIGHT_ADDRESS, BACKLIGHT_BLUE_REGISTER, 0),
        *([CLEAR_SETTLE_SECONDS] if pending else []),
        (TEXT_ADDRESS, COMMAND_REGISTER, COMMAND_CLEAR),
        CLEAR_SETTLE_SECONDS,
    ]


async def wait_for_events(transport: FakeTransport, count: int) -> None:
    """Let the loop run until the transport has recorded ``count`` events.

    The fake suspends on every bus operation, so polling the event log is a
    deterministic way to interrupt a task in mid-transaction without relying on
    how many scheduler turns a code path happens to take.
    """
    for _ in range(1000):
        if len(transport.events) >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"transport recorded {len(transport.events)} events, expected {count}")


def register_writes(events: Sequence[BusEvent]) -> list[BusRegisterWrite]:
    return [event for event in events if isinstance(event, BusRegisterWrite)]


def text_commands(events: Sequence[BusEvent]) -> list[int]:
    return [
        write.value
        for write in register_writes(events)
        if write.address == TEXT_ADDRESS and write.register == COMMAND_REGISTER
    ]


def displayed_characters(events: Sequence[BusEvent]) -> str:
    return "".join(
        chr(write.value)
        for write in register_writes(events)
        if write.address == TEXT_ADDRESS and write.register == DATA_REGISTER
    )


def text_sequence(events: Sequence[BusEvent]) -> list[tuple[str, int]]:
    return [
        ("command" if write.register == COMMAND_REGISTER else "data", write.value)
        for write in register_writes(events)
        if write.address == TEXT_ADDRESS
    ]


def backlight_writes(events: Sequence[BusEvent]) -> list[tuple[int, int]]:
    return [(write.register, write.value) for write in register_writes(events) if write.address == BACKLIGHT_ADDRESS]


async def test_initialise_configures_both_controllers(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    before = len(transport.events)

    await lcd.initialise()

    assert text_commands(transport.events[before:]) == [
        COMMAND_DISPLAY_ON,
        COMMAND_TWO_LINE_MODE,
        COMMAND_ENTRY_MODE,
        COMMAND_CLEAR,
    ]
    assert backlight_writes(transport.events[before:]) == [
        (BACKLIGHT_MODE1_REGISTER, BACKLIGHT_MODE_NORMAL),
        (BACKLIGHT_MODE2_REGISTER, BACKLIGHT_MODE_NORMAL),
        (BACKLIGHT_OUTPUT_REGISTER, BACKLIGHT_OUTPUT_PWM),
        (BACKLIGHT_RED_REGISTER, DEFAULT_COLOR[0]),
        (BACKLIGHT_GREEN_REGISTER, DEFAULT_COLOR[1]),
        (BACKLIGHT_BLUE_REGISTER, DEFAULT_COLOR[2]),
    ]
    assert CLEAR_SETTLE_SECONDS in transport.delays


async def test_initialise_is_idempotent(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    after_first = len(transport.events)

    await lcd.initialise()

    assert len(transport.events) == after_first


async def test_first_use_initialises_lazily(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)

    await lcd.write_lines("hi")
    await lcd.write_lines("again")

    assert text_commands(transport.events).count(COMMAND_DISPLAY_ON) == 1
    assert text_commands(transport.events).count(COMMAND_TWO_LINE_MODE) == 1


async def test_write_lines_paints_both_rows(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    before = len(transport.events)

    await lcd.write_lines("hello", "world")

    sequence = text_sequence(transport.events[before:])
    assert sequence[0] == ("command", COMMAND_RETURN_HOME)
    assert sequence[1 + COLUMN_COUNT] == ("command", COMMAND_SECOND_ROW)
    assert displayed_characters(transport.events[before:]) == "hello".ljust(COLUMN_COUNT) + "world".ljust(COLUMN_COUNT)
    assert lcd.rows == ("hello", "world")
    assert lcd.text == "hello\nworld"


async def test_write_lines_blanks_the_bottom_row_by_default(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("first", "second")
    before = len(transport.events)

    await lcd.write_lines("only")

    assert displayed_characters(transport.events[before:]) == "only".ljust(COLUMN_COUNT) + " " * COLUMN_COUNT
    assert lcd.rows == ("only", "")


async def test_write_lines_truncates_and_substitutes_unprintable_characters(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    before = len(transport.events)

    await lcd.write_lines("0123456789ABCDEFGHI", "21°C\tok")

    assert lcd.rows == ("0123456789ABCDEF", "21?C?ok")
    assert displayed_characters(transport.events[before:]) == "0123456789ABCDEF" + "21?C?ok".ljust(COLUMN_COUNT)


async def test_write_text_splits_on_newlines(board: Board) -> None:
    lcd = RgbLcd(board)

    await lcd.write_text("hello\nworld")

    assert lcd.rows == ("hello", "world")


async def test_write_text_wraps_at_the_display_width(board: Board) -> None:
    lcd = RgbLcd(board)

    await lcd.write_text("A" * (COLUMN_COUNT + 4))

    assert lcd.rows == ("A" * COLUMN_COUNT, "AAAA")


async def test_write_text_drops_rows_that_do_not_fit(board: Board) -> None:
    lcd = RgbLcd(board)

    await lcd.write_text("one\ntwo\nthree")

    assert lcd.rows == ("one", "two")


async def test_clear_waits_the_documented_settle(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("stale", "text")
    before = len(transport.events)
    delays_before = len(transport.delays)

    await lcd.clear()

    assert text_commands(transport.events[before:]) == [COMMAND_CLEAR]
    assert transport.delays[delays_before:] == [CLEAR_SETTLE_SECONDS]
    assert lcd.rows == ("", "")
    assert lcd.text == "\n"


async def test_set_color_writes_the_pwm_registers(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    before = len(transport.events)

    await lcd.set_color(10, 20, 30)

    assert backlight_writes(transport.events[before:]) == [
        (BACKLIGHT_RED_REGISTER, 10),
        (BACKLIGHT_GREEN_REGISTER, 20),
        (BACKLIGHT_BLUE_REGISTER, 30),
    ]
    assert lcd.color == (10, 20, 30)


@pytest.mark.parametrize(
    ("red", "green", "blue"),
    [(-1, 0, 0), (256, 0, 0), (0, -1, 0), (0, 300, 0), (0, 0, -5), (0, 0, 256)],
)
async def test_set_color_rejects_out_of_range_channels(
    board: Board,
    transport: FakeTransport,
    red: int,
    green: int,
    blue: int,
) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    before = len(transport.events)

    with pytest.raises(ValueError, match=r"must be in 0\.\.255"):
        await lcd.set_color(red, green, blue)

    assert transport.events[before:] == []
    assert lcd.color == DEFAULT_COLOR


async def test_concurrent_writes_to_one_display_serialize(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    before = len(transport.events)
    first = "A" * COLUMN_COUNT + "B" * COLUMN_COUNT
    second = "C" * COLUMN_COUNT + "D" * COLUMN_COUNT

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(lcd.write_lines("A" * COLUMN_COUNT, "B" * COLUMN_COUNT))
        tasks.create_task(lcd.write_lines("C" * COLUMN_COUNT, "D" * COLUMN_COUNT))

    painted = displayed_characters(transport.events[before:])
    assert painted in (first + second, second + first)
    assert not transport.has_interleaved_sessions()


async def test_concurrent_first_use_initialises_only_once(
    board: Board,
    transport: FakeTransport,
) -> None:
    # Lazy initialisation is a check-then-act on cached state spanning two
    # transactions: only the device lock keeps both tasks from configuring the
    # controllers.
    lcd = RgbLcd(board)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(lcd.write_lines("one"))
        tasks.create_task(lcd.write_lines("two"))

    assert text_commands(transport.events).count(COMMAND_DISPLAY_ON) == 1
    assert text_commands(transport.events).count(COMMAND_TWO_LINE_MODE) == 1


async def test_lcd_traffic_does_not_interleave_with_bridged_traffic(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(lcd.write_lines("bus", "shared"))
        tasks.create_task(board.analog_read(AnalogPort.A0))
        tasks.create_task(board.analog_read(AnalogPort.A1))

    assert not transport.has_interleaved_sessions()


async def test_cancelled_write_leaves_the_device_usable(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    before = len(transport.events)

    task = asyncio.create_task(lcd.write_lines("cancelled", "row"))
    await wait_for_events(transport, before + 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The write really was interrupted in flight: it had opened its transaction and
    # sent the cursor command, but no character reached the panel.
    assert text_commands(transport.events[before:]) == [COMMAND_RETURN_HOME]
    assert displayed_characters(transport.events[before:]) == ""
    assert lcd.rows == ("", "")
    await lcd.write_lines("recovered", "row")
    assert lcd.rows == ("recovered", "row")
    painted = displayed_characters(transport.events[before:])
    assert painted.count("recovered") == 1
    assert "cancelled" not in painted


async def test_close_clears_the_display_and_darkens_the_backlight(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(200, 100, 50)
    await lcd.write_lines("bye", "now")
    before = len(transport.events)

    await lcd.close()

    assert text_commands(transport.events[before:]) == [COMMAND_CLEAR]
    assert backlight_writes(transport.events[before:]) == [
        (BACKLIGHT_RED_REGISTER, 0),
        (BACKLIGHT_GREEN_REGISTER, 0),
        (BACKLIGHT_BLUE_REGISTER, 0),
    ]
    assert lcd.rows == ("", "")
    assert lcd.color == BACKLIGHT_OFF
    assert lcd.is_closed


async def test_closing_an_untouched_display_touches_the_bus_not_at_all(
    board: Board,
    transport: FakeTransport,
) -> None:
    """An uninitialised panel is blank and dark already, so closing has nothing to do.

    Initialising it in order to blank it would switch the display on for one
    transaction and cost two controller settles on the shared bus.
    """
    lcd = RgbLcd(board)
    before = len(transport.events)

    await lcd.close()

    assert transport.events[before:] == []
    assert lcd.color == BACKLIGHT_OFF
    assert lcd.is_closed


async def test_disconnect_darkens_the_backlight(transport: FakeTransport) -> None:
    board = Board(transport)
    await board.connect()
    lcd = RgbLcd(board)
    await lcd.set_color(255, 0, 0)

    await board.disconnect()

    assert lcd.is_closed
    assert backlight_writes(transport.events)[-3:] == [
        (BACKLIGHT_RED_REGISTER, 0),
        (BACKLIGHT_GREEN_REGISTER, 0),
        (BACKLIGHT_BLUE_REGISTER, 0),
    ]


async def test_using_a_closed_display_is_an_error(board: Board) -> None:
    lcd = RgbLcd(board)
    await lcd.close()

    with pytest.raises(DeviceClosedError):
        await lcd.write_lines("nope")
    with pytest.raises(DeviceClosedError):
        await lcd.set_color(1, 2, 3)
    with pytest.raises(DeviceClosedError):
        await lcd.clear()


async def test_two_displays_cannot_share_the_i2c_port(board: Board) -> None:
    lcd = RgbLcd(board)

    with pytest.raises(PortInUseError):
        RgbLcd(board)

    await lcd.close()
    RgbLcd(board)


@pytest.mark.parametrize("rows", [("hello", "world"), ("top", ""), ("", "bottom")])
async def test_reinitialise_resends_the_sequence_and_restores_the_panel(
    board: Board,
    transport: FakeTransport,
    rows: tuple[str, str],
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines(*rows)
    before = len(transport.events)

    await lcd.reinitialise()

    sequence = transport.events[before:]
    assert_restored(sequence, (10, 20, 30), rows)
    assert len(sequence) == CONFIGURE_EVENT_COUNT + REPAINT_EVENT_COUNT
    assert lcd.rows == rows
    assert lcd.color == (10, 20, 30)
    after = len(transport.events)
    await lcd.initialise()
    assert len(transport.events) == after


async def test_reinitialise_of_a_blank_panel_does_not_repaint(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("gone", "soon")
    await lcd.clear()
    before = len(transport.events)

    await lcd.reinitialise()

    events = transport.events[before:]
    assert text_commands(events) == [COMMAND_DISPLAY_ON, COMMAND_TWO_LINE_MODE, COMMAND_ENTRY_MODE, COMMAND_CLEAR]
    assert displayed_characters(events) == ""
    assert backlight_writes(events)[-3:] == [
        (BACKLIGHT_RED_REGISTER, 10),
        (BACKLIGHT_GREEN_REGISTER, 20),
        (BACKLIGHT_BLUE_REGISTER, 30),
    ]
    assert len(events) == CONFIGURE_EVENT_COUNT


async def test_reinitialise_of_a_fresh_panel_is_the_first_initialisation(
    board: Board,
    transport: FakeTransport,
) -> None:
    reference = RgbLcd(board)
    start = len(transport.events)
    await reference.initialise()
    expected = shape(transport.events[start:])
    await reference.close()
    lcd = RgbLcd(board)
    before = len(transport.events)

    await lcd.reinitialise()

    assert shape(transport.events[before:]) == expected
    assert len(expected) == CONFIGURE_EVENT_COUNT
    await lcd.initialise()
    assert len(transport.events) == before + CONFIGURE_EVENT_COUNT


@pytest.mark.parametrize(("cut", "pending"), CUT_POINTS)
async def test_cancelled_reinitialise_is_completed_by_the_next_operation(
    board: Board,
    transport: FakeTransport,
    cut: int,
    pending: bool,
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    await cancel_after_events(transport, asyncio.create_task(lcd.reinitialise()), before + cut)

    assert not lcd._lock.locked()
    assert lcd.rows == ("hello", "world")
    assert lcd.color == (10, 20, 30)
    resumed = len(transport.events)
    await lcd.initialise()
    assert_restored(
        without_pending_settle(transport.events[resumed:], pending=pending), (10, 20, 30), ("hello", "world")
    )
    assert not transport.has_interleaved_sessions()


@pytest.mark.parametrize(
    ("failing_write", "pending"),
    [(0, False), (3, True), (4, False), (9, False), (10, True), (21, False)],
)
async def test_failed_reinitialise_is_completed_by_the_next_operation(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
    failing_write: int,
    pending: bool,
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("hello", "world")

    firmware.writes_until_failure = failing_write
    with pytest.raises(TransportError):
        await lcd.reinitialise()
    firmware.writes_until_failure = None

    assert not lcd._lock.locked()
    assert lcd.rows == ("hello", "world")
    assert lcd.color == (10, 20, 30)
    resumed = len(transport.events)
    await lcd.initialise()
    assert_restored(
        without_pending_settle(transport.events[resumed:], pending=pending), (10, 20, 30), ("hello", "world")
    )


async def test_set_color_after_a_cancelled_reinitialise_restores_the_text(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)
    cut = before + FIRST_BACKLIGHT_EVENT
    await cancel_after_events(transport, asyncio.create_task(lcd.reinitialise()), cut)
    resumed = len(transport.events)

    await lcd.set_color(1, 2, 3)

    events = transport.events[resumed:]
    assert_restored(events[:-3], DEFAULT_COLOR, ("hello", "world"))
    assert backlight_writes(events)[-3:] == [
        (BACKLIGHT_RED_REGISTER, 1),
        (BACKLIGHT_GREEN_REGISTER, 2),
        (BACKLIGHT_BLUE_REGISTER, 3),
    ]


@pytest.mark.parametrize(("cut", "pending"), CUT_POINTS)
async def test_close_after_an_interrupted_reinitialise_darkens_the_panel(
    board: Board,
    transport: FakeTransport,
    cut: int,
    pending: bool,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)
    await cancel_after_events(transport, asyncio.create_task(lcd.reinitialise()), before + cut)
    interrupted = len(transport.events)

    await lcd.close()

    assert_blanked_and_dark(transport.events[interrupted:], pending=pending)
    assert lcd.is_closed
    assert lcd.color == BACKLIGHT_OFF


@pytest.mark.parametrize("cut", [FIRST_BACKLIGHT_EVENT, CONFIGURE_EVENT_COUNT - 1])
async def test_close_after_an_interrupted_first_initialisation_darkens_the_panel(
    board: Board,
    transport: FakeTransport,
    cut: int,
) -> None:
    lcd = RgbLcd(board)
    before = len(transport.events)
    await cancel_after_events(transport, asyncio.create_task(lcd.initialise()), before + cut)
    interrupted = len(transport.events)

    await lcd.close()

    assert_blanked_and_dark(transport.events[interrupted:])
    assert lcd.is_closed
    assert lcd.color == BACKLIGHT_OFF


async def test_close_after_a_failed_first_backlight_write_darkens_the_panel(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
) -> None:
    # A write reported as failed may still have reached the controller, so the
    # panel has to count as touched from the attempt on.
    lcd = RgbLcd(board)
    firmware.writes_until_failure = FIRST_BACKLIGHT_EVENT - 2  # the settle in between is not a write
    with pytest.raises(TransportError):
        await lcd.initialise()
    firmware.writes_until_failure = None
    failed = len(transport.events)

    await lcd.close()

    assert_blanked_and_dark(transport.events[failed:])


async def test_a_missing_display_closes_silently(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
) -> None:
    lcd = RgbLcd(board)
    firmware.writes_until_failure = 0
    with pytest.raises(TransportError):
        await lcd.initialise()
    failed = len(transport.events)

    await lcd.close()

    assert transport.events[failed:] == []
    assert lcd.is_closed


async def test_reinitialising_a_closed_display_is_an_error(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello")
    await lcd.close()
    before = len(transport.events)

    with pytest.raises(DeviceClosedError):
        await lcd.reinitialise()

    assert transport.events[before:] == []


@pytest.mark.parametrize("reinitialise_first", [True, False])
async def test_concurrent_reinitialise_and_write_serialize(
    board: Board,
    transport: FakeTransport,
    reinitialise_first: bool,
) -> None:
    old = ("A" * COLUMN_COUNT, "B" * COLUMN_COUNT)
    new = ("C" * COLUMN_COUNT, "D" * COLUMN_COUNT)
    lcd = RgbLcd(board)
    await lcd.write_lines(*old)
    before = len(transport.events)

    async with asyncio.TaskGroup() as tasks:
        if reinitialise_first:
            tasks.create_task(lcd.reinitialise())
            tasks.create_task(lcd.write_lines(*new))
        else:
            tasks.create_task(lcd.write_lines(*new))
            tasks.create_task(lcd.reinitialise())

    # Whichever runs first, the reinitialise restores the rows current at that
    # moment, and the panel ends up showing the new text.
    restored = old if reinitialise_first else new
    painted = displayed_characters(transport.events[before:])
    assert painted == "".join(restored + new)
    configure = [COMMAND_DISPLAY_ON, COMMAND_TWO_LINE_MODE, COMMAND_ENTRY_MODE, COMMAND_CLEAR]
    paint = [COMMAND_RETURN_HOME, COMMAND_SECOND_ROW]
    expected = [*configure, *paint, *paint] if reinitialise_first else [*paint, *configure, *paint]
    assert text_commands(transport.events[before:]) == expected
    assert lcd.rows == new
    assert not transport.has_interleaved_sessions()


async def test_a_bridged_task_can_run_while_reinitialise_waits(
    board: Board,
    transport: FakeTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)
    record_wait = transport.wait
    bridged_sessions: list[int] = []

    async def wait_with_bridged_traffic(seconds: float) -> None:
        # A complete bridged transaction, from another task, before this wait
        # returns. A wait taken with the bus lock held would time out here; one
        # taken as a session settle would never get here, failing the count below.
        await record_wait(seconds)
        async with asyncio.timeout(1):
            await asyncio.create_task(board.analog_read(AnalogPort.A0))
        bridged_sessions.append(transport.session_count)

    monkeypatch.setattr(transport, "wait", wait_with_bridged_traffic)
    await lcd.reinitialise()

    assert len(bridged_sessions) == 2
    assert all(transport.events_of(session) for session in bridged_sessions)
    assert not transport.has_interleaved_sessions()
    lcd_events = [event for event in transport.events[before:] if isinstance(event, BusRegisterWrite | BusWait)]
    assert_restored(lcd_events, DEFAULT_COLOR, ("hello", "world"))


@pytest.mark.parametrize(("cut", "pending"), REINITIALISE_WAITS)
async def test_reinitialise_cancelled_inside_a_wait_is_completed_by_the_next_operation(
    board: Board,
    transport: FakeTransport,
    cut: int,
    pending: bool,
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    await cancel_inside_wait(lcd, transport, asyncio.create_task(lcd.reinitialise()), before + cut)

    assert not lcd._lock.locked()
    assert lcd.rows == ("hello", "world")
    assert lcd.color == (10, 20, 30)
    resumed = len(transport.events)
    await lcd.initialise()
    assert_restored(
        without_pending_settle(transport.events[resumed:], pending=pending), (10, 20, 30), ("hello", "world")
    )


async def test_write_cancelled_inside_its_wait_keeps_the_cached_rows(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    await cancel_inside_wait(lcd, transport, asyncio.create_task(lcd.write_lines("lost")), before + 1)

    assert text_sequence(transport.events[before:]) == [("command", COMMAND_RETURN_HOME)]
    assert not lcd._lock.locked()
    assert lcd.rows == ("hello", "world")
    await lcd.write_lines("next")
    assert lcd.rows == ("next", "")


async def test_reinitialise_after_a_clear_cancelled_in_its_wait_settles_first_and_keeps_it_blank(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("erased", "text")

    resumed = await cancel_clear_inside_its_wait(lcd, transport)

    assert not lcd._lock.locked()
    assert lcd.rows == ("", "")
    await lcd.reinitialise()
    sequence = without_pending_settle(transport.events[resumed:], pending=True)
    assert text_commands(sequence) == [COMMAND_DISPLAY_ON, COMMAND_TWO_LINE_MODE, COMMAND_ENTRY_MODE, COMMAND_CLEAR]
    assert displayed_characters(sequence) == ""
    assert len(sequence) == CONFIGURE_EVENT_COUNT


@pytest.mark.parametrize("operation", ["write", "clear"])
async def test_a_pending_settle_is_served_once_before_the_next_text_operation(
    board: Board,
    transport: FakeTransport,
    operation: str,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("erased", "text")
    resumed = await cancel_clear_inside_its_wait(lcd, transport)

    for pending in (True, False):
        if operation == "write":
            await lcd.write_lines("next")
            expected, count = COMMAND_RETURN_HOME, REPAINT_EVENT_COUNT
        else:
            await lcd.clear()
            expected, count = COMMAND_CLEAR, 2
        sequence = without_pending_settle(transport.events[resumed:], pending=pending)
        assert shape(sequence)[:2] == [(TEXT_ADDRESS, COMMAND_REGISTER, expected), CLEAR_SETTLE_SECONDS]
        assert len(sequence) == count
        resumed = len(transport.events)


async def test_a_pending_settle_is_served_after_darkening_on_close(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("erased", "text")
    resumed = await cancel_clear_inside_its_wait(lcd, transport)

    await lcd.close()

    assert_blanked_and_dark(transport.events[resumed:], pending=True)


async def test_set_color_does_not_serve_a_pending_settle(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("erased", "text")
    resumed = await cancel_clear_inside_its_wait(lcd, transport)

    await lcd.set_color(1, 2, 3)

    assert shape(transport.events[resumed:]) == [
        (BACKLIGHT_ADDRESS, BACKLIGHT_RED_REGISTER, 1),
        (BACKLIGHT_ADDRESS, BACKLIGHT_GREEN_REGISTER, 2),
        (BACKLIGHT_ADDRESS, BACKLIGHT_BLUE_REGISTER, 3),
    ]
    resumed = len(transport.events)
    await lcd.write_lines("next")
    without_pending_settle(transport.events[resumed:], pending=True)


async def test_a_pending_settle_survives_cancellation_of_the_wait_serving_it(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("erased", "text")
    resumed = await cancel_clear_inside_its_wait(lcd, transport)

    for operation in (lcd.write_lines("lost"), lcd.reinitialise()):
        await cancel_inside_wait(lcd, transport, asyncio.create_task(operation), resumed)

    # Cancelled before its first command, the reinitialise is still owed.
    await lcd.initialise()
    sequence = without_pending_settle(transport.events[resumed:], pending=True)
    assert text_commands(sequence) == [COMMAND_DISPLAY_ON, COMMAND_TWO_LINE_MODE, COMMAND_ENTRY_MODE, COMMAND_CLEAR]
    assert len(sequence) == CONFIGURE_EVENT_COUNT


@pytest.mark.parametrize("turns", [1, 2, 3])
async def test_a_clear_cancelled_while_being_sent_lands_and_is_cached(
    board: Board,
    transport: FakeTransport,
    turns: int,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("erased", "text")
    before = len(transport.events)
    task = asyncio.create_task(lcd.clear())
    for _ in range(turns):
        await asyncio.sleep(0)
    assert transport._bus_lock.locked()

    await cancel_repeatedly(task)

    # The command went out and the cache followed it; the wait itself was not run.
    assert shape(transport.events[before:]) == [(TEXT_ADDRESS, COMMAND_REGISTER, COMMAND_CLEAR)]
    assert lcd.rows == ("", "")
    assert not lcd._lock.locked()
    assert not transport._bus_lock.locked()
    resumed = len(transport.events)
    await lcd.write_lines("next")
    without_pending_settle(transport.events[resumed:], pending=True)


async def test_a_failing_clear_cancelled_while_being_sent_keeps_the_rows(
    board: Board,
    firmware: FailingFirmware,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("still", "here")
    firmware.failing_address = TEXT_ADDRESS
    task = asyncio.create_task(lcd.clear())
    await asyncio.sleep(0)

    await cancel_repeatedly(task)
    firmware.failing_address = None

    assert lcd.rows == ("still", "here")
    assert not lcd._lock.locked()


@pytest.mark.parametrize("operation", ["clear", "set_color", "close"])
async def test_waiting_for_the_bus_stays_cancellable(
    board: Board,
    transport: FakeTransport,
    operation: str,
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    async with transport.session():
        work = {"clear": lcd.clear, "set_color": lambda: lcd.set_color(1, 2, 3), "close": lcd.close}[operation]
        task = asyncio.create_task(work())
        await asyncio.sleep(0)
        assert lcd._lock.locked()
        await cancel_repeatedly(task)

    assert transport.events[before:] == []
    assert lcd.rows == ("hello", "world")
    assert lcd.color == (10, 20, 30)
    assert not lcd.is_closed


async def test_failed_clear_keeps_the_cached_rows(
    board: Board,
    firmware: FailingFirmware,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("still", "here")
    firmware.failing_address = TEXT_ADDRESS
    with pytest.raises(TransportError):
        await lcd.clear()
    firmware.failing_address = None

    assert lcd.rows == ("still", "here")


async def test_close_darkens_before_clearing_and_lets_the_controller_settle(
    board: Board,
    transport: FakeTransport,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    await lcd.close()

    assert_blanked_and_dark(transport.events[before:])


async def test_close_with_a_failing_text_controller_is_dark(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    firmware.failing_address = TEXT_ADDRESS
    with pytest.raises(TransportError):
        await lcd.close()
    firmware.failing_address = None

    assert backlight_writes(transport.events[before:]) == [
        (BACKLIGHT_RED_REGISTER, 0),
        (BACKLIGHT_GREEN_REGISTER, 0),
        (BACKLIGHT_BLUE_REGISTER, 0),
    ]
    assert lcd.color == BACKLIGHT_OFF
    assert lcd.rows == ("hello", "world")
    assert lcd.is_closed


async def test_close_with_a_failing_backlight_still_clears_and_stays_truthful(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    firmware.failing_address = BACKLIGHT_ADDRESS
    with pytest.raises(TransportError):
        await lcd.close()
    firmware.failing_address = None

    assert text_commands(transport.events[before:]) == [COMMAND_CLEAR]
    assert lcd.color == (10, 20, 30)
    assert lcd.rows == ("", "")
    assert lcd.is_closed


@pytest.mark.parametrize(
    ("cut", "completed", "color", "rows"),
    [
        pytest.param(0, 3, BACKLIGHT_OFF, ("hello", "world"), id="darkening-starts"),
        pytest.param(1, 3, BACKLIGHT_OFF, ("hello", "world"), id="while-darkening"),
        pytest.param(3, 3, BACKLIGHT_OFF, ("hello", "world"), id="before-clear"),
        pytest.param(4, 4, BACKLIGHT_OFF, ("", ""), id="clear-sent"),
    ],
)
async def test_cancelled_close_is_truthful_and_can_be_retried(
    board: Board,
    transport: FakeTransport,
    cut: int,
    completed: int,
    color: tuple[int, int, int],
    rows: tuple[str, str],
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    task = asyncio.create_task(lcd.close())
    await asyncio.sleep(0)
    await wait_for_events(transport, before + cut)
    await cancel_repeatedly(task)

    assert len(transport.events) == before + completed
    assert not lcd.is_closed
    assert not lcd._lock.locked()
    assert lcd.color == color
    assert lcd.rows == rows
    retried = len(transport.events)
    await lcd.close()
    assert_blanked_and_dark(transport.events[retried:], pending=rows == ("", ""))
    assert lcd.is_closed


@pytest.mark.parametrize("failing_write", [0, 1, 2])
async def test_failed_set_color_keeps_the_cached_color(
    board: Board,
    firmware: FailingFirmware,
    failing_write: int,
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    firmware.writes_until_failure = failing_write
    with pytest.raises(TransportError):
        await lcd.set_color(1, 2, 3)
    firmware.writes_until_failure = None

    assert lcd.color == (10, 20, 30)


@pytest.mark.parametrize("cut", [0, 1, 2, 3])
async def test_set_color_cancelled_while_being_sent_leaves_cache_and_panel_agreeing(
    board: Board,
    transport: FakeTransport,
    cut: int,
) -> None:
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    before = len(transport.events)
    task = asyncio.create_task(lcd.set_color(1, 2, 3))
    await asyncio.sleep(0)
    await wait_for_events(transport, before + cut)

    await cancel_repeatedly(task)

    assert backlight_writes(transport.events[before:]) == [
        (BACKLIGHT_RED_REGISTER, 1),
        (BACKLIGHT_GREEN_REGISTER, 2),
        (BACKLIGHT_BLUE_REGISTER, 3),
    ]
    assert lcd.color == (1, 2, 3)
    assert not lcd._lock.locked()
    assert not transport._bus_lock.locked()


async def test_painting_the_rows_stays_cancellable(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)

    await cancel_after_events(transport, asyncio.create_task(lcd.write_lines("lost")), before + 5)

    assert lcd.rows == ("hello", "world")


@pytest.mark.parametrize("cut", [0, 3, FIRST_BACKLIGHT_EVENT, CONFIGURE_EVENT_COUNT + 1, CONFIGURE_EVENT_COUNT + 10])
async def test_disconnect_during_reinitialise_ends_closed_and_dark(
    board: Board,
    transport: FakeTransport,
    cut: int,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)
    task = asyncio.create_task(lcd.reinitialise())
    await asyncio.sleep(0)
    await wait_for_events(transport, before + cut)
    assert not task.done()

    await board.disconnect()
    await task

    assert lcd.is_closed
    assert lcd.color == BACKLIGHT_OFF
    shutdown_event_count = 5
    events = transport.events[before:]
    assert_restored(events[:-shutdown_event_count], DEFAULT_COLOR, ("hello", "world"))
    assert_blanked_and_dark(events[-shutdown_event_count:])
    assert not transport.has_interleaved_sessions()


async def test_cancelling_a_queued_reinitialise_changes_nothing(board: Board, transport: FakeTransport) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("hello", "world")
    before = len(transport.events)
    writer = asyncio.create_task(lcd.write_lines("new", "text"))
    queued = asyncio.create_task(lcd.reinitialise())
    await wait_for_events(transport, before + 1)
    assert lcd._lock.locked()

    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    await writer

    assert lcd.rows == ("new", "text")
    assert len(transport.events) - before == REPAINT_EVENT_COUNT
    settled = len(transport.events)
    await lcd.initialise()
    assert len(transport.events) == settled


@pytest.mark.parametrize("failing_write", [0, 1, 2])
async def test_a_failed_operation_makes_the_next_one_restore_the_panel(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
    failing_write: int,
) -> None:
    """A torn colour must not outlive the failure that caused it."""
    lcd = RgbLcd(board)
    await lcd.set_color(10, 20, 30)
    await lcd.write_lines("kept", "text")
    firmware.writes_until_failure = failing_write
    with pytest.raises(TransportError):
        await lcd.set_color(1, 2, 3)
    firmware.writes_until_failure = None
    before = len(transport.events)

    await lcd.initialise()

    assert_restored(transport.events[before:], (10, 20, 30), ("kept", "text"))


async def test_closing_after_a_first_initialisation_cancelled_in_its_settle_waits_it_out(
    board: Board,
    transport: FakeTransport,
) -> None:
    """The port is free again after close, and the next driver cannot know to wait."""
    lcd = RgbLcd(board)
    before = len(transport.events)
    await cancel_inside_wait(lcd, transport, asyncio.create_task(lcd.initialise()), before + 4)
    marker = len(transport.events)

    await lcd.close()

    assert shape(transport.events[marker:]) == [CLEAR_SETTLE_SECONDS]


async def test_closing_settles_the_controller_even_if_the_clear_fails(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
) -> None:
    lcd = RgbLcd(board)
    await lcd.initialise()
    firmware.failing_address = TEXT_ADDRESS

    with pytest.raises(TransportError):
        await lcd.close()

    assert shape(transport.events)[-1] == CLEAR_SETTLE_SECONDS
    assert lcd.is_closed


@pytest.mark.parametrize(
    ("operation", "cancelled"),
    [("clear", False), ("write", False), ("color", False), ("clear", True), ("color", True)],
)
async def test_any_failed_operation_distrusts_the_panel(
    board: Board,
    transport: FakeTransport,
    firmware: FailingFirmware,
    operation: str,
    cancelled: bool,
) -> None:
    lcd = RgbLcd(board)
    await lcd.write_lines("kept", "text")
    firmware.writes_until_failure = 0
    run = {
        "clear": lcd.clear,
        "write": lambda: lcd.write_lines("new"),
        "color": lambda: lcd.set_color(1, 2, 3),
    }[operation]
    task = asyncio.create_task(run())
    if cancelled:
        await asyncio.sleep(0)
        while not transport._bus_lock.locked():  # noqa: ASYNC110 - one or two turns
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else TransportError):
        await task
    firmware.writes_until_failure = None
    before = len(transport.events)

    await lcd.initialise()

    assert text_commands(transport.events[before:])[:2] == [COMMAND_DISPLAY_ON, COMMAND_TWO_LINE_MODE]
