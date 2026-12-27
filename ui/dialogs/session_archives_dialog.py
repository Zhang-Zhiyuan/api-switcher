"""Fast, read-only access to local archive versions, separate from live sessions."""
from __future__ import annotations

import os
import queue
import threading
from datetime import datetime
from tkinter import ttk

import customtkinter as ctk

from core import session_archives, session_clients
from ui.dialogs.modal_dialog import RestoreGrabDialog
from ui.theme import (
    COLORS, DEFAULT_FONT_FAMILY, bind_wraplength, button_style, card_frame_kwargs, center_window, combo_style,
    font, input_style,
)
from ui.widgets.toast import show_toast


class SessionArchivesDialog(RestoreGrabDialog):
    def __init__(self, master):
        super().__init__(master)
        self.title("会话迁移 · 本机归档")
        self.geometry("720x562")
        self.minsize(460, 420)
        self.configure(fg_color=COLORS["app_bg"])
        self.bind("<Escape>", lambda _e: self.destroy())
        self._records = []
        self._groups = []
        self._versions = {}
        self._pending = None
        self._filter_timer = None
        self._render_timer = None
        self._result = queue.SimpleQueue()
        self._busy = False
        heading = ctk.CTkFrame(self, fg_color="transparent")
        heading.pack(fill="x", padx=18, pady=(16, 8))
        ctk.CTkLabel(heading, text="本机归档", font=font(18, "bold"), text_color=COLORS["text"]).pack(side="left")
        self._refresh = ctk.CTkButton(heading, text="刷新", width=74, command=self._scan,
                                      **button_style("secondary", compact=True))
        self._refresh.pack(side="right")
        self._status = ctk.CTkLabel(heading, text="", font=font(12), text_color=COLORS["muted"])
        self._status.pack(side="left", padx=10)
        self._search = ctk.CTkEntry(self, placeholder_text="搜索工具、标题或会话 ID", **input_style())
        self._search.pack(fill="x", padx=18, pady=(0, 8))
        for event in ("<KeyRelease>", "<<Paste>>", "<<Cut>>"):
            self._search.bind(event, self._queue_filter)
        self._search.bind("<Down>", lambda _e: self._list.focus_set())

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=18, pady=(10, 16))
        self._copy = ctk.CTkButton(footer, text="复制文档路径", width=134, command=self._copy_path,
                                   **button_style("primary"))
        self._copy.pack(side="right")
        self._open = ctk.CTkButton(footer, text="打开文件夹", width=112, command=self._open_folder,
                                   **button_style("secondary"))
        self._open.pack(side="right", padx=8)
        self._preview = ctk.CTkButton(footer, text="看正文", width=80, command=self._show_text,
                                      **button_style("secondary"))
        self._preview.pack(side="right")
        ctk.CTkButton(footer, text="关闭", width=78, command=self.destroy,
                      **button_style("secondary")).pack(side="left")
        self._detail = ctk.CTkFrame(self, **card_frame_kwargs())
        self._detail.pack(side="bottom", fill="x", padx=18, pady=(10, 0))
        self._title = ctk.CTkLabel(self._detail, text="", font=font(14, "bold"), text_color=COLORS["text"],
                                   width=1, anchor="w", justify="left")
        self._title.pack(fill="x", padx=12, pady=(8, 1))
        bind_wraplength(self._detail, self._title, padding=32, min_width=210)
        self._version = ctk.CTkComboBox(self._detail, state="readonly", command=self._show_version, **combo_style())
        self._version.pack(fill="x", padx=12, pady=3)
        self._hint = ctk.CTkLabel(self._detail, text="", font=font(12), text_color=COLORS["muted"],
                                  width=1, anchor="w", justify="left")
        self._hint.pack(fill="x", padx=12, pady=(2, 9))
        bind_wraplength(self._detail, self._hint, padding=32, min_width=210)
        frame = ctk.CTkFrame(self, **card_frame_kwargs())
        frame.pack(fill="both", expand=True, padx=18)
        scrollbar = ctk.CTkScrollbar(frame)
        scrollbar.pack(side="right", fill="y", pady=5)
        self._style = ttk.Style(frame)
        self._style.layout("Archive.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        self._style.map("Archive.Treeview", background=[("selected", COLORS["primary"])],
                        foreground=[("selected", COLORS["text"])])
        self._list = ttk.Treeview(frame, show=(), columns=("tool", "title", "versions"), selectmode="browse",
                                  style="Archive.Treeview", yscrollcommand=scrollbar.set, height=5)
        self._list.column("title", width=130, minwidth=60)
        self._scale = None
        self._resize()
        frame.bind("<Configure>", self._resize, add="+")
        self._list.pack(fill="both", expand=True, padx=(8, 0), pady=8)
        self._list.bind("<<TreeviewSelect>>", self._select)
        self._list.bind("<Double-Button-1>", lambda _e: self._show_text())
        self._list.bind("<Return>", lambda _e: self._show_text())
        scrollbar.configure(command=self._list.yview)
        self._scan()
        center_window(self, master)
        self.grab_set()

    def _resize(self, _event=None):
        scale = self._detail._get_widget_scaling()
        if self._scale == scale:
            return
        self._scale = scale
        self._style.configure("Archive.Treeview", background=COLORS["surface"], foreground=COLORS["text"],
                              fieldbackground=COLORS["surface"], rowheight=round(34 * scale),
                              font=(DEFAULT_FONT_FAMILY, -round(13 * scale)))
        self._list.column("tool", width=round(144 * scale), stretch=False)
        self._list.column("versions", width=round(72 * scale), stretch=False, anchor="center")

    def _scan(self):
        if self._busy:
            return
        self._busy = True
        self._refresh.configure(state="disabled")
        self._status.configure(text="正在读取…")
        self._records = []
        self._filter()

        def scan():
            try:
                self._result.put(session_archives.list_archives())
            except Exception:
                self._result.put(None)

        threading.Thread(target=scan, name="session-archive-list", daemon=True).start()
        self._pending = self.after(35, self._poll)

    def _poll(self):
        try:
            result = self._result.get_nowait()
        except queue.Empty:
            self._pending = self.after(40, self._poll)
            return
        self._pending = None
        self._busy = False
        self._refresh.configure(state="normal")
        self._records = result or []
        self._filter()
        if result is None:
            self._status.configure(text="读取失败，请核对归档目录权限。")

    def _cancel_filters(self):
        for timer in (self._filter_timer, self._render_timer):
            if timer is not None:
                self.after_cancel(timer)
        self._filter_timer = self._render_timer = None

    def _queue_filter(self, _event=None):
        self._cancel_filters()
        self._filter_timer = self.after(100, self._filter)

    def _filter(self):
        if self._modal_destroyed:
            return
        self._cancel_filters()
        self._groups = list(session_archives.archive_matches(self._records, self._search.get()))
        self._list.delete(*self._list.get_children())
        if self._groups:
            self._append_rows(0)
            self._list.selection_set("0")
            self._list.focus("0")
            self._list.see("0")
        self._select()
        if not self._busy:
            self._status.configure(text=f"{len(self._groups)} 条对话")

    def _append_rows(self, start):
        self._render_timer = None
        end = min(len(self._groups), start + 100)
        for i in range(start, end):
            row, group = self._groups[i]
            versions = f"{len(group)} 个版本" if len(group) > 1 else ""
            self._list.insert("", "end", iid=str(i), values=("  " + row.tool, row.title, versions))
        if end < len(self._groups):
            self._render_timer = self.after(8, self._append_rows, end)

    def _select(self, _event=None):
        indices = self._list.selection()
        match, group = self._groups[int(indices[0])] if indices else (None, [])
        self._versions = {}
        selected = "暂无版本"
        for i, record in enumerate(group):
            try:
                stamp = datetime.fromtimestamp(record.modified_ns / 1e9).strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, OSError, OverflowError):
                stamp = "时间未知"
            label = "最近保存" if i == 0 else f"较早版本 {i}"
            label = f"{label}　{stamp}"
            self._versions[label] = record
            if record is match:
                selected = label
        self._version.configure(values=list(self._versions) or ["暂无版本"],
                                state="readonly" if len(group) > 1 else "disabled")
        self._version.set(selected)
        self._show_version(self._version.get())

    def _show_version(self, label):
        row = self._versions.get(label)
        self._open.configure(state="normal" if row else "disabled")
        self._preview.configure(state="normal" if row and row.provider != "opencode" else "disabled")
        self._copy.configure(state="normal" if row else "disabled",
                             text="复制主文件路径" if row and row.provider == "opencode" else "复制文档路径")
        if row:
            self._title.configure(text=f"{row.tool}  ·  {row.title[:42]}")
            self._hint.configure(text=f"{session_clients.CLIENTS[row.provider].hint}\n{row.path.name}")
        else:
            self._title.configure(text="未找到匹配的归档" if self._records else "暂无本机归档")
            self._hint.configure(text="这里显示已导入的对话文档和 OpenCode 导入文件。原生恢复的对话请在对应客户端查看。")

    def _selected_path(self):
        from core.session_migration import _validate_local_source_file

        # Paste and keyboard filtering are debounced. A quick action must use
        # the visible query, even if its filter callback has not run yet.
        if self._filter_timer is not None:
            self._filter()
        row = self._versions.get(self._version.get())
        if row:
            try:
                if _validate_local_source_file(row.path, session_clients.archive_root()).st_nlink == 1:
                    return row.path
            except (OSError, ValueError):
                pass
            show_toast(self, "文件已移动或不可读，请刷新归档。", severity="warning")
        return None

    def _copy_path(self):
        if path := self._selected_path():
            self.clipboard_clear()
            self.clipboard_append(str(path))
            show_toast(self, "已复制所选版本的文件路径。")

    def _show_text(self):
        path = self._selected_path()
        if not path:
            return
        if path.suffix == ".json":
            self._open_folder()
            return
        try:
            text = session_archives.read_excerpt(path)
        except (OSError, ValueError):
            show_toast(self, "无法读取文档，请刷新后重试。", severity="warning")
            return
        preview = RestoreGrabDialog(self)
        preview.title("归档正文 · " + self._version.get())
        preview.geometry("684x528")
        preview.minsize(360, 270)
        preview.bind("<Escape>", lambda _e: preview.destroy())
        footer = ctk.CTkFrame(preview, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=12, pady=(0, 10))
        box = ctk.CTkTextbox(preview, font=font(13), wrap="word")
        box.pack(fill="both", expand=True, padx=12, pady=10)
        box.insert("1.0", text)
        box.configure(state="disabled")
        for label, position in (("开头", "1.0"), ("末尾", "end")):
            ctk.CTkButton(footer, text=label, width=72, command=lambda pos=position: box.see(pos),
                          **button_style("secondary")).pack(side="left", padx=(0, 6))
        ctk.CTkButton(footer, text="关闭", width=80, command=preview.destroy, **button_style()).pack(side="right")
        center_window(preview, self)
        preview.grab_set()

    def _open_folder(self):
        if path := self._selected_path():
            try:
                os.startfile(str(path.parent))
            except (OSError, AttributeError):
                show_toast(self, "无法打开文件夹，请复制路径后查看。", severity="warning")

    def destroy(self):
        self._cancel_filters()
        if self._pending is not None:
            self.after_cancel(self._pending)
            self._pending = None
        super().destroy()
