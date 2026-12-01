"""The link rule's package name: the module itself lives in ``aiteam/hooks/managed_paths.py``.

docs/atomic-install-design.md D8: the one implementation ships inside every hook
version folder (the plugin's self-heal and the main chain removal can only load what
is beside them), so the package reads it from the hook folder, the way it reads the
path section from ``hook_core``. Importing this name gives that very module object,
so a test that patches ``aiteam.services.managed_paths.X`` patches the rule itself.
"""

import sys

from aiteam.hooks import managed_paths as _rule

sys.modules[__name__] = _rule
