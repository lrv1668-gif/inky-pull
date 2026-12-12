import json
import sys
import types

import pytest
from PIL import Image

import inkypull.cli as cli
import inkypull.display as display_mod
from inkypull.display import MemoryDisplay

STATE = {
    "url": "http://example.test/a.png",
    "on_panel": "url:http://example.test/a.png#abc",
    "validators": {"http://example.test/a.png": {"etag": "x"}},
}


@pytest.fixture
def setup(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text(json.dumps(STATE))
    config = tmp_path / "config.toml"
    config.write_text(f'url = "http://example.test/a.png"\nstate_dir = "{state_dir}"\n')
    image = tmp_path / "pic.png"
    Image.new("RGB", (40, 30), "red").save(image)
    return state_dir / "state.json", config, image


def test_show_on_panel_clears_url_claim(setup, monkeypatch):
    state, config, image = setup
    mem = MemoryDisplay()
    monkeypatch.setattr(cli, "open_display", lambda *a, **k: mem)
    assert cli.main(["show", "-c", str(config), str(image)]) == 0
    assert len(mem.shown) == 1
    data = json.loads(state.read_text())
    assert not (data["on_panel"] or "").startswith("url:")
    assert data["url"] == STATE["url"]
    assert data["validators"] == STATE["validators"]
    assert not state.with_suffix(".tmp").exists()


def test_show_file_preview_leaves_state(setup, tmp_path):
    state, config, image = setup
    out = tmp_path / "out.png"
    assert cli.main(["show", "-c", str(config), "--display", f"file:{out}", str(image)]) == 0
    assert out.exists()
    assert json.loads(state.read_text()) == STATE


def test_show_without_state_file_is_fine(setup, monkeypatch):
    state, config, image = setup
    state.unlink()
    monkeypatch.setattr(cli, "open_display", lambda *a, **k: MemoryDisplay())
    assert cli.main(["show", "-c", str(config), str(image)]) == 0
    assert not state.exists()


def test_show_with_corrupt_state_file_is_fine(setup, monkeypatch):
    state, config, image = setup
    state.write_text("{not json")
    monkeypatch.setattr(cli, "open_display", lambda *a, **k: MemoryDisplay())
    assert cli.main(["show", "-c", str(config), str(image)]) == 0
    assert state.read_text() == "{not json"


def _fake_inky(monkeypatch, seen):
    class FakeInky:
        def __init__(self, driver="auto", saturation=0.5):
            seen.append(driver)
            self.resolution = (1600, 1200)

    monkeypatch.setitem(sys.modules, "inky", types.SimpleNamespace(__file__="/x/inky/__init__.py"))
    monkeypatch.setattr(display_mod, "InkyDisplay", FakeInky)


def test_doctor_passes_config_driver(tmp_path, monkeypatch, capsys):
    seen = []
    _fake_inky(monkeypatch, seen)
    config = tmp_path / "config.toml"
    config.write_text('url = "http://example.test/a.png"\ndriver = "el133uf1"\n')
    cli.main(["doctor", "-c", str(config)])
    assert seen == ["el133uf1"]
    out = capsys.readouterr().out
    assert "display detected: 1600x1200" in out
    assert f"config {config}" in out


def test_doctor_without_config_autodetects(monkeypatch, capsys):
    seen = []
    _fake_inky(monkeypatch, seen)
    monkeypatch.setattr(cli, "find_config_path", lambda: None)
    cli.main(["doctor"])
    assert seen == ["auto"]
    assert "no config file found" in capsys.readouterr().out


def test_doctor_reports_unexpected_config_error(tmp_path, monkeypatch, capsys):
    seen = []
    _fake_inky(monkeypatch, seen)
    config = tmp_path / "config.toml"
    config.write_text('url = "http://example.test/a.png"\n')

    def boom(path):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(cli, "load", boom)
    assert cli.main(["doctor", "-c", str(config)]) == 1
    out = capsys.readouterr().out
    assert "✗ config" in out
    assert "kaboom" in out
    assert seen == ["auto"]
