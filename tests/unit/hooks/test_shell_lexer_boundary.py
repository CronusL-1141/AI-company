"""shell_lexer's boundary (task a13520b9): the hook files use it through its public names alone, and it needs
nothing of theirs. A name a caller reaches past __all__ for, or one with a leading underscore, is red here, and
so is a public signature that names a private type."""

from __future__ import annotations

import ast
import pathlib

import pytest

from aiteam.hooks import workflow_reminder as wr

lx = wr._sibling("shell_lexer.py")

_REPO = pathlib.Path(__file__).resolve().parents[3]
_HOOK_DIRS = (_REPO / "src" / "aiteam" / "hooks", _REPO / "plugin" / "hooks")
_MODULE = "shell_lexer"
_LOADERS = frozenset({"_load_sibling", "_sibling"})


def _dotted(node: ast.AST) -> str:
    """`a.b.c` for a name or an attribute chain of names; "" for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = _dotted(node.value)
        return f"{head}.{node.attr}" if head else ""
    return ""


def _is_module(dotted: str) -> bool:
    """`shell_lexer` itself, bare or under its package (`aiteam.hooks.shell_lexer`)."""
    return dotted == _MODULE or dotted.endswith("." + _MODULE)


def _loads_it(value: ast.AST | None) -> bool:
    """`_load_sibling("shell_lexer.py")`, `_sibling(...)`, `wr._sibling(...)`, the file named by keyword too
    (`filename="shell_lexer.py"`)."""
    if not isinstance(value, ast.Call):
        return False
    loader = value.func.id if isinstance(value.func, ast.Name) else getattr(value.func, "attr", "")
    named = [*value.args[:1], *(keyword.value for keyword in value.keywords)]
    return loader in _LOADERS and any(isinstance(arg, ast.Constant) and arg.value == f"{_MODULE}.py"
                                      for arg in named)


def _module_names(tree: ast.Module) -> set[str]:
    """The dotted names a file reaches shell_lexer by: `import shell_lexer [as x]`, `import pkg.shell_lexer
    [as x]`, `from . import shell_lexer [as x]`, `from pkg import shell_lexer [as x]`, `x = _load_sibling(
    "shell_lexer.py")` (annotated or not)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name for alias in node.names if _is_module(alias.name))
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names if alias.name == _MODULE)
        elif isinstance(node, ast.Assign) and _loads_it(node.value):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and _loads_it(node.value) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _names_used(source: str) -> set[str]:
    """Every name of shell_lexer a file's source uses: imported from it (`from [pkg.|.]shell_lexer import x`),
    or read off a name it reaches the module by (_module_names)."""
    tree = ast.parse(source)
    modules = _module_names(tree)
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and _is_module(node.module):
            used.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Attribute) and (_dotted(node.value) in modules or _loads_it(node.value)):
            used.add(node.attr)  # off a name bound to it, or off the loading call itself
    return used


def _file_names_used(path: pathlib.Path) -> set[str]:
    return _names_used(path.read_text(encoding="utf-8"))


def _callers() -> list[pathlib.Path]:
    return [path for directory in _HOOK_DIRS for path in sorted(directory.glob("*.py"))
            if path.name != f"{_MODULE}.py" and _file_names_used(path)]


def test_the_hook_reads_the_line_through_shell_lexer():
    """Not vacuous: both copies of workflow_reminder are callers."""
    assert {path.name for path in _callers()} >= {"workflow_reminder.py"}
    assert len([path for path in _callers() if path.name == "workflow_reminder.py"]) == len(_HOOK_DIRS)


@pytest.mark.parametrize("path", _callers(), ids=lambda path: f"{path.parent.parent.name}/{path.name}")
def test_callers_use_its_public_names_alone(path):
    used = _file_names_used(path)
    private = sorted(name for name in used if name.startswith("_"))
    assert not private, f"{path.name} reaches into shell_lexer: {private}"
    unoffered = sorted(used - set(lx.__all__))
    assert not unoffered, f"{path.name} uses names shell_lexer does not offer: {unoffered}"


# Each way the repository reaches a module, with a private name read off it: the check must see every one.
_PRIVATE_REACHES = [
    pytest.param("import shell_lexer as lx\nlx._Budget", id="bare-import"),
    pytest.param("import shell_lexer\nshell_lexer._Budget", id="bare-import-unaliased"),
    pytest.param("import aiteam.hooks.shell_lexer as lx\nlx._Budget", id="package-import"),
    pytest.param("import aiteam.hooks.shell_lexer\naiteam.hooks.shell_lexer._Budget", id="package-import-unaliased"),
    pytest.param("from . import shell_lexer as lx\nlx._Budget", id="relative-import"),
    pytest.param("from aiteam.hooks import shell_lexer as lx\nlx._Budget", id="from-package-import"),
    pytest.param("from aiteam.hooks import shell_lexer\nshell_lexer._Budget", id="from-package-import-unaliased"),
    pytest.param("from .shell_lexer import _Budget", id="relative-from-module"),
    pytest.param("from shell_lexer import _Budget", id="from-module"),
    pytest.param("from aiteam.hooks.shell_lexer import _Budget", id="from-package-module"),
    pytest.param('lx = _load_sibling("shell_lexer.py")\nlx._Budget', id="loader"),
    pytest.param('lx: object = _load_sibling("shell_lexer.py")\nlx._Budget', id="annotated-loader"),
    pytest.param('lx = wr._sibling("shell_lexer.py")\nlx._Budget', id="loader-of-another-module"),
    pytest.param('lx = _load_sibling(filename="shell_lexer.py")\nlx._Budget', id="loader-by-keyword"),
    pytest.param('_sibling("shell_lexer.py")._Budget', id="off-the-loading-call"),
]


@pytest.mark.parametrize("source", _PRIVATE_REACHES)
def test_every_way_of_reaching_it_is_seen(source):
    assert _names_used(source) == {"_Budget"}, source


def test_a_namesake_elsewhere_is_not_it():
    assert _names_used("import other_lexer as lx\nlx._x\nfrom . import shell_lexers as sl\nsl._y") == set()


def _private_members() -> set[str]:
    """What shell_lexer's classes keep to themselves: their methods and attributes with one leading underscore."""
    tree = ast.parse((_HOOK_DIRS[0] / f"{_MODULE}.py").read_text(encoding="utf-8"))
    members: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("_") and not node.name.startswith("__"):
            members.add(node.name)
        elif isinstance(node, ast.Attribute) and _dotted(node.value) == "self" and node.attr.startswith("_"):
            members.add(node.attr)
    return members


def _members_touched(source: str) -> set[str]:
    """What a caller reads off an object of shell_lexer's that it keeps to itself (its own `self._x` aside)."""
    own = _private_members()
    return {node.attr for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Attribute)
            and node.attr in own and _dotted(node.value) not in ("self", "cls")}


@pytest.mark.parametrize("path", _callers(), ids=lambda path: f"{path.parent.parent.name}/{path.name}")
def test_callers_touch_nothing_its_objects_keep_to_themselves(path):
    """What it hands out (Syntax, a Run, a Script) is used through what it offers: no caller reads the frames of
    the syntax, say, to tell a case pattern from a subshell itself."""
    touched = sorted(_members_touched(path.read_text(encoding="utf-8")))
    assert not touched, f"{path.name} touches what shell_lexer keeps to itself: {touched}"


def test_a_caller_reading_the_syntax_frames_is_seen():
    assert _members_touched("frame = walk.syntax._frames[-1]") == {"_frames"}
    assert _members_touched("self._frames = []") == set()  # a caller's own attribute is its own business


def test_every_public_name_is_there():
    missing = [name for name in lx.__all__ if not hasattr(lx, name)]
    assert not missing and not any(name.startswith("_") for name in lx.__all__), missing


def _annotation_names(annotation: ast.AST | None) -> set[str]:
    """The names an annotation refers to, a string annotation (`"_Budget | None"`) read as the code it holds."""
    if annotation is None:
        return set()
    names = set()
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names |= _annotation_names(ast.parse(node.value, mode="eval"))
    return names


def _public_annotations(tree: ast.Module, public: set[str]):
    """(where, names) for each annotation a caller sees: the parameters and results of the public functions,
    the public methods and the fields of the public classes."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in public:
            yield from _signature_annotations(node.name, node)
        elif isinstance(node, ast.ClassDef) and node.name in public:
            for member in node.body:
                if isinstance(member, ast.FunctionDef) and not member.name.startswith("_"):
                    yield from _signature_annotations(f"{node.name}.{member.name}", member)
                elif isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
                    yield f"{node.name}.{member.target.id}", _annotation_names(member.annotation)


def _signature_annotations(where: str, function: ast.FunctionDef):
    arguments = function.args
    for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
        yield f"{where}({argument.arg})", _annotation_names(argument.annotation)
    yield f"{where} ->", _annotation_names(function.returns)


@pytest.mark.parametrize("directory", _HOOK_DIRS, ids=lambda directory: directory.parent.name)
def test_its_public_signatures_name_no_private_type(directory):
    """What a caller is handed or hands in is public: a private type in a public signature (`reads(...,
    budget: "_Budget | None")`) is its internals leaking into the caller."""
    tree = ast.parse((directory / f"{_MODULE}.py").read_text(encoding="utf-8"))
    leaks = {where: sorted(name for name in names if name.startswith("_"))
             for where, names in _public_annotations(tree, set(lx.__all__))}
    assert not {where: names for where, names in leaks.items() if names}


def test_it_imports_the_standard_library_alone():
    """Loaded before the watchdog is armed (design §4.0): nothing of the hook, nothing that may hang."""
    for directory in _HOOK_DIRS:
        tree = ast.parse((directory / f"{_MODULE}.py").read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                     if isinstance(node, ast.ImportFrom) and node.module}
        assert imported <= {"functools", "re", "typing"}, imported


def test_the_walks_variable_table_is_the_names_it_declares():
    """The reader asks the walk's names only what its own protocol says (shell_lexer.Names)."""
    assert isinstance(wr._Names(), lx.Names)
