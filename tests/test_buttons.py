import queue
import sys
import threading
import time
import types
from dataclasses import dataclass
from enum import Enum

import pytest

from inkypull.buttons import GpioButtons, NoButtons

MS = 1_000_000
FALLING, RISING = "falling", "rising"


@dataclass
class Event:
    line_offset: int
    event_type: str
    timestamp_ns: int


class FakeRequest:
    def __init__(self):
        self.batches: queue.Queue = queue.Queue()
        self.released = False

    def wait_edge_events(self, timeout):
        try:
            self._next = self.batches.get(timeout=0.02)
        except queue.Empty:
            return False
        return True

    def read_edge_events(self):
        return self._next

    def release(self):
        self.released = True


@pytest.fixture
def gpio(monkeypatch):
    """Fake `gpiod` + `gpiodevice` modules; returns the request the buttons will use."""
    request = FakeRequest()

    class Chip:
        def line_offset_from_id(self, pin):
            return pin

        def request_lines(self, consumer, config):
            self.config = config
            return request

    gpiod = types.ModuleType("gpiod")
    gpiod.LineSettings = lambda **kw: kw
    gpiod.EdgeEvent = types.SimpleNamespace(
        Type=types.SimpleNamespace(FALLING_EDGE=FALLING, RISING_EDGE=RISING)
    )
    line = types.ModuleType("gpiod.line")
    for name in ("Bias", "Direction", "Edge"):
        setattr(line, name, Enum(name, {"PULL_UP": 1, "INPUT": 1, "BOTH": 1}))
    gpiod.line = line
    gpiodevice = types.ModuleType("gpiodevice")
    gpiodevice.find_chip_by_platform = Chip
    monkeypatch.setitem(sys.modules, "gpiod", gpiod)
    monkeypatch.setitem(sys.modules, "gpiod.line", line)
    monkeypatch.setitem(sys.modules, "gpiodevice", gpiodevice)
    return request


@pytest.fixture
def presses(gpio):
    """Started GpioButtons (A=5, B=6, long press 1s) plus the queue of reported presses."""
    seen: queue.Queue = queue.Queue()
    buttons = GpioButtons({"A": 5, "B": 6}, long_press=1.0)
    buttons.start(lambda name, long: seen.put((name, long)))
    yield gpio, seen
    buttons.close()


def _send(request, *events):
    request.batches.put(list(events))


def test_no_buttons_is_a_no_op():
    b = NoButtons()
    b.start(lambda *_: None)
    b.close()


def test_missing_gpiod_gives_plain_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "gpiod", None)
    with pytest.raises(RuntimeError, match="gpiod"):
        GpioButtons({"A": 5})


def test_short_press_reported_on_release(presses):
    request, seen = presses
    _send(request, Event(5, FALLING, 1000 * MS))
    assert seen.empty()  # nothing until release
    _send(request, Event(5, RISING, 1200 * MS))
    assert seen.get(timeout=2) == ("A", False)


def test_long_press_when_held_past_threshold(presses):
    request, seen = presses
    _send(request, Event(6, FALLING, 1000 * MS), Event(6, RISING, 2500 * MS))
    assert seen.get(timeout=2) == ("B", True)


def test_release_without_press_is_ignored(presses):
    request, seen = presses
    _send(request, Event(5, RISING, 1000 * MS))
    _send(request, Event(5, FALLING, 2000 * MS), Event(5, RISING, 2100 * MS))
    assert seen.get(timeout=2) == ("A", False)
    assert seen.empty()


def test_edges_under_30ms_apart_are_debounced(presses):
    # Isolated so it's easy to adjust if debouncing moves to gpiod's `debounce_period`.
    request, seen = presses
    _send(
        request,
        Event(5, FALLING, 1000 * MS),
        Event(5, RISING, 1010 * MS),  # bounce: 10 ms after the press, dropped
        Event(5, FALLING, 1020 * MS),  # bounce, dropped
        Event(5, RISING, 1100 * MS),  # the real release
    )
    assert seen.get(timeout=2) == ("A", False)
    assert seen.empty()


def test_handler_exception_does_not_kill_the_thread(gpio):
    seen = []
    done = threading.Event()

    def handler(name, long):
        seen.append(name)
        if len(seen) == 1:
            raise ValueError("boom")
        done.set()

    buttons = GpioButtons({"A": 5})
    buttons.start(handler)
    try:
        _send(gpio, Event(5, FALLING, 1000 * MS), Event(5, RISING, 1100 * MS))
        _send(gpio, Event(5, FALLING, 2000 * MS), Event(5, RISING, 2100 * MS))
        assert done.wait(2)
        assert buttons._thread.is_alive()
    finally:
        buttons.close()


def test_close_stops_thread_and_releases_lines(gpio):
    buttons = GpioButtons({"A": 5})
    buttons.start(lambda *_: None)
    thread = buttons._thread
    assert thread.is_alive()
    start = time.monotonic()
    buttons.close()
    assert not thread.is_alive()
    assert gpio.released
    assert time.monotonic() - start < 2


def test_close_before_start_still_releases(gpio):
    GpioButtons({"A": 5}).close()
    assert gpio.released
