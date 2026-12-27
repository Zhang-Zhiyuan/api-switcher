"""Explicit local API sharing with the selected programming client."""
import customtkinter as ctk

from core import tool_provider
from ui.dialogs.modal_dialog import RestoreGrabDialog
from ui.theme import COLORS, bind_wraplength, button_style, center_window, combo_style, font, input_style
from ui.widgets.toast import show_toast


def share_api(master, kind, name):
    try:
        source = tool_provider.describe(kind, name)
    except ValueError as exc:
        show_toast(master, str(exc), severity="warning")
        return
    except Exception:
        show_toast(master, "无法加载 API 配置，请刷新后重试。", is_error=True)
        return
    ToolProviderDialog(master, source)


class ToolProviderDialog(RestoreGrabDialog):
    def __init__(self, master, source):
        super().__init__(master)
        self._source = source
        self.title("用于其他工具")
        self.geometry("530x524")
        self.minsize(370, 340)
        self.configure(fg_color=COLORS["app_bg"])
        self.bind("<Escape>", lambda _event: self.destroy())
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=20, pady=(8, 18))
        self._save = ctk.CTkButton(footer, text="确认写入", command=self._install, **button_style("primary"))
        self._save.pack(side="right")
        ctk.CTkButton(footer, text="取消", width=92, command=self.destroy,
                      **button_style("secondary")).pack(side="left")
        body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=10, pady=(10, 0))

        def label(text, color="text", size=13, weight="normal"):
            item = ctk.CTkLabel(body, text=text, font=font(size, weight), text_color=COLORS[color],
                                justify="left", anchor="w", width=1)
            item.pack(fill="x", padx=8, pady=(6, 0))
            bind_wraplength(body, item, padding=28, min_width=180)
            return item

        label("将 API 添加到其他工具", size=18, weight="bold")
        self._client = ctk.CTkComboBox(body, state="readonly", values=["ZCode", "OpenCode"],
                                       command=self._select, **combo_style())
        self._client.pack(fill="x", padx=8, pady=(12, 4))
        protocol = "Anthropic Messages" if source.kind == "claude" else "OpenAI Responses"
        label(f"供应商　{source.name}\n协议　　{protocol}")
        label(source.base_url, "muted")
        if source.kind == "claude":
            label("目标工具按 API Key 认证。仅接受 Bearer 的网关可能不兼容。", "warning", 12)
        label("目标工具使用的模型 ID")
        self._model = ctk.CTkEntry(body, placeholder_text="填写服务商提供的完整模型 ID", **input_style())
        self._model.pack(fill="x", padx=8, pady=(2, 0))
        self._model.insert(0, source.model)
        self._default = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(body, text="同时设为目标工具的默认模型", variable=self._default,
                        font=font(13), checkbox_width=18, checkbox_height=18).pack(
            anchor="w", padx=8, pady=(14, 4))
        self._target = label("", "muted", 12)
        label("目标配置文件将以明文保存 API 密钥。仅在信任此设备时写入。"
              "不会切换当前 API 或复制账号登录信息。", "warning", 12)
        self._client.set("ZCode")
        self._select("ZCode")
        center_window(self, master)
        self.grab_set()

    def _select(self, name):
        self._default.set(False)
        try:
            self._path = tool_provider.destination(name)
        except (ValueError, OSError):
            self._target.configure(text="无法确定目标工具的配置目录。")
            self._save.configure(state="disabled")
            return
        self._target.configure(text=f"写入位置\n{self._path}")
        self._save.configure(state="normal", text=f"写入 {name}")

    def _install(self):
        client = self._client.get()
        try:
            tool_provider.install(self._source, client, self._path, make_default=self._default.get(),
                                  model=self._model.get())
        except ValueError as exc:
            show_toast(self, str(exc), severity="warning")
            return
        except Exception:
            show_toast(self, "写入失败，请检查配置文件及目录权限。", is_error=True)
            return
        self.destroy()
        show_toast(self.master, f"已添加到 {client}。请重开客户端并在模型列表中确认。")
