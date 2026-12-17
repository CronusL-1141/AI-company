import hashlib
import json

from aiteam.services import agent_template_ledger as ledgers


def _put(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _hash(content):
    return hashlib.sha256(content).hexdigest()


def test_old_target_uses_receipt_only_for_its_exact_last_bytes(tmp_path):
    config, plugin = tmp_path / "config", tmp_path / "plugin"
    refresh = "commands/os-help.md"
    keep = "commands/os-status.md"
    remove = "skills/new-skill/references/help.md"
    outside = "skills/../../outside.md"
    current, previous, last_written = b"old target\n", b"older release\n", b"new target\r\n"
    active = {refresh: [_hash(current)], keep: sorted([_hash(current), _hash(previous)])}
    _put(plugin, ledgers.ASSET_LEDGER_IN_PLUGIN, json.dumps({"active": active, "retired": {}}).encode())
    _put(plugin, refresh, current)
    _put(plugin, keep, current)
    _put(config, refresh, last_written)
    _put(config, keep, previous)
    _put(config, remove, last_written)
    _put(tmp_path, "outside.md", last_written)
    known = {name: _hash(last_written) for name in (refresh, keep, remove, outside)}

    copies, warning = ledgers.classify_install_assets(config, plugin, known=known)

    assert warning is None
    assert {copy.name: ledgers.copy_action(copy) for copy in copies} == {
        refresh: "write",
        keep: None,
        remove: "remove",
    }
    by_name = {copy.name: copy for copy in copies}
    assert by_name[keep].state is ledgers.CopyState.MODIFIED
    assert {name: copy.original for name, copy in by_name.items()} == {
        refresh: last_written,
        keep: None,
        remove: last_written,
    }


def test_unreadable_ledger_disables_receipt_ownership(tmp_path):
    config, plugin = tmp_path / "config", tmp_path / "plugin"
    refresh = "commands/os-help.md"
    fill = "commands/os-status.md"
    remove = "commands/os-obsolete.md"
    _put(plugin, ledgers.ASSET_LEDGER_IN_PLUGIN, b"{")
    _put(plugin, refresh, b"new help\n")
    _put(plugin, fill, b"new status\n")
    _put(config, refresh, b"old help\n")
    _put(config, remove, b"old command\n")
    known = {refresh: _hash(b"old help\n"), remove: _hash(b"old command\n")}

    copies, warning = ledgers.classify_install_assets(config, plugin, known=known)

    assert isinstance(warning, ledgers.LedgerError)
    assert {copy.name: ledgers.copy_action(copy) for copy in copies} == {refresh: None, fill: "write"}
