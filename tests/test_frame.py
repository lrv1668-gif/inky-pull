import json
import threading
import time
from datetime import datetime

import httpx
import pytest
import respx
from conftest import gradient, png_bytes

import inkypull.frame
from inkypull import Frame, MemoryDisplay
from inkypull.config import parse

URL = "http://frame.example.com/frame.png"
OTHER = "http://frame.example.com/other.png"


def _png(image=None, **headers):
    return httpx.Response(
        200,
        content=png_bytes(image or gradient()),
        headers={"content-type": "image/png", **headers},
    )


@pytest.fixture
def display():
    return MemoryDisplay((160, 120))


def _frame(display, client, tmp_path=None, now=datetime.now, **settings):
    config = parse({"url": URL, **settings})
    return Frame(config, display, client=client, state_dir=tmp_path or False, now=now)


def _settle(frame):
    assert frame.wait_idle(5)


@respx.mock
def test_poll_shows_new_image_once(display, client):
    respx.get(URL).mock(side_effect=[_png(etag='"1"'), httpx.Response(304)])
    with _frame(display, client) as frame:
        assert frame.poll_once()
        _settle(frame)
        assert not frame.poll_once()
        _settle(frame)
    assert len(display.shown) == 1
    assert display.shown[0].size == (160, 120)


@respx.mock
def test_errors_show_welcome_then_error_screen_once(display, client):
    respx.get(URL).mock(side_effect=httpx.ConnectError("refused"))
    with _frame(display, client, error_after=3) as frame:
        for _ in range(5):
            frame.poll_once()
            _settle(frame)
        assert "refused" in frame.last_error
    # Welcome on the first failure (nothing shown yet), error screen at the 3rd, then nothing.
    assert len(display.shown) == 2


@respx.mock
def test_error_screen_is_replaced_when_host_returns(display, client):
    respx.get(URL).mock(
        side_effect=[_png(etag='"1"'), httpx.ConnectError("down"), _png(etag='"1"')]
    )
    with _frame(display, client, error_after=1) as frame:
        for _ in range(3):
            frame.poll_once()
            _settle(frame)
    # image, error screen, then the same image again (forced full fetch, not a 304).
    assert len(display.shown) == 3
    assert respx.calls[2].request.headers.get("if-none-match") is None


@respx.mock
def test_failed_display_retries_next_poll(client):
    class Flaky(MemoryDisplay):
        fail = True

        def show(self, image):
            if Flaky.fail:
                Flaky.fail = False
                raise OSError("busy timeout")
            super().show(image)

    display = Flaky((160, 120))
    respx.get(URL).mock(return_value=_png(etag='"1"'))
    with _frame(display, client) as frame:
        frame.poll_once()
        _settle(frame)
        frame.poll_once()
        _settle(frame)
    assert len(display.shown) == 1


@respx.mock
def test_state_survives_restart_without_redraw(display, client, tmp_path):
    respx.get(URL).mock(side_effect=[_png(etag='"1"'), httpx.Response(304)])
    with _frame(display, client, tmp_path) as frame:
        frame.poll_once()
        _settle(frame)
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["on_panel"].startswith(f"url:{URL}#")

    with _frame(display, client, tmp_path) as frame:
        assert not frame.poll_once()
        _settle(frame)
    assert len(display.shown) == 1
    assert respx.calls[1].request.headers["if-none-match"] == '"1"'


@respx.mock
def test_refresh_button_forces_redraw(display, client):
    respx.get(URL).mock(return_value=_png(etag='"1"'))
    settings = {"buttons": {"A": {"press": "refresh"}}}
    with _frame(display, client, **settings) as frame:
        frame.poll_once()
        _settle(frame)
        frame.press("A")
        assert frame._actions.wait_idle(5)  # let the queued action run
        assert frame._force
        frame.poll_once(force=True)
        _settle(frame)
    assert len(display.shown) == 2


@respx.mock
def test_cycle_button_switches_url_and_persists(display, client, tmp_path):
    respx.get(URL).mock(return_value=_png())
    respx.get(OTHER).mock(return_value=_png(gradient((100, 100))))
    settings = {"buttons": {"C": {"press": {"action": "cycle", "urls": [URL, OTHER]}}}}
    with _frame(display, client, tmp_path, **settings) as frame:
        frame.poll_once()
        _settle(frame)
        frame.press("C")
        assert frame._actions.wait_idle(5)
        assert frame.url == OTHER
        frame.poll_once()
        _settle(frame)
    assert len(display.shown) == 2

    with _frame(display, client, tmp_path, **settings) as frame:
        assert frame.url == OTHER


@respx.mock
def test_http_button_posts_then_refreshes(display, client):
    mode = respx.post("http://hearth.local/display/mode").mock(return_value=httpx.Response(204))
    action = {
        "action": "http",
        "url": "http://hearth.local/display/mode",
        "json": {"mode": "toggle"},
        "then": "refresh",
    }
    respx.get(URL).mock(side_effect=[_png(etag='"1"'), httpx.Response(304)])
    with _frame(display, client, buttons={"B": {"press": action}}) as frame:
        frame.poll_once()
        _settle(frame)
        frame.press("B")
        assert frame._actions.wait_idle(5)
        # Wakes the loop, but doesn't force: the server may not have re-rendered yet.
        assert frame._wake.is_set()
        assert not frame._force
        frame.poll_once()
        _settle(frame)
    assert json.loads(mode.calls[0].request.content) == {"mode": "toggle"}
    assert len(display.shown) == 1


def test_long_press_falls_back_to_press_and_command_runs(display, client, tmp_path):
    marker = tmp_path / "pressed"
    settings = {
        "buttons": {
            "D": {"press": {"action": "command", "run": ["touch", str(marker)]}},
        }
    }
    with _frame(display, client, **settings) as frame:
        frame.press("D", long=True)
        assert frame._actions.wait_idle(5)
    assert marker.exists()


def test_status_button_draws_status_screen(display, client):
    with _frame(display, client, buttons={"D": {"press": "status"}}) as frame:
        frame.press("D")
        assert frame._actions.wait_idle(5)
        _settle(frame)
    assert len(display.shown) == 1
    assert display.shown[0].mode == "P"


@respx.mock
def test_run_polls_pass_wait_once_conditional(display, client):
    route = respx.get(URL).mock(side_effect=[_png(etag='"1"'), httpx.Response(304)])
    with _frame(display, client, long_poll=60, timeout="120s") as frame:
        frame.poll_once(long_poll=True)
        _settle(frame)
        frame.poll_once(long_poll=True)
    assert "wait" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["wait"] == "60"


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [(None, 300), ("120", 120), ("3600", 300), ("0", 1)],
)
@respx.mock
def test_next_delay_follows_retry_after_capped_by_poll_interval(
    display, client, retry_after, expected
):
    headers = {"etag": '"1"'} | ({"retry-after": retry_after} if retry_after else {})
    respx.get(URL).mock(return_value=_png(**headers))
    with _frame(display, client, poll_interval="5m") as frame:
        frame.poll_once()
        _settle(frame)
        assert frame.next_delay(0.1, changed=True) == expected


@respx.mock
def test_next_delay_long_poll_goes_straight_back_unless_answered_at_once(display, client):
    respx.get(URL).mock(return_value=httpx.Response(304, headers={"retry-after": "630"}))
    with _frame(display, client, poll_interval="1m", long_poll="90s", timeout="120s") as frame:
        frame._poller.restore({URL: {"etag": '"1"'}})
        frame.poll_once(long_poll=True)
        assert frame.next_delay(0.1, changed=True) == 60  # never held one: maybe ignores ?wait=
        assert frame.next_delay(90, changed=False) == 0  # held: wait again now
        frame._server_holds = True
        assert frame.next_delay(0.1, changed=True) == 0  # a new image from a holding server
        assert frame.next_delay(0.1, changed=False) == 60  # answered at once: not held


@respx.mock
def test_next_delay_without_validators_never_spins(display, client):
    respx.get(URL).mock(side_effect=[_png(), _png(gradient((100, 100)))])
    with _frame(display, client, poll_interval="1m", long_poll="90s", timeout="120s") as frame:
        frame.poll_once(long_poll=True)
        _settle(frame)
        assert frame.poll_once(long_poll=True)  # new bytes every time, and no ?wait= sent
        assert "wait" not in respx.calls[1].request.url.params
        assert frame.next_delay(0.1, changed=True) == 60


@respx.mock
def test_next_delay_after_a_failure_uses_the_interval(display, client):
    respx.get(URL).mock(side_effect=httpx.ConnectError("down"))
    with _frame(display, client, poll_interval="1m", long_poll="90s", timeout="120s") as frame:
        frame.poll_once(long_poll=True, show_errors=False)
        assert frame.next_delay(90, changed=False) == 60


@respx.mock
def test_refresh_during_a_long_poll_fetches_right_away(display, client):
    route = respx.get(URL).mock(return_value=_png(etag='"1"'))
    with _frame(display, client) as frame:
        frame.poll_once()
        _settle(frame)
        frame._long_polling = True  # as if run() were held in a long poll
        frame.request_refresh()  # what the refresh button runs
        frame.request_refresh()
        _settle(frame)
        assert not frame._force
        assert frame._long_polling  # the forced fetches left the loop's long poll alone
    # Both presses fetched at once (back-to-back redraws may be coalesced into one)
    assert route.call_count == 3
    assert len(display.shown) >= 2


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _broken_prepare(*args, **kwargs):
    raise ValueError("decoder exploded")


@respx.mock
def test_run_survives_an_unexpected_error(display, client, monkeypatch):
    route = respx.get(URL).mock(return_value=_png(etag='"1"'))
    monkeypatch.setattr("inkypull.frame.prepare", _broken_prepare)
    with _frame(display, client, poll_interval="1m", long_poll="90s", timeout="120s") as frame:
        thread = threading.Thread(target=frame.run)
        thread.start()
        try:
            assert _wait_for(lambda: frame.last_error is not None)
            time.sleep(0.3)
            assert thread.is_alive()
            assert route.call_count == 1  # sleeps the interval rather than spinning
        finally:
            frame.stop()
            thread.join(5)
        assert not thread.is_alive()
        assert frame.last_error == "decoder exploded"
        assert frame._failures == 1
        assert not frame._long_polling
        assert frame.next_delay(0.1, changed=False) == 60


@respx.mock
def test_image_that_keeps_failing_to_prepare_reaches_the_error_screen(display, client, monkeypatch):
    new = _png(gradient((100, 100)), etag='"2"')
    route = respx.get(URL).mock(side_effect=[_png(etag='"1"'), new, new, new])
    with _frame(display, client, error_after=3) as frame:
        frame.poll_once()
        _settle(frame)
        monkeypatch.setattr("inkypull.frame.prepare", _broken_prepare)
        for _ in range(3):
            frame._poll(force=False)  # what each turn of run() does
        _settle(frame)
        assert frame._failures == 3
        assert frame._on_panel == "screen:error"
    # Not a conditional request that a 304 would answer, clearing the error unseen
    assert route.calls[2].request.headers.get("if-none-match") is None


def _at_night():
    return datetime(2026, 1, 1, 3, 0)


def _run_in_thread(frame):
    thread = threading.Thread(target=frame.run)
    thread.start()
    return thread


def _stop(frame, thread):
    frame.stop()
    thread.join(5)
    assert not thread.is_alive()


@respx.mock
def test_quiet_hours_poll_only_when_a_button_asks(display, client):
    route = respx.get(URL).mock(side_effect=[_png(etag='"1"'), httpx.Response(304)])
    night = {"quiet_hours": "23:00-06:30", "poll_interval": "1m"}
    with _frame(display, client, now=_at_night, **night) as frame:
        frame.poll_once()
        _settle(frame)
        thread = _run_in_thread(frame)
        try:
            time.sleep(0.2)
            assert route.call_count == 1  # no scheduled polls at night
            frame.poll_soon()  # what then = "refresh" runs
            assert _wait_for(lambda: route.call_count == 2)
            time.sleep(0.2)
            assert route.call_count == 2  # one poll per request, then quiet again
        finally:
            _stop(frame, thread)
        _settle(frame)
    assert len(display.shown) == 1  # unchanged, so not redrawn


@respx.mock
def test_quiet_hours_cycle_button_switches_and_draws(display, client):
    respx.get(URL).mock(return_value=_png(etag='"1"'))
    other = respx.get(OTHER).mock(return_value=_png(gradient((100, 100)), etag='"2"'))
    night = {"quiet_hours": "23:00-06:30", "poll_interval": "1m"}
    with _frame(display, client, now=_at_night, **night) as frame:
        frame.poll_once()
        _settle(frame)
        thread = _run_in_thread(frame)
        try:
            frame.set_url(OTHER)  # what the cycle action runs
            assert _wait_for(lambda: other.call_count == 1)
        finally:
            _stop(frame, thread)
        _settle(frame)
    assert len(display.shown) == 2


@respx.mock
def test_stop_returns_run_during_a_held_long_poll(display, client):
    release = threading.Event()

    def answer(request):
        if "wait" in request.url.params:  # the server holds the long poll
            release.wait(10)
            raise httpx.ReadError("connection closed", request=request)
        return _png(etag='"1"')

    respx.get(URL).mock(side_effect=answer)
    settings = {"long_poll": "90s", "timeout": "120s", "error_after": 1}
    with _frame(display, client, **settings) as frame:
        frame.poll_once()
        _settle(frame)
        thread = _run_in_thread(frame)
        try:
            assert _wait_for(lambda: frame._long_polling)
            started = time.monotonic()
            frame.stop()
            thread.join(5)
            assert not thread.is_alive()
            assert time.monotonic() - started < 2
        finally:
            release.set()
        # The abandoned request fails once released: that's shutdown, not an error
        assert _wait_for(lambda: not frame._long_polling)
        _settle(frame)
        assert frame._failures == 0
        assert frame.last_error is None
    assert len(display.shown) == 1  # no error screen


class _SlowDisplay(MemoryDisplay):
    """A panel whose refresh lasts until `gate` is set."""

    def __init__(self, resolution):
        super().__init__(resolution)
        self.gate = threading.Event()

    def show(self, image):
        self.gate.wait(10)
        super().show(image)


@respx.mock
def test_image_dropped_by_stop_is_fetched_again_after_restart(client, tmp_path):
    release = threading.Event()
    second = _png(gradient((100, 100)), etag='"2"')
    calls = []

    def answer(request):
        calls.append(request)
        if len(calls) == 1:
            return _png(etag='"1"')
        release.wait(10)  # held until after stop()
        return second

    route = respx.get(URL).mock(side_effect=answer)
    display = _SlowDisplay((160, 120))
    with _frame(display, client, tmp_path) as frame:
        assert frame.poll_once()  # image 1 starts its (slow) refresh
        poll = threading.Thread(target=frame.poll_once)
        poll.start()
        try:
            assert _wait_for(lambda: len(calls) == 2)
            frame.stop()  # SIGTERM while image 2 is on its way
        finally:
            release.set()
            poll.join(5)
            display.gate.set()  # image 1 finishes, and its callback saves the state
    assert len(display.shown) == 1

    # After a restart, image 2 is fetched again rather than taken as already shown
    route.side_effect = lambda request: (
        httpx.Response(304) if request.headers.get("if-none-match") == '"2"' else second
    )
    display = MemoryDisplay((160, 120))
    with _frame(display, client, tmp_path) as frame:
        assert frame.poll_once()
        _settle(frame)
    assert len(display.shown) == 1


@respx.mock
def test_image_dropped_by_stop_during_prepare_is_fetched_again_after_restart(
    client, tmp_path, monkeypatch
):
    second = _png(gradient((100, 100)), etag='"2"')
    route = respx.get(URL).mock(side_effect=[_png(etag='"1"'), second])
    display = _SlowDisplay((160, 120))
    with _frame(display, client, tmp_path) as frame:
        assert frame.poll_once()  # image 1 starts its (slow) refresh
        real_prepare, preparing, release = (
            inkypull.frame.prepare,
            threading.Event(),
            threading.Event(),
        )

        def slow_prepare(*args, **kwargs):
            preparing.set()
            release.wait(10)
            return real_prepare(*args, **kwargs)

        monkeypatch.setattr("inkypull.frame.prepare", slow_prepare)
        poll = threading.Thread(target=frame.poll_once)
        poll.start()
        try:
            assert preparing.wait(5)
            frame.stop()  # SIGTERM while image 2 is being prepared
        finally:
            release.set()
            poll.join(5)
            display.gate.set()  # image 1 finishes, and its callback saves the state
    assert len(display.shown) == 1

    # After a restart, image 2 is fetched again rather than taken as already shown
    route.side_effect = lambda request: (
        httpx.Response(304) if request.headers.get("if-none-match") == '"2"' else second
    )
    display = MemoryDisplay((160, 120))
    with _frame(display, client, tmp_path) as frame:
        assert frame.poll_once()
        _settle(frame)
    assert len(display.shown) == 1


@respx.mock
def test_close_gives_up_on_a_stuck_button_action(display, client):
    started, release = threading.Event(), threading.Event()

    def stuck(request):
        started.set()
        release.wait(10)
        return httpx.Response(204)

    respx.post("http://hearth.local/mode").mock(side_effect=stuck)
    buttons = {
        "A": {"press": {"action": "http", "url": "http://hearth.local/mode"}},
        "B": {"press": "status"},
    }
    frame = _frame(display, client, buttons=buttons)
    frame._actions.close_timeout = 0.2  # 5 s in the service
    try:
        frame.press("A")
        frame.press("B")  # queued behind A, so dropped by close()
        assert started.wait(5)
        began = time.monotonic()
        frame.close()
        assert time.monotonic() - began < 2
    finally:
        release.set()
    frame._actions._thread.join(5)
    assert display.shown == []


def test_nothing_is_drawn_after_stop(display, client):
    with _frame(display, client) as frame:
        frame.stop()
        frame.show_status()  # e.g. a status button still running at shutdown
        _settle(frame)
    assert display.shown == []
