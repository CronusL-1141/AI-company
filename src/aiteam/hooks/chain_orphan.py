#!/usr/bin/env python3
"""Did the plugin leave its hook chain behind?

A plugin install registers the chain in the config folder's settings.json, where it stays
when the plugin is removed or disabled: sessions then get a brief and notices about tools
they no longer have. The session-start hook and the service (for a prompt) ask here, with
their own hook_core.

Standard library only: hooks load this file by path.
"""

from __future__ import annotations

from pathlib import Path

# Every OS-owned global hook lives under this runtime directory, whether the command spells
# it as an absolute path or as ${CLAUDE_CONFIG_DIR:-...}/hooks/ai-team-os/. An http hook
# names the script it replaced the same way (http_hooks).
_MAIN_CHAIN_MARKER = "hooks/ai-team-os/"


def registered(settings: dict) -> bool:
    """Does this settings.json register the OS main chain?"""
    hooks = settings.get("hooks")
    return isinstance(hooks, dict) and any(
        _MAIN_CHAIN_MARKER in str(hook.get("command", "")).replace("\\", "/")
        for groups in hooks.values() if isinstance(groups, list)
        for group in groups if isinstance(group, dict)
        for hook in group.get("hooks", []) if isinstance(hook, dict)
    )


def orphaned(core, config_dir: Path, data_dir: Path) -> bool:
    """The plugin installed this config folder's hook chain, and the plugin is now removed or disabled.

    Only an owner record saying "plugin" counts as evidence: a source owner is never an
    orphan, and no record is unknown, not "plugin" (a source install whose data directory
    had moved away was reported as orphaned, task b7d973fd). A chain installed before
    records existed goes by the older machine-wide rule (hook_core.main_chain_owner). The
    chain has an owner while any one ai-team-os@* plugin is installed and not disabled
    (hook_core.enabled_plugin_installs). File reads only, independent of the service.
    """
    return (registered(core._json_object(config_dir / "settings.json") or {})
            and core.main_chain_owner(data_dir).get("installed_by") == "plugin"
            and not core.enabled_plugin_installs(config_dir))
