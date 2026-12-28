"""Local-only mappings for multiple root conversations. No actual file choosers."""
from pathlib import Path

import customtkinter as ctk
import pytest

from ui.dialogs import codex_project_paths_dialog as view


def _rows(*projects):
    return tuple((f"sessions/{i}.jsonl", f"id-{i}", f"对话 {i}", path) for i, path in enumerate(projects))


def test_matching_conversation_titles_keep_number_and_distinct_id_suffix():
    title = "相同标题" * 30
    first = view.project_row_label(1, "common-start-11111111", title)
    second = view.project_row_label(2, "common-start-22222222", title)
    assert first == "1  [11111111]  " + title[:48]
    assert second == "2  [22222222]  " + title[:48]


def test_suggest_only_visible_unambiguous_directories(tmp_path):
    first, second = tmp_path / "项目 A", tmp_path / "repo"
    first.mkdir()
    second.mkdir()
    rows = _rows(r"C:\work\项目 A", "/mnt/e/repo/", "/missing/other")
    expected = {rows[0][0]: str(first), rows[1][0]: str(second)}
    for initial in (tmp_path, first, second):
        assert view._suggest_paths(rows, initial) == expected
    (first / "repo").mkdir()
    assert view._suggest_paths(rows, first) == {rows[0][0]: str(first)}
    assert not view._suggest_paths(_rows("/one/repo", "/two/repo"), tmp_path)
    assert not view._suggest_paths(_rows("repo", "/bad/../repo", "//host/repo", "", "/"), tmp_path)
    assert not (tmp_path / "other").exists()


def test_long_drive_paths_share_the_same_project_and_unc_is_not_probed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    rows = _rows(r"\\?\C:\Old\repo", "c:/old/REPO", "//?/C:/Old/repo", r"\\?\UNC\server\repo")
    assert view._suggest_paths(rows, tmp_path) == {r[0]: str(repo) for r in rows[:3]}


def test_source_paths_are_never_probed_or_joined(tmp_path, monkeypatch):
    child = tmp_path / "local"
    child.mkdir()
    checked = []
    monkeypatch.setattr(view, "_local_directory_is_safe", lambda path: checked.append(path) or path != child)
    rows = _rows("/elsewhere/local", r"\\server\local", r"C:\other\..\local", "/missing", "/bad/\x00")
    assert not view._suggest_paths(rows, tmp_path)
    assert set(checked) == {tmp_path, child}
    assert not view._directory(Path("relative"))


@pytest.fixture
def top(tk_root, monkeypatch):
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda *args: errors.append(args))
    win = ctk.CTkToplevel(tk_root)
    win.geometry("760x590+10+10")
    try:
        yield win
    finally:
        win.destroy()
        tk_root.update()
        assert not errors


def test_cancel_and_per_conversation_selection(top, tmp_path, monkeypatch):
    first, second = tmp_path / "项目 A", tmp_path / "项目 B"
    first.mkdir()
    second.mkdir()
    rows = _rows("/source/项目 A", "/source/other")
    answers = iter(("", str(second), str(second)))
    monkeypatch.setattr(view.filedialog, "askdirectory", lambda **kwargs: next(answers))

    def select(dialog):
        top.update_idletasks()
        assert dialog._paths == {rows[0][0]: str(first)}
        assert dialog._list.set("0", "title") == view.project_row_label(1, "id-0", "对话 0")
        dialog._next.invoke()
        assert dialog.result is None and dialog._list.selection() == ("1",)
        dialog._next.invoke()
        assert dialog.result is None and dialog._paths[rows[1][0]] == str(second)
        assert str(second) in dialog._info.get("1.0", "end")
        dialog._next.invoke()

    monkeypatch.setattr(top, "wait_window", select)
    assert view.choose_codex_project_paths(top, rows, tmp_path) == {
        rows[0][0]: str(first), rows[1][0]: str(second),
    }

    def cancel(dialog):
        dialog._edit.invoke()
        dialog.destroy()

    monkeypatch.setattr(top, "wait_window", cancel)
    assert view.choose_codex_project_paths(top, rows, tmp_path) is None
    assert view.choose_codex_project_paths(top, (rows[0], rows[0]), tmp_path) is None


def test_shared_directory_paging_and_removed_target(top, tmp_path, monkeypatch):
    count = view._ProjectPathsDialog.PAGE_SIZE + 1
    rows = _rows(*[""] * count)
    removed = tmp_path / "removed"
    removed.mkdir()
    answers = iter((str(tmp_path), str(removed), str(tmp_path)))
    monkeypatch.setattr(view.filedialog, "askdirectory", lambda **kwargs: next(answers))
    dialog = view._ProjectPathsDialog(top, rows, tmp_path)
    dialog.geometry("470x390")
    top.update_idletasks()
    assert not dialog._paths and len(dialog._list.get_children()) == count - 1
    dialog._choose(True)
    dialog._page(1)
    assert dialog._list.get_children() == (str(count - 1),)
    dialog._edit.invoke()
    assert dialog._paths[rows[-1][0]] == str(removed)
    removed.rmdir()
    dialog._next.invoke()
    assert dialog.result is None and rows[-1][0] not in dialog._paths
    dialog._next.invoke()
    dialog._next.invoke()
    assert dialog.result == {row[0]: str(tmp_path) for row in rows}
