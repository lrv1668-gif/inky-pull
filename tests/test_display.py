import sys
import types

import pytest
from PIL import Image

from inkypull.display import DisplayError, FileDisplay, InkyDisplay, MemoryDisplay, open_display


def test_open_display_file_spec(tmp_path):
    d = open_display(f"file:{tmp_path / 'x.png'}", resolution=(64, 48), saturation=0.3)
    assert isinstance(d, FileDisplay)
    assert d.path == tmp_path / "x.png"
    assert d.resolution == (64, 48)


@pytest.mark.parametrize("spec", ["", "screen", "FILE:x.png", "inkyy"])
def test_open_display_unknown_spec(spec):
    with pytest.raises(DisplayError, match="unknown display"):
        open_display(spec)


def test_file_display_writes_png_and_counts(tmp_path):
    path = tmp_path / "out.png"
    d = FileDisplay(path, (32, 24))
    assert d.count == 0
    d.show(Image.new("RGB", (32, 24), "red"))
    d.show(Image.new("RGB", (32, 24), "blue"))
    assert d.count == 2
    with Image.open(path) as img:
        assert img.format == "PNG"
        assert img.size == (32, 24)


def test_memory_display_keeps_images():
    d = MemoryDisplay((8, 8))
    img = Image.new("RGB", (8, 8))
    d.show(img)
    assert d.shown == [img]


# -- InkyDisplay against a fake `inky` package -------------------------------------------


class FakeInky:
    resolution = (800, 480)

    def __init__(self, resolution=None):
        self.init_resolution = resolution
        self.calls = []

    def set_image(self, image, saturation=0.5):
        self.calls.append(("set_image", saturation))

    def show(self):
        self.calls.append(("show",))


class OldInky(FakeInky):
    def set_image(self, image):  # no `saturation` parameter
        self.calls.append(("set_image",))


@pytest.fixture
def fake_inky(monkeypatch):
    """A fake `inky` package; `ns.auto_result` / `ns.auto_error` steer `inky.auto.auto()`."""
    ns = types.SimpleNamespace(auto_result=FakeInky(), auto_error=None)
    pkg = types.ModuleType("inky")
    pkg.__path__ = []
    auto_mod = types.ModuleType("inky.auto")

    def auto():
        if ns.auto_error:
            raise ns.auto_error
        return ns.auto_result

    auto_mod.auto = auto
    pkg.auto = auto_mod
    monkeypatch.setitem(sys.modules, "inky", pkg)
    monkeypatch.setitem(sys.modules, "inky.auto", auto_mod)

    def add_driver(module):
        mod = types.ModuleType(module)
        mod.Inky = FakeInky
        monkeypatch.setitem(sys.modules, module, mod)

    ns.add_driver = add_driver
    return ns


def test_inky_not_installed(monkeypatch):
    monkeypatch.setitem(sys.modules, "inky", None)
    with pytest.raises(DisplayError, match="isn't installed"):
        InkyDisplay()


def test_inky_auto_success_and_show(fake_inky):
    d = open_display("inky", saturation=0.8)
    assert isinstance(d, InkyDisplay)
    assert d.resolution == (800, 480)
    d.show(Image.new("RGB", (800, 480)))
    assert fake_inky.auto_result.calls == [("set_image", 0.8), ("show",)]


def test_inky_auto_failure_is_display_error(fake_inky):
    fake_inky.auto_error = RuntimeError("no EEPROM")
    with pytest.raises(DisplayError, match=r"couldn't detect.*no EEPROM.*driver"):
        InkyDisplay()


def test_inky_named_driver_with_resolution(fake_inky):
    fake_inky.add_driver("inky.inky_el133uf1")
    d = InkyDisplay(driver="el133uf1")
    assert d._inky.init_resolution == (1600, 1200)


def test_inky_named_driver_without_resolution(fake_inky):
    fake_inky.add_driver("inky.inky_e673")
    d = InkyDisplay(driver="e673")
    assert d._inky.init_resolution is None
    assert d.resolution == (800, 480)


def test_inky_unknown_driver(fake_inky):
    with pytest.raises(DisplayError, match="unknown driver 'nope'"):
        InkyDisplay(driver="nope")


def test_inky_show_falls_back_for_drivers_without_saturation(fake_inky):
    fake_inky.auto_result = OldInky()
    d = InkyDisplay()
    d.show(Image.new("RGB", (800, 480)))
    assert fake_inky.auto_result.calls == [("set_image",), ("show",)]
