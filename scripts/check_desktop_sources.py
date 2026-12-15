#!/usr/bin/env python3
"""Check the desktop shell and distribution sources before building a release."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.check_api_address import URL_PATTERN  # noqa: E402
from scripts.check_data_paths import TEXT_PATTERN  # noqa: E402

_REQUIRED = ("desktop/build.py", "desktop/bundle/assembly.py", "desktop/launcher/main.rs",
             "desktop/packaging/payload.py", "desktop/shell/src/main.rs", "desktop/release/native.py",
             "desktop/installer_check/media.py", "desktop/shell/windows/installer-hooks.nsh",
             ".github/workflows/desktop.yml")
_MANIFEST = "desktop/shell/tauri.conf.json"
# The Rust unit-test modules use example origins. Never omit code following the module.
_RUST_TESTS = re.compile(r"(?ms)^#\[cfg\(test\)]\s*mod tests \{.*?^}$")
_ENVIRONMENT = re.compile(r"""(?:-m[\s"',]+venv\b|\.venv[/\\]|virtualenv|venv\.create|activate_this)""")


def _production_files(root: Path):
    yield root / "desktop/build.py"
    for folder in ("bundle", "launcher", "packaging", "shell", "installer_check", "release"):
        for directory, children, files in os.walk(root / "desktop" / folder):
            children[:] = [child for child in children if child not in {"target", "payload", "node_modules", "gen"}]
            for name in files:
                if Path(name).suffix in {".py", ".rs", ".sh", ".ps1", ".nsi", ".nsh", ".html", ".toml", ".json"}:
                    yield Path(directory) / name
    yield root / ".github/workflows/release.yml"
    yield from (root / ".github/workflows").glob("*desktop*.yml")


def _shell_manifest(root: Path) -> list[str]:
    try:
        document = json.loads((root / _MANIFEST).read_text(encoding="utf-8"))
        application = document["app"]
        capabilities = application["security"]["capabilities"]
        if (application.get("withGlobalTauri") is not False or application.get("windows") != []
                or capabilities != [{"identifier": "no-webview-ipc", "local": False, "permissions": []}]):
            return [f"{_MANIFEST} 必须显式禁止网页原生命令并由程序创建窗口"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [f"无法读取 {_MANIFEST} 的窗口能力配置"]
    return []


def check(root: Path) -> list[str]:
    errors = _shell_manifest(root)
    errors.extend(f"缺少桌面交付入口 {name}" for name in _REQUIRED if not (root / name).is_file())
    for file in _production_files(root):
        if not file.is_file():
            continue
        source = file.read_text(encoding="utf-8")
        if file.suffix == ".rs":
            source = _RUST_TESTS.sub(lambda part: "\n" * part.group().count("\n"), source)
        for number, line in enumerate(source.splitlines(), 1):
            if _ENVIRONMENT.search(line) or TEXT_PATTERN.search(line) or URL_PATTERN.search(line):
                errors.append(f"{file.relative_to(root)}:{number} 请核对解释器、宿主路径和 API 地址")
    return errors


if __name__ == "__main__":
    failures = check(ROOT)
    print("\n".join(failures) or "桌面入口、解释器、宿主路径、回环地址与网页权限已核对")
    sys.exit(bool(failures))
