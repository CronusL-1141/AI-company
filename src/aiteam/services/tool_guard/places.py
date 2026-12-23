"""Where a command runs, which repository its git calls are about, and what directories it makes.

The one reading of directories behind the teardown guard and the commit guard: line_walk
places every command of a line with it, and both guards judge the place it leaves.
"""

from __future__ import annotations

import os
from typing import NamedTuple

from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.look import Look


def is_relative(path: str) -> bool:
    return not os.path.isabs(expand_home(path))


# Where a cd leaves the shell (final review, task 8fd94cd7): one reading, for S4 and S5.
#   - A bare `cd` goes to $HOME, like `cd ~`.
#   - `cd -` goes back to $OLDPWD, a runtime value.
#   - A target the line cannot pin down (a name it does not know, a substitution,
#     `~user`) leaves the place unknown. A name whose value the line knows (a literal
#     assignment, a literal for loop) reads as that literal, a relative one against
#     the place the walk is at: `cd X && Y` runs Y at X, since a cd that fails ends
#     the chain; after `;` or a newline a literal and a known value are trusted alike
#     (a place that is not there when the guard looks is place_of's to judge).
#   - More than one operand (`cd a b`, or a value split into several): bash refuses it,
#     zsh swaps a part of $PWD; where the shell is, is unknown.
#   - Only a cd that runs in this shell moves it (lx.Run.here): `command cd`, `builtin cd`,
#     `time cd` are the builtin; `env cd`, `nohup cd`, `exec cd`, `sudo cd` run an
#     external program (macOS has /usr/bin/cd) and the shell stays where it is;
#     `command -v cd` only says what cd is.
# `$PWD` is the place the walk is at, while it knows it (line_walk.Walk._with_pwd).
_CD_OPERANDS = "cd 带了不止一个操作数（{operands}），bash 会报错不动、zsh 会替换当前路径里的一段，换到哪里判不出"


def cd_destination(words: list[str], at: int) -> tuple[str, str]:
    """Where the `cd` at `words[at]` takes the shell: (the directory as a word, "") or ("", what makes it unknown).

    `words` are expanded with the names the line knows, so a known value is a literal here.
    """
    i = at + 1
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        i += 1
        if words[i - 1] == "--":
            break
    if i == len(words):
        return "~", ""
    if i + 1 < len(words):
        return "", _CD_OPERANDS.format(operands=" ".join(words[i:]))
    target = words[i]
    if target == "-":
        return "", "$OLDPWD"
    if lx.is_indeterminate_token(target):
        return "", target
    return target, ""


def track_unresolved(unresolved: str, raw: str) -> str:
    """The runtime-only token a directory rests on after moving to `raw` ("" when none).

    A variable or substitution makes it unknowable; a relative step keeps whatever
    was unknown before; an absolute path starts over from known ground.
    """
    if lx.is_indeterminate_token(raw):
        return raw
    return unresolved if is_relative(raw) else ""


class Place(NamedTuple):
    """Where the shell is, as far as the line tells."""

    cwd: str
    unknown: str = ""  # the runtime-only token or the reason that makes `cwd` unknown ("" when known)
    why: dict = {}  # each name in `unknown` -> why it could not be read, as it stood then


def expand_home(path: str) -> str:
    """`~` and `~/...` as the shell expands them; any other word unchanged (other tilde forms are runtime values)."""
    return os.path.expanduser(path) if path == "~" or path.startswith("~/") else path


def resolve_path(raw: str, cwd: str) -> str:
    return os.path.abspath(os.path.join(cwd, expand_home(raw)))


def moved_into(dirs, cwd: str) -> tuple[str, list[str]]:
    """Where a command runs once the executors it runs under (`env -C <dir>`, `sudo -D <dir>`: lx.Run.dirs) have
    moved it from `cwd`: (directory, their directory operands as written). Every command S4 and S5 read, git
    or rm alike, takes its directory through here."""
    for raw in dirs:
        cwd = resolve_path(raw, cwd)
    return cwd, list(dirs)


# Variables that point git at another repository: as a prefix to git, GIT_DIR is read like --git-dir and
# GIT_COMMON_DIR cannot be told; set as a shell variable on the line, either makes every git after it unknown.
GIT_REPOSITORY_VARIABLES = ("GIT_DIR", "GIT_COMMON_DIR")


class GitCall(NamedTuple):
    """One git a command runs (git_invocations)."""

    cwd: str  # where its repository is found: S4 probes there, S5 asks which branch its HEAD is on
    args: list[str]  # its subcommand and the words after it
    dirs: list[str]  # its -C and git directory operands as written, in the order git applies them
    doubt: str = ""  # why its repository cannot be told from the line ("" when it can)


def git_invocations(tokens: list[str], cwd: str, runs: list[lx.Run] | None = None) -> list[GitCall]:
    """Every `git ...` a token list runs (lx.runs_of), placed by git's own options and the assignments it is run with.

    `git -C <dir>` and `--git-dir=` are how an agent avoids a `cd`, and probing the
    wrong repository answers a question nobody asked - measured as a full bypass of
    the branch-deletion guard. git applies every -C first, in order, then finds the
    repository a relative git directory names from there (git 2.39, measured). The
    operands come back as written, so a caller can tell a directory that only exists
    at runtime (`git -C "$W"`) from a real one.
    """
    calls: list[GitCall] = []
    for run, options, args in lx.git_calls(tokens, runs):
        place, dirs = moved_into(run.dirs, cwd)
        assigned = {found.name: found.value for found in map(lx.assignment, run.assigns)}
        git_dir = assigned.get("GIT_DIR")
        doubt = "前缀 GIT_COMMON_DIR 换了仓库的公共目录，git 用哪个仓库判不出" if "GIT_COMMON_DIR" in assigned else ""
        for option, value in options:
            if option == "-C":
                dirs.append(value)
                place = resolve_path(value, place)
            elif option == "--git-dir":
                git_dir = value
        if git_dir is not None:
            dirs.append(git_dir)
            repository = resolve_path(git_dir, place)
            if os.path.basename(repository) == ".git":
                place = os.path.dirname(repository)
            elif not lx.is_indeterminate_token(git_dir):
                doubt = doubt or f"git 的仓库目录 {git_dir} 不是某个 checkout 的 .git，落在哪个 checkout 判不出"
        calls.append(GitCall(place, args, dirs, doubt))
    return calls


# Commands that create the directory they name: a later command run there finds
# something that is not on disk when the guard looks.
_DIRECTORY_MAKERS = frozenset({"mkdir", "mv", "cp", "ln"})
# The git commands that make a checkout root, and which of their words names it: the one list of them,
# read by the effect table (made_by). A checkout root that is not there yet cannot carry a branch
# claim: S5's claims hang on checkout roots. Each entry: (command, action word or "" for none, options
# that take the next word as their value, which operand names the root, where it is without that one:
# "here" where the command runs, "url-name" the last name of the url it clones, "" none).
_CHECKOUT_ROOT_MAKERS = (
    ("init", "", frozenset({"-b", "--initial-branch", "--template", "--separate-git-dir", "--object-format",
                            "--ref-format"}), 0, "here"),
    ("clone", "", frozenset({"-b", "--branch", "-o", "--origin", "--depth", "--reference", "--reference-if-able",
                             "-c", "--config", "--template", "--separate-git-dir", "-u", "--upload-pack",
                             "--shallow-since", "--shallow-exclude", "-j", "--jobs", "--filter", "--server-option",
                             "--bundle-uri", "--ref-format"}), 1, "url-name"),
    ("worktree", "add", frozenset({"-b", "-B", "--reason"}), 0, ""),
)


def _checkout_roots_made(args: list[str]) -> list[str]:
    """The checkout root a git argument list makes, as written (relative to where it runs); [] for any other."""
    verb, action, rest = lx.git_subcommand(args)
    for maker, maker_action, takes_value, position, otherwise in _CHECKOUT_ROOT_MAKERS:
        if verb == maker and action == (maker_action or action):
            operands = _operands(rest if maker_action else args[1:], takes_value)
            if len(operands) > position:
                return [operands[position]]
            if otherwise == "url-name" and operands:
                return [operands[0].rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")]
            return ["."] if otherwise == "here" else []
    return []


def _operands(words: list[str], takes_value: frozenset) -> list[str]:
    """The operands among `words`: options skipped with the values of those in `takes_value`, all after `--`."""
    operands, i = [], 0
    while i < len(words):
        if words[i] == "--":
            return operands + words[i + 1:]
        if words[i].startswith("-") and len(words[i]) > 1:
            i += 2 if words[i] in takes_value else 1
        else:
            operands.append(words[i])
            i += 1
    return operands


def made_by(look: Look, words: list[str], cwd: str, runs: list[lx.Run]) -> list[tuple[str, bool]]:
    """What a command run in `cwd` makes, as (realpath, a checkout root): the effect table (design §3.5).

    mkdir makes each operand, with -p every level of it not there now; mv, cp, ln
    their target (_copied_to); a checkout root maker (_CHECKOUT_ROOT_MAKERS) its root
    and every level above it not there now. Nothing else makes anything the guards rely on.
    """
    made: list[tuple[str, bool]] = []
    for run in runs:
        name = lx.program_name(words[run.at])
        if name not in _DIRECTORY_MAKERS:
            continue
        place, _dirs = moved_into(run.dirs, cwd)
        flags, operands = lx.split_flags_operands(words[run.at + 1:run.end])
        if name == "mkdir":
            parents = any(f == "--parents" or (not f.startswith("--") and "p" in f[1:]) for f in flags)
            made += [(level, False) for op in operands for level in _levels(look, resolve_path(op, place), parents)]
        else:
            made += [(target, False) for target in _copied_to(look, operands, place)]
    for call in git_invocations(words, cwd, runs):
        for root in _checkout_roots_made(call.args):
            path = resolve_path(root, call.cwd)
            made += [(level, level == path) for level in _levels(look, path, True)]
    return [(look.real(path), root) for path, root in made]


def _levels(look: Look, path: str, above: bool) -> list[str]:
    """`path`, and with `above` every directory above it that is not there now (they get made with it)."""
    levels = [path]
    while above and not look.is_dir(os.path.dirname(levels[-1])) and os.path.dirname(levels[-1]) != levels[-1]:
        levels.append(os.path.dirname(levels[-1]))
    return levels


def _copied_to(look: Look, operands: list[str], cwd: str) -> list[str]:
    """What mv, cp or ln makes: into a directory that is already there, one entry per source; else the target.

    `cp a b .` puts two files into the directory it runs in and creates no directory.
    """
    if not operands:
        return []
    target = resolve_path(operands[-1], cwd)
    if len(operands) > 1 and look.is_dir(target):
        return [os.path.join(target, os.path.basename(source.rstrip("/"))) for source in operands[:-1]]
    return [target]


def is_under(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


def is_branch_switch(args: list[str]) -> bool:
    """`git checkout`/`git switch` moving HEAD; `git checkout [<tree>] -- <paths>` only restores files."""
    if not args or args[0] not in ("checkout", "switch"):
        return False
    return args[0] == "switch" or "--" not in args[:-1]
