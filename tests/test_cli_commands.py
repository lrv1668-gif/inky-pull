"""CLI tests for argument parsing, config resolution, `once`, `run` and `test-buttons`.

(`show` and `doctor` are covered in test_cli.py.)
"""

import signal
import threading
import time
from typing import ClassVar

import httpx
import pytest
import respx
from conftest import gradient, png_bytes
from PIL import Image

from inkypull import cli
from inkypull.display import MemoryDisplay
from inkypull.frame import Frame

URL = "http://frame.example.com/frame.png"


def _png(image=None, **headers):
    return httpx.Response(
        200,
        content=png_bytes(image or gradient()),
        headers={"content-type": "image/png", **headers},
    )


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No config from the host, and no state written outside tmp_path."""
    monkeypatch.delenv("INKYPULL_CONFIG", raising=False)
    monkeypatch.setattr("inkypull.config.SEARCH_PATHS", ())
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def _write_config(tmp_path, body=None, name="config.toml"):
    path = tmp_path / name
    path.write_text(body if body is not None else f'url = "{URL}"\n')
    return path


# -- argument parsing ----------------------------------------------------------------------


def test_version(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.startswith("inkypull ")


def test_missing_subcommand_is_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main([])
    assert e.value.code == 2
    assert "required" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["1600", "axb", "1600x", "16x12x3", ""])
def test_bad_resolution_is_usage_error(value, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["once", "--url", URL, "--resolution", value])
    assert e.value.code == 2
    assert "WIDTHxHEIGHT" in capsys.readouterr().err


def test_good_resolution_parses():
    args = cli._parser().parse_args(["once", "--resolution", "640X480"])
    assert args.resolution == (640, 480)


def test_default_resolution_and_display():
    args = cli._parser().parse_args(["run"])
    assert args.resolution == (1600, 1200)
    assert args.display == "inky"


# -- _config resolution --------------------------------------------------------------------


def test_no_config_and_no_url_exits_2(capsys):
    assert cli.main(["once"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("inkypull: ")
    assert "no config file found" in err


def test_url_alone_is_enough(tmp_path):
    args = cli._parser().parse_args(["once", "--url", URL])
    config = cli._config(args)
    assert config.url == URL


def test_config_flag(tmp_path):
    args = cli._parser().parse_args(["once", "-c", str(_write_config(tmp_path))])
    assert cli._config(args).url == URL


def test_url_flag_overrides_config(tmp_path):
    other = "http://other.example.com/x.png"
    args = cli._parser().parse_args(["once", "-c", str(_write_config(tmp_path)), "--url", other])
    assert cli._config(args).url == other


def test_env_config_used_when_no_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("INKYPULL_CONFIG", str(_write_config(tmp_path)))
    args = cli._parser().parse_args(["once"])
    assert cli._config(args).url == URL


def test_flag_wins_over_env(tmp_path, monkeypatch):
    monkeypatch.setenv("INKYPULL_CONFIG", str(_write_config(tmp_path, 'url = "http://env/x.png"')))
    args = cli._parser().parse_args(["once", "-c", str(_write_config(tmp_path, name="b.toml"))])
    assert cli._config(args).url == URL


def test_need_url_false_gives_placeholder():
    args = cli._parser().parse_args(["test-buttons"])
    assert cli._config(args, need_url=False).url == "http://localhost/"


def test_missing_config_file_exits_2(tmp_path, capsys):
    assert cli.main(["once", "-c", str(tmp_path / "nope.toml")]) == 2
    assert "config file not found" in capsys.readouterr().err


def test_invalid_config_exits_2(tmp_path, capsys):
    path = _write_config(tmp_path, f'url = "{URL}"\nbogus = 1\n')
    assert cli.main(["once", "-c", str(path)]) == 2
    assert "unknown setting" in capsys.readouterr().err


def test_bad_display_spec_exits_2(capsys):
    assert cli.main(["once", "--url", URL, "--display", "lcd"]) == 2
    assert "unknown display" in capsys.readouterr().err


# -- once ----------------------------------------------------------------------------------


@respx.mock
def test_once_writes_png(tmp_path):
    out = tmp_path / "out.png"
    respx.get(URL).mock(return_value=_png())
    code = cli.main(["once", "--url", URL, "--display", f"file:{out}", "--resolution", "160x120"])
    assert code == 0
    with Image.open(out) as img:
        assert img.size == (160, 120)


@respx.mock
def test_once_fetch_error_exits_1(tmp_path, capsys):
    out = tmp_path / "out.png"
    respx.get(URL).mock(side_effect=httpx.ConnectError("refused"))
    code = cli.main(["once", "--url", URL, "--display", f"file:{out}", "--resolution", "160x120"])
    assert code == 1
    assert "refused" in capsys.readouterr().err
    assert not out.exists()  # `once` doesn't draw error screens


@respx.mock
def test_once_http_error_exits_1(tmp_path, capsys):
    respx.get(URL).mock(return_value=httpx.Response(500))
    code = cli.main(["once", "--url", URL, "--display", f"file:{tmp_path / 'o.png'}"])
    assert code == 1
    assert "HTTP 500" in capsys.readouterr().err


@pytest.fixture
def panel(monkeypatch):
    """`--display inky` backed by a MemoryDisplay, so state persists under XDG_STATE_HOME."""
    display = MemoryDisplay((160, 120))
    monkeypatch.setattr(cli, "open_display", lambda *a, **kw: display)
    return display


@respx.mock
def test_once_unchanged_does_not_redraw(panel):
    route = respx.get(URL).mock(
        side_effect=[_png(etag='"1"'), httpx.Response(304), _png(etag='"1"')]
    )
    assert cli.main(["once", "--url", URL]) == 0
    assert len(panel.shown) == 1
    # Second run: validators restored from the state file, server says 304.
    assert cli.main(["once", "--url", URL]) == 0
    assert route.calls[1].request.headers["if-none-match"] == '"1"'
    assert len(panel.shown) == 1
    # Third run: a full 200 with identical bytes is still not a redraw.
    assert cli.main(["once", "--url", URL]) == 0
    assert len(panel.shown) == 1


@respx.mock
def test_once_force_redraws_unchanged(panel):
    route = respx.get(URL).mock(side_effect=[_png(etag='"1"'), _png(etag='"1"')])
    assert cli.main(["once", "--url", URL]) == 0
    assert cli.main(["once", "--url", URL, "--force"]) == 0
    assert len(panel.shown) == 2
    assert "if-none-match" not in route.calls[1].request.headers


@respx.mock
def test_once_file_display_does_not_touch_state(tmp_path, monkeypatch):
    respx.get(URL).mock(return_value=_png())
    cli.main(["once", "--url", URL, "--display", f"file:{tmp_path / 'o.png'}"])
    assert not (tmp_path / "state").exists()


# -- run -----------------------------------------------------------------------------------


@pytest.fixture
def signals(monkeypatch):
    """Capture signal.signal calls made by the CLI instead of installing handlers."""
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda sig, h: handlers.__setitem__(sig, h))
    return handlers


def test_run_wires_sigterm_to_stop(tmp_path, signals, monkeypatch):
    seen = {}

    def fake_run(self):
        seen["handler"] = signals[signal.SIGTERM]
        assert not self._stop.is_set()
        seen["handler"](signal.SIGTERM, None)
        seen["stopped"] = self._stop.is_set()

    monkeypatch.setattr(Frame, "run", fake_run)
    code = cli.main(["run", "--url", URL, "--display", f"file:{tmp_path / 'o.png'}"])
    assert code == 0
    assert seen["stopped"]


def test_run_swallows_keyboard_interrupt(tmp_path, signals, monkeypatch):
    def fake_run(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(Frame, "run", fake_run)
    assert cli.main(["run", "--url", URL, "--display", f"file:{tmp_path / 'o.png'}"]) == 0


@respx.mock
def test_run_real_loop_draws_then_stops_on_sigterm(tmp_path, signals):
    out = tmp_path / "o.png"
    respx.get(URL).mock(return_value=_png())
    result = []
    t = threading.Thread(
        target=lambda: result.append(
            cli.main(["run", "--url", URL, "--display", f"file:{out}", "--resolution", "80x60"])
        )
    )
    t.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not (out.exists() and signal.SIGTERM in signals):
        time.sleep(0.02)
    # The loop sleeps for poll_interval; the SIGTERM handler's stop() wakes it.
    signals[signal.SIGTERM](signal.SIGTERM, None)
    t.join(5)
    assert not t.is_alive()
    assert result == [0]
    assert out.exists()


BUTTON_CONFIG = f'url = "{URL}"\n[buttons]\nlong_press = "2s"\n[buttons.A]\npress = "refresh"\n'


class FakeGpioButtons:
    instances: ClassVar[list] = []
    fail = False

    def __init__(self, pins, long_press):
        if self.fail:
            raise RuntimeError("no gpio here")
        self.pins, self.long_press = pins, long_press
        self.started = self.closed = False
        type(self).instances.append(self)

    def start(self, on_press):
        self.started = True

    def close(self):
        self.closed = True


@pytest.fixture
def fake_gpio(monkeypatch):
    FakeGpioButtons.instances = []
    FakeGpioButtons.fail = False
    monkeypatch.setattr("inkypull.buttons.GpioButtons", FakeGpioButtons)
    return FakeGpioButtons


def test_run_starts_buttons_for_inky_display(tmp_path, signals, panel, fake_gpio, monkeypatch):
    monkeypatch.setattr(Frame, "run", lambda self: self._buttons.start(self._on_button))
    assert cli.main(["run", "-c", str(_write_config(tmp_path, BUTTON_CONFIG))]) == 0
    (b,) = fake_gpio.instances
    assert b.pins == {"A": 5}
    assert b.long_press == 2.0
    assert b.started
    assert b.closed  # Frame.close releases them


def test_run_continues_without_buttons_when_gpio_fails(
    tmp_path, signals, panel, fake_gpio, monkeypatch, caplog
):
    fake_gpio.fail = True
    ran = []
    monkeypatch.setattr(Frame, "run", lambda self: ran.append(True))
    assert cli.main(["run", "-c", str(_write_config(tmp_path, BUTTON_CONFIG))]) == 0
    assert ran
    assert "buttons disabled: no gpio here" in caplog.text


def test_run_ignores_buttons_for_file_display(tmp_path, signals, fake_gpio, monkeypatch):
    monkeypatch.setattr(Frame, "run", lambda self: None)
    code = cli.main(
        [
            "run",
            "-c",
            str(_write_config(tmp_path, BUTTON_CONFIG)),
            "--display",
            f"file:{tmp_path / 'o.png'}",
        ]
    )
    assert code == 0
    assert fake_gpio.instances == []


# -- test-buttons --------------------------------------------------------------------------


def test_test_buttons_default_pins_and_press_output(fake_gpio, monkeypatch, capsys):
    callbacks = []
    monkeypatch.setattr(FakeGpioButtons, "start", lambda self, cb: callbacks.append(cb))

    def pause():
        callbacks[0]("A", False)
        callbacks[0]("D", True)
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.signal, "pause", pause, raising=False)
    assert cli.main(["test-buttons"]) == 0
    (b,) = fake_gpio.instances
    assert b.pins == {"A": 5, "B": 6, "C": 25, "D": 24}
    assert b.long_press == 1.0
    assert b.closed
    out = capsys.readouterr().out
    assert "A=GPIO5" in out
    assert "A press" in out
    assert "D long press" in out


def test_test_buttons_uses_config_pins(tmp_path, fake_gpio, monkeypatch):
    body = f'url = "{URL}"\n[buttons.pins]\nC = 16\n[buttons.C]\npress = "refresh"\n'
    monkeypatch.setattr(cli.signal, "pause", lambda: None, raising=False)
    assert cli.main(["test-buttons", "-c", str(_write_config(tmp_path, body))]) == 0
    (b,) = fake_gpio.instances
    assert b.pins["C"] == 16
    assert b.pins["A"] == 5
    assert b.closed


def test_test_buttons_uses_pins_of_buttons_without_actions(tmp_path, fake_gpio, monkeypatch):
    body = f'url = "{URL}"\n[buttons.pins]\nC = 16\n'
    monkeypatch.setattr(cli.signal, "pause", lambda: None, raising=False)
    assert cli.main(["test-buttons", "-c", str(_write_config(tmp_path, body))]) == 0
    (b,) = fake_gpio.instances
    assert b.pins == {"A": 5, "B": 6, "C": 16, "D": 24}


def test_test_buttons_gpio_unavailable_propagates(fake_gpio, monkeypatch):
    fake_gpio.fail = True
    with pytest.raises(RuntimeError, match="no gpio here"):
        cli.main(["test-buttons"])


def test_keyboard_interrupt_in_command_exits_130(monkeypatch):
    def boom(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "cmd_once", boom)
    assert cli.main(["once", "--url", URL]) == 130
