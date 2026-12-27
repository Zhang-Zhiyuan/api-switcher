"""Partial workspace metadata must not bridge separate saved Codex logins."""
import json

import pytest

from core import account_transfer, profile_manager, sync_manager
import test_account_transfer_activation as harness
from test_account_identity_conflicts import _jwt
from test_account_transfer import _save
from test_remote_sync_transactions import _install_remote


transfer_machine = harness.transfer_machine


def _rotation(workspace, day):
    auth = harness._credentials("codex", revision=f"{workspace}-{day}")
    if workspace:
        auth["tokens"]["account_id"] = workspace
    else:
        auth["tokens"].pop("account_id")
    auth["last_refresh"] = f"2026-10-0{day}T00:00:00Z"
    return auth


@pytest.mark.parametrize("order", ["AB", "BA"])
@pytest.mark.parametrize("active", ["A", "B"])
def test_ambiguous_live_rotation_does_not_change_selected_workspace(transfer_machine, tmp_path, order, active):
    transfer_machine.use("local")
    auth = {"A": _rotation("A", 1), "B": _rotation("B", 3)}
    cards = {name: _save("codex", name, auth[name]) for name in order}
    profile_manager.set_active_codex_account(active)
    sparse = _rotation(None, 2)
    transfer_machine.live("codex", sparse)
    assert profile_manager.get_current_codex_account_name() is None
    assert profile_manager.get_codex_account_runtime_summary()["profile_name"] is None
    result = account_transfer.export_account_login(tmp_path / "selected.asxaccount", "", "codex", "A")
    assert account_transfer._read_payload(result.path, "")["credentials"] == auth["A"]
    assert not result.used_current_login
    assert not profile_manager.refresh_codex_account_snapshot_if_current("A")
    harness._activate("codex", "A")
    assert harness._read_live("codex") == auth["A"]
    assert profile_manager.get_current_codex_account_name() == "A"
    assert {k: profile_manager.get_codex_account_auth(card) for k, card in cards.items()} == auth
    others = [card for card in harness._saved("codex") if card.name not in cards]
    assert [profile_manager.get_codex_account_auth(card) for card in others] == [sparse]


@pytest.mark.parametrize("direction", ["push", "pull"])
def test_ambiguous_remote_rotation_never_replaces_explicit_workspace(transfer_machine, monkeypatch, direction):
    transfer_machine.use("local")
    auth = {"A": _rotation("A", 1), "B": _rotation("B", 3)}
    cards = {name: _save("codex", name, value) for name, value in auth.items()}
    transfer_machine.live("codex", _rotation(None, 2))
    files, _, _ = _install_remote(monkeypatch, "never")
    files["/remote/codex/config.toml"] = 'cli_auth_credentials_store = "file"\n'
    remote = _rotation(None, 4)
    files["/remote/codex/auth.json"] = json.dumps(remote)
    if direction == "push":
        sync_manager.sync_codex_account_to_server("remote", "A")
        assert json.loads(files["/remote/codex/auth.json"]) == auth["A"]
    else:
        sync_manager.pull_codex_account_from_server("remote")
        others = [card for card in harness._saved("codex") if card.name not in cards]
        assert [profile_manager.get_codex_account_auth(card) for card in others] == [remote]
    assert {k: profile_manager.get_codex_account_auth(card) for k, card in cards.items()} == auth
    assert harness._read_live("codex") == _rotation(None, 2)


def test_unique_workspace_still_accepts_legacy_rotation(transfer_machine):
    transfer_machine.use("local")
    card = _save("codex", "A", _rotation("A", 1))
    _save("codex", "other", harness._credentials("codex", identity="someone-else"))
    live = _rotation(None, 2)
    transfer_machine.live("codex", live)
    assert profile_manager.refresh_codex_account_snapshot_if_current("A")
    assert profile_manager.get_codex_account_auth(card) == live


def test_explicit_package_not_replaced_by_ambiguous_live_rotation(transfer_machine, tmp_path):
    transfer_machine.use("source")
    original = _rotation("A", 1)
    transfer_machine.live("codex", original)
    package = account_transfer.export_account_login(tmp_path / "one.asxaccount", "", "codex")
    transfer_machine.use("destination")
    other = _rotation(None, 2)
    other["tokens"]["id_token"] = _jwt({
        "email": "same-person@example.test", "sub": "same-person",
        "https://api.openai.com/auth": {"chatgpt_account_id": "B"},
    })
    card = _save("codex", "B", other)
    live = _rotation(None, 3)
    transfer_machine.live("codex", live)
    imported = account_transfer.import_account_login(package.path, "", "codex")
    assert harness._read_live("codex") == live
    harness._activate("codex", imported.account_name)
    assert harness._read_live("codex") == original
    assert profile_manager.get_codex_account_auth(card) == other


def _workspace_token(workspace):
    return _jwt({
        "email": "same-person@example.test", "sub": "same-person",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": workspace, "chatgpt_user_id": "user-42",
            "organization_id": "organization-7", "organizations": [{"id": "another-membership"}],
        },
    })


@pytest.mark.parametrize("field", ["id_token", "access_token"])
def test_inconsistent_workspace_claim_cannot_redirect_named_export_or_switch(transfer_machine, tmp_path, field):
    transfer_machine.use("local")
    original, mixed = _rotation("A", 1), _rotation("B", 3)
    mixed["tokens"][field] = _workspace_token("A")
    card = _save("codex", "A", original)
    bad = _save("codex", "mixed", mixed)
    transfer_machine.live("codex", mixed)
    assert not account_transfer._same_login("codex", original, mixed)
    assert not account_transfer._same_login("codex", mixed, original)
    assert not profile_manager.refresh_codex_account_snapshot_if_current("A")
    assert profile_manager.newest_saved_codex_account_auth(original) == original
    result = account_transfer.export_account_login(tmp_path / "chosen.asxaccount", "", "codex", "A")
    assert not result.used_current_login
    assert account_transfer._read_payload(result.path, "")["credentials"] == original
    assert profile_manager.codex_account_snapshot_check(bad)[0] == "error"
    with pytest.raises(ValueError, match="工作区"):
        account_transfer.export_account_login(tmp_path / "mixed.asxaccount", "", "codex")
    assert not (tmp_path / "mixed.asxaccount").exists()
    harness._activate("codex", "A")
    assert harness._read_live("codex") == original
    assert profile_manager.get_codex_account_auth(card) == original
    assert profile_manager.get_codex_account_auth(bad) == mixed
    assert len(harness._saved("codex")) == 2


def test_conflicting_token_workspaces_without_account_field_rejected_before_import(transfer_machine, monkeypatch):
    transfer_machine.use("local")
    mixed = _rotation(None, 1)
    mixed["tokens"]["id_token"] = _workspace_token("A")
    mixed["tokens"]["access_token"] = _workspace_token("B")
    monkeypatch.setattr(account_transfer, "_read_payload", lambda *_: {"profile_type": "codex", "credentials": mixed})
    with pytest.raises(ValueError, match="工作区") as error:
        account_transfer.import_account_login("synthetic.asxaccount", "", "codex")
    assert "synthetic" not in str(error.value)
    assert not harness._saved("codex")


def test_workspace_claims_do_not_conflict_with_user_or_organization_id(transfer_machine):
    transfer_machine.use("local")
    original, updated = _rotation("A", 1), _rotation("A", 3)
    updated["tokens"]["accountId"] = updated["tokens"].pop("account_id")
    updated["tokens"]["id_token"] = _workspace_token("A")
    updated["tokens"]["access_token"] = _workspace_token("A")
    _save("codex", "A", updated)
    assert account_transfer._same_login("codex", original, updated)
    assert profile_manager.newest_saved_codex_account_auth(original) == account_transfer._clean_credentials("codex", updated)
