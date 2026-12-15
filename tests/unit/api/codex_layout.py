"""Build independent default and linked account homes in a temporary user directory."""

from pathlib import Path

# Account profiles share directories. Config and SQLite files in the profile
# root stay local and are created by the test or by the native CLI.
_SHARED = (
    "sessions", "archived_sessions", "thread-writer-locks", "sqlite", "hooks",
    "agents", "archives", "attachments", "automations", "bin", "cache",
    "generated_images", "memories", "packages", "rollout-migrations",
    "shell_snapshots", "tools", "tui-thread-reference-capabilities", "vendor_imports",
)


def make_codex_home(root: Path, *, linked: bool) -> Path:
    default = root.resolve() / ".codex"
    home = default.parent / "accounts" / "test" / "home" if linked else default
    home.mkdir(parents=True, exist_ok=True)
    for name in _SHARED:
        shared = default / name
        shared.mkdir(parents=True, exist_ok=True)
        if linked:
            (home / name).symlink_to(shared, target_is_directory=True)
    return home
