"""Choose local project directories for the root conversations in one package."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from tkinter import filedialog, ttk

import customtkinter as ctk

from core.session_migration import _local_directory_is_safe, _safe_portable_path_component, codex_project_path
from ui.dialogs.modal_dialog import RestoreGrabDialog
from ui.theme import COLORS, DEFAULT_FONT_FAMILY, button_style, card_frame_kwargs, center_window, font


def _directory(path):
    try:
        return (path.is_absolute() and not path.drive.startswith("\\\\") and ".." not in path.parts
                and _local_directory_is_safe(path) and path.resolve(strict=True) == path)
    except (OSError, RuntimeError):
        return False


def unavailable_project_paths(paths):
    """Recheck the selected directories both before and after the final confirmation."""
    return {value for value in set(paths.values()) if not _directory(Path(value))}


def _suggest_paths(rows, initial):
    """Only offer actual directory entries. Never open a path from a manifest."""
    if not _directory(initial):
        return {}
    names = {}
    owners = defaultdict(set)
    for key, _, _, project in rows:
        source = codex_project_path(project).replace("\\", "/").rstrip("/")
        if not (source.startswith("/") or source[1:3] == ":/") or source.startswith("//"):
            continue
        leaf = source.rsplit("/", 1)[-1]
        if (not _safe_portable_path_component(leaf) or ".." in source.split("/")
                or any(ord(c) < 32 or c in '<>:"|?*' for c in leaf)):
            continue
        names[key] = leaf.casefold()
        owners[names[key]].add(source.casefold() if source[1:3] == ":/" else source)
    # Two different source projects with the same basename need a manual choice.
    wanted = {name for name, sources in owners.items() if len(sources) == 1}
    if not wanted:
        return {}
    roots = [initial]
    if initial.name.casefold() in wanted:
        roots.append(initial.parent)
    found = defaultdict(list)
    try:
        for root in roots:
            for path in root.iterdir():
                name = path.name.casefold()
                if name in wanted and _directory(path):
                    found[name].append(str(path))
    except OSError:
        return {}
    return {key: found[name][0] for key, name in names.items() if len(found[name]) == 1}


def _text(value):
    return " ".join(value.encode("utf-8", "replace").decode().replace("\x00", " ").split())


def project_row_label(number, sid, title):
    """Keep duplicate or truncated titles distinguishable at both confirmation steps."""
    identifier = _text(sid)[-8:]
    prefix = f"{number}  [{identifier}]" if identifier else str(number)
    return f"{prefix}  {_text(title)[:48] or '未命名会话'}"


class _ProjectPathsDialog(RestoreGrabDialog):
    PAGE_SIZE = 80

    def __init__(self, parent, rows, initial):
        super().__init__(parent)
        self.result = None
        self._rows = rows
        self._initial = initial
        self._paths = _suggest_paths(rows, initial)
        self.title("Codex · 分别设置项目目录")
        self.geometry(f"730x{min(530, max(370, 292 + 34 * len(rows)))}")
        self.minsize(460, 370)
        self.configure(fg_color=COLORS["app_bg"])
        self.bind("<Escape>", lambda _e: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=16, pady=(6, 14))
        self._next = ctk.CTkButton(footer, text="下一步", command=self._submit, **button_style())
        self._next.pack(side="right")
        ctk.CTkButton(footer, text="取消", width=72, command=self.destroy,
                      **button_style("secondary")).pack(side="right", padx=8)
        ctk.CTkButton(footer, text="全部使用同一目录…", width=134, command=lambda: self._choose(True),
                      **button_style("secondary")).pack(side="left")
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=16, pady=(12, 6))
        self._status = ctk.CTkLabel(bar, text="", font=font(14, "bold"), text_color=COLORS["text"])
        self._status.pack(side="left")
        if len(rows) > self.PAGE_SIZE:
            for text, step in (("下一页", 1), ("上一页", -1)):
                ctk.CTkButton(bar, text=text, width=64, command=lambda n=step: self._page(n),
                              **button_style("secondary", compact=True)).pack(side="right", padx=2)
        detail = ctk.CTkFrame(self, **card_frame_kwargs())
        detail.pack(side="bottom", fill="x", padx=16, pady=6)
        self._edit = ctk.CTkButton(detail, text="更改此条…", width=96, command=self._choose,
                                   **button_style("secondary"))
        self._edit.pack(side="right", padx=10)
        self._info = ctk.CTkTextbox(detail, height=96, wrap="char", fg_color="transparent", font=font(12))
        self._info.pack(fill="x", padx=6, pady=4)

        frame = ctk.CTkFrame(self, **card_frame_kwargs())
        frame.pack(fill="both", expand=True, padx=16)
        scrollbar = ctk.CTkScrollbar(frame)
        scrollbar.pack(side="right", fill="y", pady=5)
        self._style = ttk.Style(frame)
        self._style.layout("ProjectPaths.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        self._style.map("ProjectPaths.Treeview", background=[("selected", COLORS["primary"])],
                        foreground=[("selected", COLORS["text"])])
        self._list = ttk.Treeview(frame, columns=("title", "target"), show=(), height=5,
                                  selectmode="browse", style="ProjectPaths.Treeview", yscrollcommand=scrollbar.set)
        self._list.pack(fill="both", expand=True, padx=(8, 0), pady=8)
        scrollbar.configure(command=self._list.yview)
        self._list.bind("<<TreeviewSelect>>", self._details)
        self._list.bind("<Double-Button-1>", lambda _e: self._choose())
        self._list.bind("<Return>", lambda _e: self._choose())
        self._scale = None
        frame.bind("<Configure>", self._resize, add="+")
        self._resize()
        self._show(0)
        center_window(self, parent)
        self.grab_set()

    def _resize(self, _event=None):
        scale = self._info._get_widget_scaling()
        if scale == self._scale:
            return
        self._scale = scale
        self._style.configure("ProjectPaths.Treeview", background=COLORS["surface"], foreground=COLORS["text"],
                              fieldbackground=COLORS["surface"], rowheight=round(34 * scale),
                              font=(DEFAULT_FONT_FAMILY, -round(13 * scale)))
        self._list.column("target", width=round(180 * scale), stretch=False)

    def _page(self, step):
        start = self._start + step * self.PAGE_SIZE
        if 0 <= start < len(self._rows):
            self._show(start)

    def _show(self, index):
        self._start = index // self.PAGE_SIZE * self.PAGE_SIZE
        end = min(len(self._rows), self._start + self.PAGE_SIZE)
        self._list.delete(*self._list.get_children())
        for number in range(self._start, end):
            key, sid, title, _ = self._rows[number]
            path = self._paths.get(key)
            target = f"→ {Path(path).name or path}" if path else "待选目录"
            self._list.insert("", "end", iid=str(number), values=(
                project_row_label(number + 1, sid, title), target,
            ))
        self._list.selection_set(str(index))
        self._list.focus(str(index))
        self._list.see(str(index))
        self._details()
        self._status.configure(text=f"主对话 → 本机目录　{self._start + 1}–{end} / {len(self._rows)}")
        missing = len(self._rows) - len(self._paths)
        self._next.configure(text=f"补选目录（{missing}）" if missing else "确认目录")

    def _details(self, _event=None):
        if not self._list.selection():
            return
        key, sid, title, source = self._rows[int(self._list.selection()[0])]
        target = self._paths.get(key, "未匹配，请选择本机目录")
        self._info.configure(state="normal")
        self._info.delete("1.0", "end")
        self._info.insert("1.0", f"会话　{_text(title)[:96]} · {_text(sid)[:48]}\n"
                                 f"原项目　{_text(source) or '未知'}\n本机　{target}")
        self._info.configure(state="disabled")

    def _choose(self, all_rows=False):
        if not self._list.selection():
            return
        index = int(self._list.selection()[0])
        key = self._rows[index][0]
        value = filedialog.askdirectory(
            parent=self, mustexist=True, initialdir=str(self._initial) if all_rows else self._paths.get(key, str(self._initial)),
            title="为全部会话选择同一目录" if all_rows else f"选择第 {index + 1} 条会话的本机项目目录",
        )
        if not value:
            return
        path = Path(value)
        if not _directory(path):
            self._status.configure(text="请选择有效的本机目录")
            return
        if all_rows:
            self._paths = dict.fromkeys((row[0] for row in self._rows), str(path))
        else:
            self._paths[key] = str(path)
        self._show(index)

    def _submit(self):
        for index, (key, *_) in enumerate(self._rows):
            if key not in self._paths:
                self._show(index)
                self._choose()
                return
        invalid = unavailable_project_paths(self._paths)
        if invalid:
            self._paths = {key: path for key, path in self._paths.items() if path not in invalid}
            self._show(next(i for i, row in enumerate(self._rows) if row[0] not in self._paths))
            self._status.configure(text="目录已失效，请重新选择")
            return
        self.result = self._paths.copy()
        self.destroy()


def choose_codex_project_paths(parent, rows, initial_directory) -> dict[str, str] | None:
    """Map each main transcript to a confirmed local directory, or cancel the whole operation."""
    if not rows or len({row[0] for row in rows}) != len(rows):
        return None
    dialog = _ProjectPathsDialog(parent, rows, Path(initial_directory))
    parent.wait_window(dialog)
    return dialog.result
