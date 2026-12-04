"""Freeze the optional pure-Python libusb binding into a rig job bundle."""

from importlib.metadata import distribution
from pathlib import PurePosixPath


def usb_binding_files():
    """Include binding sources and licensing, never host bytecode/native libraries.

    The worker still uses its own OS libusb runtime. No network install or change
    to the shared worker image is needed.
    """
    package = distribution("libusb1")
    files = {}
    for entry in package.files or ():
        path = PurePosixPath(str(entry))
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("unsafe libusb1 distribution path")
        if path.suffix == ".py" or ".dist-info" in path.parts[0]:
            files[path.as_posix()] = package.locate_file(entry).read_bytes()
    if "usb1/__init__.py" not in files:
        raise ValueError("libusb1 binding source unavailable")
    return files
