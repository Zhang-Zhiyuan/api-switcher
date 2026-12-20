"""Keep the test suite away from a developer's real API切换器 data."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

import pytest


_ORIGINAL_DATA_DIR = os.environ.get("API_SWITCHER_DATA_DIR")
_PYTEST_DATA_DIR = Path(tempfile.mkdtemp(prefix="api-switcher-pytest-data-"))
os.environ["API_SWITCHER_DATA_DIR"] = str(_PYTEST_DATA_DIR)

def _limit_git_discovery(directory):
    ceilings = os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
    path = str(Path(directory).resolve())
    if os.path.normcase(path) not in {os.path.normcase(os.path.abspath(p)) for p in ceilings if p}:
        ceilings.append(path)
    os.environ["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(filter(None, ceilings))


_limit_git_discovery(tempfile.gettempdir())


def pytest_configure(config):
    # A custom --basetemp can live inside the checkout even when TEMP is
    # isolated elsewhere. Git hooks in tmp_path must never discover that repo.
    basetemp = config.getoption("basetemp")
    if basetemp:
        _limit_git_discovery(basetemp)


def _cleanup_pytest_data_dir() -> None:
    if _ORIGINAL_DATA_DIR is None:
        os.environ.pop("API_SWITCHER_DATA_DIR", None)
    else:
        os.environ["API_SWITCHER_DATA_DIR"] = _ORIGINAL_DATA_DIR
    shutil.rmtree(_PYTEST_DATA_DIR, ignore_errors=True)


atexit.register(_cleanup_pytest_data_dir)


@pytest.fixture(autouse=True)
def _isolate_windows_proxy_discovery(monkeypatch):
    """An empty test environment must not fall through to desktop WinINET."""
    if os.name == "nt":
        # urllib consults the registry even under a temporary USERPROFILE.
        # Individual proxy tests can supply synthetic values on top of these.
        monkeypatch.setattr(urllib.request, "getproxies_registry", lambda: {}, raising=False)
        monkeypatch.setattr(urllib.request, "proxy_bypass_registry", lambda _host: False, raising=False)


@pytest.fixture(scope="session")
def tk_root():
    """One Tk interpreter for routing UI tests; use Toplevels per test.

    Repeatedly destroying/recreating CTk roots while global font/scaling caches
    remain alive can leave Tcl initialization unusable on Windows.
    """
    import customtkinter as ctk
    import tkinter
    import sys

    appearance = ctk.get_appearance_mode()
    ctk.set_appearance_mode("dark")
    try:
        root = ctk.CTk()
    except tkinter.TclError as exc:
        ctk.set_appearance_mode(appearance)
        if sys.platform == "win32":
            raise  # A broken Tcl interpreter must not silently skip release coverage.
        pytest.skip(f"Tk display unavailable: {exc}")
    root.withdraw()
    yield root
    root.destroy()
    ctk.set_appearance_mode(appearance)
