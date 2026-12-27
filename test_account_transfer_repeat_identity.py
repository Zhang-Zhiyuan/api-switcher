"""Re-import the same portable login before activating it on a second machine."""
import pytest

from core import account_transfer, profile_manager
import test_account_transfer_activation as harness


transfer_machine = harness.transfer_machine


@pytest.mark.parametrize("kind", ["codex", "claude"])
@pytest.mark.parametrize("active", [False, True])
def test_repeated_same_identity_import_preserves_both_token_pairs(transfer_machine, kind, active):
    package, incoming = transfer_machine.exported(kind)
    local = harness._credentials(kind, revision="other-device")
    transfer_machine.live(kind, local)
    if active:
        saved = harness._save_current(kind, incoming)
        select = (profile_manager.set_active_codex_account if kind == "codex"
                  else profile_manager.set_active_claude_account)
        select(saved.name)

    first = account_transfer.import_account_login(package, harness.PASSWORD, kind)
    assert first.created_new
    if active:
        assert first.account_name != saved.name
    before = dict(transfer_machine.secrets)
    repeated = account_transfer.import_account_login(package, harness.PASSWORD, kind)
    assert not repeated.created_new and repeated.account_name == first.account_name
    assert transfer_machine.secrets == before and len(harness._saved(kind)) == 2
    assert harness._token_pair(kind, harness._read_live(kind)) == harness._token_pair(kind, local)

    harness._activate(kind, repeated.account_name)
    assert harness._token_pair(kind, harness._read_live(kind)) == harness._token_pair(kind, incoming)
    assert any(harness._token_pair(kind, harness._saved_value(kind, item)) == harness._token_pair(kind, local)
               for item in harness._saved(kind))


@pytest.mark.parametrize("kind", ["codex", "claude"])
def test_active_duplicate_is_reserved_even_when_it_is_last_in_the_list(transfer_machine, kind):
    package, incoming = transfer_machine.exported(kind)
    original = harness._save_current(kind, incoming)
    local = harness._credentials(kind, revision="destination")
    transfer_machine.live(kind, local)
    duplicate = account_transfer.import_account_login(package, harness.PASSWORD, kind)
    assert duplicate.created_new and duplicate.account_name != original.name
    select = (profile_manager.set_active_codex_account if kind == "codex"
              else profile_manager.set_active_claude_account)
    select(duplicate.account_name)
    repeated = account_transfer.import_account_login(package, harness.PASSWORD, kind)
    assert not repeated.created_new and repeated.account_name == original.name
    harness._activate(kind, repeated.account_name)
    assert harness._token_pair(kind, harness._read_live(kind)) == harness._token_pair(kind, incoming)
    safety = next(item for item in harness._saved(kind) if item.name == duplicate.account_name)
    assert harness._token_pair(kind, harness._saved_value(kind, safety)) == harness._token_pair(kind, local)
