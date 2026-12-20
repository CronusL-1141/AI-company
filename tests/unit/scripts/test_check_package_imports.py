"""scripts/check_package_imports.py, the check ci.yml's python-floor job runs on the oldest supported
Python: what it counts as a problem, and the tree as it is on the Python running the tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import script_module

check = script_module("check_package_imports")


def test_the_floor_and_the_optional_imports_come_from_pyproject(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nrequires-python = ">= 3.11"\n[project.optional-dependencies]\n'
                         'graphs = ["langchain-core>=0.3", "Zope.Interface"]\ndev = ["pytest>=9"]\n', encoding="utf-8")
    assert check.floor_version(pyproject) == "3.11"
    assert check.optional_imports(pyproject) == {"langchain_core", "zope"}
    pyproject.write_text('[project]\nrequires-python = ">=3.11,<4"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="requires-python"):
        check.floor_version(pyproject)


def test_a_name_this_python_lacks_is_a_problem_and_a_missing_optional_extra_is_not(tmp_path: Path,
                                                                                    monkeypatch) -> None:
    """The v1.19.0 candidate's break: a module importing a standard library name newer than the Python."""
    package = "floor_probe"
    modules = {
        "__init__.py": "",
        "__main__.py": "raise SystemExit('ran the command line')\n",
        "fine.py": "import itertools\n",
        "newer.py": "from itertools import a_name_no_python_has\n",
        "exits.py": "raise SystemExit(3)\n",
        "extra.py": "import optional_dependency.part\n",
        "graphs/__init__.py": "import optional_dependency\n",
        "graphs/leaf.py": "",
    }
    for relative, text in modules.items():
        (tmp_path / package / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / package / relative).write_text(text, encoding="utf-8")
    monkeypatch.syspath_prepend(tmp_path)
    try:
        problems = check.import_errors(package, optional=frozenset({"optional_dependency"}))
    finally:
        for name in [name for name in sys.modules if name.partition(".")[0] == package]:
            del sys.modules[name]
    assert [problem.partition(":")[0] for problem in problems] == [f"{package}.exits", f"{package}.newer"]
    assert "a_name_no_python_has" in problems[1]


def test_a_file_this_python_cannot_compile_is_named_with_its_line(tmp_path: Path) -> None:
    files = {"install.py": "print('installed')\n", "src/pkg/good.py": "x = 1\n", "src/pkg/bad.py": "x = 1\ndef f(:\n",
             "src/pkg/__pycache__/ignored.py": "def (\n"}
    for relative, text in files.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(text, encoding="utf-8")
    [problem] = check.compile_errors(tmp_path, ("install.py", "src"))
    assert problem.startswith(f"{Path('src/pkg/bad.py')}:2: ")


def test_the_tree_compiles_and_imports_on_this_python(tmp_path: Path) -> None:
    """The job's check on the Python running the tests: a module added that does not import on its own,
    or a script that refuses to, fails here before it fails the push."""
    result = subprocess.run([sys.executable, check.__file__], capture_output=True, text=True, timeout=300,
                            cwd=tmp_path, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert result.returncode == 0, result.stdout + result.stderr
