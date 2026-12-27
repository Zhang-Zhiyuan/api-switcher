import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.ui_visual_audit import _ready_picker_layout, audit_run_directory, audit_run_id


@pytest.mark.parametrize("value", ["round1", "CON", "LPT1", "a" * 64, "review-20261004_2"])
def test_run_ids_create_a_single_safe_child(value):
    assert audit_run_id(value) == value
    result = audit_run_directory(Path("dist"), value)
    assert result.parent == Path("dist")
    assert result.name == "run-" + value


@pytest.mark.parametrize("value", ["", ".", "..", "../other", "a/b", "a\\b", "C:other", "a.", "a ", "a" * 65])
def test_run_ids_reject_paths_and_windows_trailing_dots(value):
    with pytest.raises(argparse.ArgumentTypeError):
        audit_run_id(value)


def test_default_keeps_original_output_location():
    assert audit_run_directory(Path("build"), None) == Path("build")


def test_proxy_capture_waits_for_render_batches_and_final_geometry():
    picker = SimpleNamespace(
        winfo_ismapped=lambda: True, winfo_width=lambda: 800, winfo_height=lambda: 360,
        _render_generation=4, _render_plan_pending=False, _render_after_id=None, _render_batch_after_id=None,
    )
    assert _ready_picker_layout(None) is None
    for attr in ("_render_plan_pending", "_render_after_id", "_render_batch_after_id"):
        setattr(picker, attr, True)
        assert _ready_picker_layout(picker) is None
        setattr(picker, attr, False)
    assert _ready_picker_layout(picker) == (4, 800, 360)
    picker.winfo_height = lambda: 410
    assert _ready_picker_layout(picker) == (4, 800, 410)
    picker.winfo_ismapped = lambda: False
    assert _ready_picker_layout(picker) is None
