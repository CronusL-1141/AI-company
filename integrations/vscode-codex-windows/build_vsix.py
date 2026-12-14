"""Build and validate the optional VS Code extension for an OS release."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

EXTENSION = Path(__file__).resolve().parent
EXTENSION_FILES = {
    "extension.js": "extension.js",
    "package.json": "package.json",
    "README.md": "readme.md",
    "LICENSE": "LICENSE.txt",
}
VSCE_PACKAGE = "@vscode/vsce@4.1.1"
VSIX_MANIFEST = "extension.vsixmanifest"
VSIX_IDENTITY = ".//{http://schemas.microsoft.com/developer/vsx-schema/2011}Identity"


def verify_vsix(archive: Path, source: Path) -> None:
    expected = {VSIX_MANIFEST, "[Content_Types].xml"}
    expected.update(f"extension/{name}" for name in EXTENSION_FILES.values())
    with zipfile.ZipFile(archive) as bundle:
        if sorted(bundle.namelist()) != sorted(expected) or bundle.testzip() is not None:
            raise ValueError("文件清单或校验和不符合发布要求")
        manifest = json.loads(bundle.read("extension/package.json"))
        original = json.loads((source / "package.json").read_text(encoding="utf-8"))
        fields = ("publisher", "name", "version", "main")
        if any(manifest[field] != original[field] for field in fields):
            raise ValueError("扩展清单与源码不符")
        identity = ET.fromstring(bundle.read(VSIX_MANIFEST)).find(VSIX_IDENTITY)
        if identity is None or (identity.get("Publisher"), identity.get("Id"), identity.get("Version")) != (
            original["publisher"], original["name"], original["version"],
        ):
            raise ValueError("VSIX 的发布者、扩展 ID 或版本与源码不符")


def build_vsix(output: Path) -> None:
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        staging = Path(scratch)
        for name in EXTENSION_FILES:
            source = EXTENSION.parents[1] / name if name == "LICENSE" else EXTENSION / name
            shutil.copyfile(source, staging / name)
        shutil.copyfile(EXTENSION / ".vscodeignore", staging / ".vscodeignore")
        archive = staging / output.name
        subprocess.run(
            ["npm", "exec", "--yes", f"--package={VSCE_PACKAGE}", "--", "vsce", "package",
             "--no-dependencies", "--allow-missing-repository", "--out", str(archive)],
            cwd=staging,
            check=True,
        )
        verify_vsix(archive, staging)
        archive.replace(output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="VSIX 输出路径")
    args = parser.parse_args()
    try:
        build_vsix(args.output)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError) as exc:
        print(f"无效的 VSIX：{exc}", file=sys.stderr)
        return 1
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"VSIX 打包失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
