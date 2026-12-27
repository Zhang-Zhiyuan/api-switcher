"""Track ownership of pending node text without touching proxy or disk state."""

REPLACE_MANUAL = "替换手工配置"


def _text(widget):
    if widget is None:
        return ""
    try:
        return widget.get("1.0", "end").strip()
    except Exception:
        # An unreadable editor must not be treated as disposable empty input.
        return None


def remember_generated_node(owner, text, profile_id):
    owner.__dict__["_generated_node_draft"] = (str(profile_id or ""), str(text).strip())


def forget_generated_node(owner):
    owner.__dict__.pop("_generated_node_draft", None)


def has_manual_node_draft(owner, widget):
    text = _text(widget)
    if text is None:
        return True
    generated = owner.__dict__.get("_generated_node_draft")
    return bool(text) and (generated is None or text != generated[1])


def manual_priority(pending_label):
    return f"{pending_label} · 手工配置优先，点「{REPLACE_MANUAL}」可改用所选节点"


def bind_node_draft_editor(owner, widget, button, set_summary, pending_label, get_picker, get_profile_id):
    """Keep the action and summary accurate even while the editor is folded."""
    original = button.cget("text")

    def sync_action(manual):
        label = REPLACE_MANUAL if manual else original
        if button.cget("text") != label:
            button.configure(text=label)

    def edited(_event):
        if not widget.edit_modified():
            return
        widget.edit_modified(False)
        manual = has_manual_node_draft(owner, widget)
        sync_action(manual)
        if manual:
            set_summary(manual_priority(pending_label), "warning")
        else:
            # Clearing the editor restores the picker fallback used at launch.
            picker = get_picker()
            selected = picker.selected_item() if picker else None
            name = selected.display_name() if selected else ""
            if selected and not _text(widget):
                # The summary now belongs to this subscription, even if no
                # generated YAML remains. Invalidate it on a profile switch.
                remember_generated_node(owner, "", get_profile_id())
            set_summary(f"{pending_label} · {name or '未选择'}", "info" if name else "warning")

    widget.bind("<<Modified>>", edited, add="+")
    # Programmatic writes have their own summary (including file parse errors).
    owner._sync_node_draft_action = sync_action
    generated = owner.__dict__.get("_generated_node_draft")
    if generated and not _text(widget):
        # A row can be selected before the Win11 editor is constructed.
        replace_editor_text(owner, widget, generated[1], manual=False)


def replace_editor_text(owner, widget, text, *, manual):
    if widget is None:
        return
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    sync_action = owner.__dict__.get("_sync_node_draft_action")
    if sync_action:
        widget.edit_modified(False)
        sync_action(manual and bool(text.strip()))


def subscription_ready_message(count, *, selected, manual):
    prefix = f"订阅已保存到本机缓存；识别到 {count} 个节点。"
    if manual:
        return prefix + "已保留手工配置，未替换待用节点。", "info"
    if selected:
        return prefix + "已填入当前选择。", "success"
    return prefix + "没有可自动选择的非香港节点；香港节点仍可手动选择。", "warning"


def discard_generated_node(owner, widget, set_summary, pending_label):
    generated = owner.__dict__.get("_generated_node_draft")
    text = _text(widget)
    if generated is not None:
        if text in ("", generated[1]):
            replace_editor_text(owner, widget, "", manual=False)
            set_summary(f"{pending_label}: 未选择；请选择当前订阅的节点", "warning")
        forget_generated_node(owner)
    if has_manual_node_draft(owner, widget):
        set_summary(manual_priority(pending_label), "warning")


def switch_node_draft_source(owner, widget, profile_id, set_summary, pending_label):
    """Discard only an unchanged generated draft from another subscription."""
    generated = owner.__dict__.get("_generated_node_draft")
    if generated is not None and generated[0] != str(profile_id or ""):
        discard_generated_node(owner, widget, set_summary, pending_label)
    elif has_manual_node_draft(owner, widget):
        set_summary(manual_priority(pending_label), "warning")
