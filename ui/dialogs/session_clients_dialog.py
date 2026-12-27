"""Choose a client and, optionally, a one-run local source folder."""
import os
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk

from core import session_clients
from ui.dialogs.modal_dialog import RestoreGrabDialog
from ui.theme import COLORS, bind_wraplength, button_style, card_frame_kwargs, center_window, font
from ui.widgets.toast import show_toast


class SessionClientsDialog(RestoreGrabDialog):
    def __init__(self, master, homes, on_select, current="all"):
        super().__init__(master)
        self.title("会话迁移 · 工具与目录")
        self.geometry("712x576")
        self.minsize(530, 408)
        self.configure(fg_color=COLORS["app_bg"])
        self._homes = dict(homes)
        self._on_select = on_select
        self._buttons = {}
        self.bind("<Escape>", lambda _event: self.destroy())
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=18, pady=(10, 16))
        ctk.CTkButton(footer, text="打开归档", width=102, command=self._open_archive,
                      **button_style("secondary")).pack(side="left")
        ctk.CTkButton(footer, text="查看本机会话", command=self._apply,
                      **button_style("primary")).pack(side="right")
        ctk.CTkButton(footer, text="取消", width=76, command=self.destroy,
                      **button_style("secondary")).pack(side="right", padx=8)
        ctk.CTkLabel(self, text="选择编程工具", font=font(18, "bold"), text_color=COLORS["text"]).pack(
            anchor="w", padx=18, pady=(14, 8))
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=16)
        tools = ctk.CTkScrollableFrame(body, width=162, fg_color=COLORS["surface"])
        tools.pack(side="left", fill="y", padx=(0, 10))
        for key, client in session_clients.CLIENTS.items():
            btn = ctk.CTkButton(tools, text=client.name, anchor="w", width=148, command=lambda k=key: self._show(k),
                                **button_style("secondary"))
            btn.pack(fill="x", padx=3, pady=2)
            self._buttons[key] = btn
        detail = ctk.CTkScrollableFrame(body, **card_frame_kwargs())
        detail.pack(fill="both", expand=True)

        def label(size=12, color="text", weight="normal", pad=6):
            item = ctk.CTkLabel(detail, text="", font=font(size, weight), text_color=COLORS[color],
                                justify="left", anchor="w", width=1)
            item.pack(anchor="w", fill="x", padx=12, pady=(pad, 0))
            bind_wraplength(detail, item, padding=28, min_width=150)
            return item

        self._title = label(17, weight="bold", pad=14)
        self._mode = label(13, "accent", "bold")
        self._hint = label(13)
        label(12, "muted", pad=16).configure(text="读取目录")
        self._path = label(12, pad=0)
        controls = ctk.CTkFrame(detail, fg_color="transparent")
        controls.pack(fill="x", padx=12, pady=(10, 0))
        self._browse = ctk.CTkButton(controls, text="更改目录", width=90, command=self._choose,
                                     **button_style("secondary", compact=True))
        self._browse.pack(side="left")
        self._reset = ctk.CTkButton(controls, text="恢复默认", width=90, command=self._default,
                                    **button_style("secondary", compact=True))
        self._reset.pack(side="left", padx=(6, 0))
        self._database = ctk.CTkButton(detail, text="直接选择会话数据库", width=172, command=self._choose_db,
                                       **button_style("secondary", compact=True))
        self._scope = label(12, "muted", pad=10)
        self._destination = label(12, "muted", pad=12)
        self._show(current if current in self._buttons else "zcode")
        center_window(self, master)
        self.grab_set()

    def _show(self, key):
        self._key = key
        for name, btn in self._buttons.items():
            btn.configure(fg_color=COLORS["primary"] if name == key else "transparent")
        spec = session_clients.CLIENTS[key]
        custom = key in session_clients.LOCAL
        self._title.configure(text=spec.name)
        self._mode.configure(text=spec.mode + ("  ·  本机迁移包" if custom else "  ·  本机和 SSH"))
        self._hint.configure(text=spec.hint)
        root = self._homes.get(key) or session_clients.home(key)
        self._path.configure(text=str(root))
        self._browse.configure(state="normal" if custom else "disabled")
        self._reset.configure(state="normal" if key in self._homes else "disabled")
        if key in {"zcode", "opencode"}:
            self._database.pack(anchor="w", padx=12, pady=(6, 0), before=self._scope)
        else:
            self._database.pack_forget()
        self._scope.configure(text=(
            "可依次选择多个工具的数据根目录，点击「查看本机会话」一起应用。"
            "仅对本次运行的读取和导出有效，不改导入位置。" if custom
            else "目录由 CODEX_HOME 和 CLAUDE_CONFIG_DIR 决定。"
        ))
        self._destination.configure(text=(
            f"导入后保存在\n{session_clients.archive_root() / key}" if key in session_clients.ARCHIVE
            else f"导入到本机时写入\n{session_clients.home(key)}"
        ))

    def _choose(self):
        folder = filedialog.askdirectory(parent=self, title="选择客户端数据根目录", mustexist=True)
        if folder:
            self._homes[self._key] = Path(folder)
            self._show(self._key)

    def _default(self):
        self._homes.pop(self._key, None)
        self._show(self._key)

    def _choose_db(self):
        path = filedialog.askopenfilename(
            parent=self, title="选择本机的会话数据库", filetypes=[("SQLite", "*.db *.sqlite *.sqlite3")],
        )
        if path:
            self._homes[self._key] = Path(path)
            self._show(self._key)

    def _apply(self):
        self.destroy()
        self._on_select(self._key, self._homes.copy())

    def _open_archive(self):
        from core.session_migration import _local_directory_is_safe

        path = session_clients.archive_root()
        if not _local_directory_is_safe(path):
            show_toast(self, "暂无可打开的归档目录。导入归档类会话后会自动创建。", severity="warning")
            return
        if self._key in session_clients.ARCHIVE and _local_directory_is_safe(path / self._key):
            path = path / self._key
        try:
            os.startfile(str(path))
        except (AttributeError, OSError):
            show_toast(self, f"请在文件管理器中打开 {path}", severity="warning")
