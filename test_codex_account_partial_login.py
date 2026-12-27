"""A partial live login must never replace a complete portable Codex snapshot."""

import json

import pytest

from core import account_transfer, profile_manager, sync_manager
import test_account_transfer_activation as harness
import test_codex_ssh_token_freshness_review as ssh


transfer_machine = harness.transfer_machine
remote_accounts = ssh.remote_accounts


@pytest.mark.parametrize("missing", ["refresh_token", "access_token", "id_token"])
def test_import_and_activate_with_partial_live_auth(transfer_machine, missing):
    package, incoming = transfer_machine.exported("codex")
    partial = harness._credentials("codex", revision="partial")
    partial["tokens"].pop(missing)
    partial["last_refresh"] = "2026-10-05T12:00:00Z"
    transfer_machine.live("codex", partial)
    result = account_transfer.import_account_login(package, harness.PASSWORD, "codex")
    assert harness._read_live("codex") == partial
    harness._activate("codex", result.account_name)
    assert harness._read_live("codex") == incoming
    profile = next(item for item in harness._saved("codex") if item.name == result.account_name)
    assert profile_manager.get_codex_account_auth(profile) == incoming


@pytest.mark.parametrize("source", ["refresh", "import"])
@pytest.mark.parametrize("invalid", ["missing-refresh", "malformed-id", "external"])
def test_partial_file_cannot_destroy_complete_card(transfer_machine, source, invalid):
    transfer_machine.use("local")
    complete = harness._credentials("codex")
    card = harness._save_current("codex", complete)
    partial = harness._credentials("codex", revision="partial")
    if invalid == "missing-refresh":
        partial["tokens"].pop("refresh_token")
    elif invalid == "malformed-id":
        partial["tokens"]["id_token"] = "invalid"
    else:
        partial["auth_mode"] = "chatgptAuthTokens"
    transfer_machine.live("codex", partial)
    if source == "refresh":
        assert not profile_manager.refresh_codex_account_snapshot_if_current(card.name)
    else:
        assert profile_manager.import_current_codex_account().name == card.name
    assert profile_manager.get_codex_account_auth(card) == complete
    assert harness._read_live("codex") == partial


@pytest.mark.parametrize("direction", ["pull", "push"])
@pytest.mark.parametrize("incomplete", ["local", "remote"])
def test_sync_favors_complete_same_account_over_partial_with_newer_timestamp(remote_accounts, direction, incomplete):
    complete = ssh._auth("complete", "2026-10-01T00:00:00Z")
    partial = ssh._auth("partial", "2026-10-04T00:00:00Z")
    partial["tokens"].pop("refresh_token")
    remote_path = "/remote/codex/auth.json"
    remote_accounts.auth = partial if incomplete == "local" else complete
    remote_accounts.files[remote_path] = json.dumps(partial if incomplete == "remote" else complete)
    if direction == "pull":
        message = sync_manager.pull_codex_account_from_server("remote")
        assert remote_accounts.auth == complete
        if incomplete == "remote":
            assert "不完整" in message and not remote_accounts.saved
    else:
        message = sync_manager.sync_codex_account_to_server("remote", "official")
        assert json.loads(remote_accounts.files[remote_path]) == complete
        if incomplete == "local":
            assert "不完整" in message
