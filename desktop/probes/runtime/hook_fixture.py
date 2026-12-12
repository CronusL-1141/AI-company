"""Run from the real hook entry stub's chosen version directory."""

import runpy
from pathlib import Path

from b0_runtime_fixture import main

support = Path(__file__).with_name("hook_core.py").resolve()
hook_core = runpy.run_path(str(support))
main("hook", {"file": str(support), "data_dir": str(hook_core["os_data_dir"]().resolve())})
