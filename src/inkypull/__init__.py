"""Pull an image from a URL and show it on a Pimoroni Inky e-paper display."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("inkypull")
except PackageNotFoundError:
    __version__ = "0.0.0"

from .config import Config, ConfigError, load
from .display import FileDisplay, InkyDisplay, MemoryDisplay, open_display
from .frame import Frame

__all__ = [
    "Config",
    "ConfigError",
    "FileDisplay",
    "Frame",
    "InkyDisplay",
    "MemoryDisplay",
    "__version__",
    "load",
    "open_display",
]
