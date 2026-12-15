"""Compute the installed Hook identities without invoking either host's installation command."""

import json
import runpy
import sys
from pathlib import Path


def main(materials: Path) -> None:
    sys.path.insert(0, str(materials / "src"))
    cc = runpy.run_path(str(materials / "install.py"))
    codex = runpy.run_path(str(materials / "scripts/codex_adapter.py"), run_name="_aiteam_desktop_codex_policy")
    print(json.dumps({host: policy["hook_release"](materials).name for host, policy in (("cc", cc), ("codex", codex))}))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
