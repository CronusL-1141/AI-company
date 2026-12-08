"""A shell line as written, read the way the hook's guards read it (docs/worktree-teardown-guard-design.md §3.5,
§4.0).

Read without the disk and without a deadline. workflow_reminder loads it before arming its watchdog, which asks
guards_due while the rest of the hook may still be loading; its walk builds on the rest, expanding what the line
assigns and following where each command runs. What the walk knows of the line's variables comes in as `names`
(Names); without them every reference is read as written. Standard library only, and nothing of the hook beside
it. The hook uses it through __all__ alone (tests/unit/hooks/test_shell_lexer_boundary.py):
  - the line as written (table four): its parts, the compound syntax open in it (Syntax), the words of a simple
    command with that syntax and redirections taken out, assignment words, heredocs, substitutions, references;
  - what a simple command runs (table three, the executor table): its runs, the shell lines it hands over and
    the levels they are read at, git's and rm's words;
  - which guards the line is for (guards_due), read within a limit of its own.
"""

import functools
import re
from typing import NamedTuple, Protocol, runtime_checkable

__all__ = [
    # The line as written.
    "ASSIGNING_BUILTINS", "Assignment", "BASH", "DEFAULT_IFS", "Dialect", "MAX_LINE", "Names", "Syntax", "ZSH",
    "assignment", "command_words", "is_indeterminate_token", "is_name", "parts_of", "raw_words", "references",
    "strip_heredocs", "substitutions",
    # What a simple command runs.
    "IN_CHILD", "IN_SUBSHELL", "IN_THIS_SHELL", "LATER", "GitWords", "Run", "Script",
    "command_name", "command_word", "deletes_branch", "fed_at_runtime", "git_calls", "git_subcommand",
    "git_teardown", "levels_into", "program_name", "reads", "reads_parts", "recursive_flag", "rm_invocations",
    "runs_of", "split_flags_operands", "update_ref_delete_refs",
    # Which guards it is for.
    "guards_due",
]


@runtime_checkable
class Names(Protocol):
    """What the reader asks of the names a line knows (the walk's variable table)."""

    def get(self, name: str) -> str | None:
        """The literal value `name` holds, or None when it is only known at runtime."""

    def field_separators(self) -> str | None:
        """IFS as the line leaves it, for splitting an unquoted expansion; None when it cannot be told."""

    def forget_loop_variable(self, name: str) -> None:
        """`name` is the variable of a loop the reader does not unroll: its value is unknown from here on."""


def is_indeterminate_token(tok: str) -> bool:
    """A token whose real value only exists at runtime.

    Variables, command and process substitution (`<( ... )` is a /dev/fd path),
    `find -exec`'s `{}` placeholder, and the tilde forms other than `~` and `~/`
    (`~+`, `~-`, `~user` hang on the shell's state or another user's home): the
    guard cannot resolve any of them, which is exactly why they must not be quietly
    skipped.
    """
    return ("$" in tok or "`" in tok or "{}" in tok or "<(" in tok or ">(" in tok
            or (tok.startswith("~") and tok != "~" and not tok.startswith("~/")))


def program_name(token: str) -> str:
    """Basename of a command token, Windows spellings included (`C:\\git.exe`)."""
    name = re.split(r"[\\/]", token)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


# A name, an assignment word (`NAME=value`, `NAME+=value`), a reference (`$NAME`, `${NAME}`), and the builtins
# whose NAME=... arguments assign.
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ASSIGNMENT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)", re.S)
_VAR_REF_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
ASSIGNING_BUILTINS = frozenset({"export", "declare", "typeset", "readonly", "local"})


class Assignment(NamedTuple):
    """An assignment word read apart (assignment)."""

    name: str
    appends: bool  # `NAME+=value`
    value: str  # as the word holds it


def assignment(word: str) -> Assignment | None:
    """`word` as an assignment (`NAME=value`, `NAME+=value`); None for any other word."""
    found = _ASSIGNMENT_RE.fullmatch(word)
    return Assignment(found.group(1), bool(found.group(2)), found.group(3)) if found else None


def is_name(text: str) -> bool:
    """`text` is a name a shell variable may have."""
    return _NAME_RE.fullmatch(text) is not None


def references(text: str) -> list[str]:
    """The names `text` refers to (`$W`, `${W}`), in order."""
    return [ref.group(1) or ref.group(2) for ref in _VAR_REF_RE.finditer(text)] if "$" in text else []


class _Word(NamedTuple):
    raw: str  # as written, quotes and backslashes kept (the same for every field of one written word)
    value: str  # after expansion and quote removal
    dialectal: bool = False  # bash and zsh read it otherwise: an unquoted expansion one splits or globs


def _closing_paren(text: str, opening: int) -> int:
    """Index just past the `)` that closes the `(` at `text[opening]` (quotes inside skipped); the end when unclosed."""
    depth, j, quote = 0, opening, ""
    while j < len(text):
        ch = text[j]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"`":
            quote = ch
        elif ch == "\\":
            j += 1
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return len(text)


def _split_words(text: str, names: "Names | None" = None, splits: bool = True) -> list[_Word]:
    """The words of `text` as the shell splits them, each as written and after expansion and quote removal.

    The one place quotes and escapes are undone (POSIX): whitespace ends a word
    outside quotes; a backslash keeps the next character (and with a newline is a
    continuation); single quotes keep everything; inside double quotes a backslash
    escapes only $ ` " \\ and a newline. `$( ... )` and backquotes stay whole and
    untouched inside their word. Comments are gone already (_line_parts): a `#`
    is a character like any other (`/repo#1`). An unclosed quote runs to the end.

    Given the `names` the line knows, it is also the one place their references (`$W`, `${W}`) are expanded
    and split (design §3.5 table four): inside double quotes as they are; unquoted, split into fields at IFS
    in the bash reading (`splits`), kept whole in the zsh reading; in an assignment word never split. A
    reference left unexpanded stays as written: a value only known at runtime.
    """
    out = _Fields(DEFAULT_IFS if names is None else names.field_separators(), splits)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            out.end()
            i += 1
        elif ch == "\\":
            out.add(text[i : i + 2], "" if text[i + 1 : i + 2] == "\n" else text[i + 1 : i + 2])
            i += 2
        elif ch == "'":
            end = text.find("'", i + 1)
            end = n if end < 0 else end
            out.add(text[i : end + 1], text[i + 1 : end], held=True)
            i = end + 1
        elif ch == '"':
            value, end = _double_quoted(text, i + 1, names)
            out.add(text[i : end + 1], value, held=True)
            i = end + 1
        elif text[i : i + 2] in ("$(", "<(", ">("):  # a substitution: a runtime value, kept as written
            end = _closing_paren(text, i + 1)
            out.add(text[i:end], text[i:end])
            i = end
        elif ch == "`":
            end = text.find("`", i + 1)
            end = n - 1 if end < 0 else end
            out.add(text[i : end + 1], text[i : end + 1])
            i = end + 1
        elif (known := _known_reference(text, i, names)) is not None:
            out.expand(text[i : known[1]], known[0])
            i = known[1]
        else:
            out.add(ch, ch)
            i += 1
    out.end()
    return out.words


def raw_words(text: str) -> list[str]:
    """The words of a simple command as written, quotes kept (a quoted word is never compound syntax)."""
    return [word.raw for word in _split_words(text)]

def _double_quoted(text: str, j: int, names: "Names | None", closing: str | None = '"') -> tuple[str, int]:
    """(value, where it ends) of double-quoted text from `text[j]` up to its closing quote, or with `closing`
    None up to the end (a heredoc body, where `"` is a character like any other).

    A backslash escapes only $ ` \\ a newline and the closing quote; `$( ... )` stays whole; a reference to a
    name `names` knows is its value, never split.
    """
    escapable = ("$", "`", "\\", "\n", closing or "\\")
    value: list[str] = []
    n = len(text)
    while j < n and text[j] != closing:
        if text[j] == "\\" and text[j + 1 : j + 2] in escapable:
            value.append("" if text[j + 1] == "\n" else text[j + 1])
            j += 2
        elif text[j : j + 2] == "$(":
            end = _closing_paren(text, j + 1)
            value.append(text[j:end])
            j = end
        elif (known := _known_reference(text, j, names)) is not None:
            value.append(known[0])
            j = known[1]
        else:
            value.append(text[j])
            j += 1
    return "".join(value), j


def _known_reference(text: str, i: int, names: "Names | None") -> tuple[str, int] | None:
    """(value, index past it) of a reference at `text[i]` to a name `names` knows; None for anything else."""
    if names is None or text[i] != "$":
        return None
    ref = _VAR_REF_RE.match(text, i)
    value = names.get(ref.group(1) or ref.group(2)) if ref else None
    return None if value is None else (value, ref.end())


class Dialect(NamedTuple):
    """How one shell reads a line where shells differ (design §3.5, the two readings)."""

    splits: bool  # an unquoted expansion is split at IFS (table four); zsh keeps it whole
    lastpipe: bool  # the last element of a pipeline runs in this shell (table one)
    background_list: bool  # `&` puts its whole and-or list in the background; zsh only the last pipeline


BASH = Dialect(splits=True, lastpipe=False, background_list=True)  # sh and dash alike
ZSH = Dialect(splits=False, lastpipe=True, background_list=False)
_KSH = Dialect(splits=True, lastpipe=True, background_list=True)


# Field splitting (design §3.5 table four).
DEFAULT_IFS = " \t\n"
_IFS_BLANKS = frozenset(DEFAULT_IFS)
_GLOB = frozenset("*?[")
_ASSIGNMENT_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")


def _ifs_delimiter(ifs: str) -> "re.Pattern":
    """What splits an unquoted expansion under IFS `ifs` (POSIX), captured: a run of its blanks, or one of
    its other characters with the blanks around it."""
    blanks = f"[{re.escape(''.join(sorted(set(ifs) & _IFS_BLANKS)))}]" if set(ifs) & _IFS_BLANKS else ""
    others = "".join(sorted(set(ifs) - _IFS_BLANKS))
    around = f"{blanks}*" if blanks else ""
    alternatives = ([f"{around}[{re.escape(others)}]{around}"] if others else []) + ([f"{blanks}+"] if blanks else [])
    return re.compile(f"({'|'.join(alternatives)})")


_DEFAULT_DELIMITER = _ifs_delimiter(DEFAULT_IFS)


class _Fields:
    """The words _split_words has read, and the written word it is reading, split into fields."""

    def __init__(self, ifs: str | None, splits: bool):
        self.words: list[_Word] = []
        self.ifs = ifs  # what an unquoted expansion splits at (None: it cannot be told)
        self.splits = splits  # the bash reading (sh, dash, ksh alike); False: the zsh reading
        self.delimiter = None if not ifs else _DEFAULT_DELIMITER if ifs == DEFAULT_IFS else _ifs_delimiter(ifs)
        self.named = False  # a command name has been read: a NAME=... word after it is an argument
        self.declares = False  # ... and it declares names (export, local ...): its NAME=... arguments assign
        self._start()

    def _start(self) -> None:
        self.raw: list[str] = []
        self.fields: list[str] = []  # the fields the written word has ended (an unquoted expansion ends them)
        self.value: list[str] = []  # the field being read
        self.held = False  # it holds a quoted piece: a word even when empty
        self.dialectal = False
        self.assigns: bool | None = None  # it is an assignment word (`NAME=...`): told at its first expansion

    def add(self, raw: str, value: str, held: bool = False) -> None:
        """A piece no shell splits: a character, a quoted string, a substitution."""
        self.raw.append(raw)
        self.value.append(value)
        self.held = self.held or held

    def expand(self, raw: str, value: str) -> None:
        """An unquoted reference to a known value, read the way the shell at hand reads it."""
        if self.assigns is None:  # no expansion of it before: what precedes this one is what decides (`NAME=`)
            self.assigns = bool((not self.named or self.declares) and _ASSIGNMENT_WORD_RE.match("".join(self.raw)))
        dialectal = not self.assigns and (self.ifs is None or bool(set(value) & (set(self.ifs) | _GLOB)))
        self.dialectal = self.dialectal or dialectal
        self.raw.append(raw)
        if not (dialectal and self.splits):
            self.value.append(value)  # nothing to split, an assignment, or zsh: the value as it is
        elif self.ifs is None or _GLOB & set(value):
            self.value.append(raw)  # split at an IFS the line leaves unknown, or globbed: a runtime value
        else:
            pieces = self.delimiter.split(value)  # field, delimiter, field, ..., field
            self.value.append(pieces[0])
            for delimiter, field in zip(pieces[1::2], pieces[2::2]):
                self._end_field(keep_empty=not _IFS_BLANKS.issuperset(delimiter))
                self.value.append(field)

    def _end_field(self, keep_empty: bool = False) -> None:
        text = "".join(self.value)
        if text or self.held or keep_empty:  # a blank delimiter makes no empty field, any other one does
            self.fields.append(text)
        self.value, self.held = [], False

    def end(self) -> None:
        """The written word is over: its fields become words."""
        if not self.raw:
            return
        self._end_field()
        written = "".join(self.raw)
        self.words += [_Word(written, field, self.dialectal) for field in self.fields]
        if self.fields and not self.named and not _ASSIGNMENT_WORD_RE.match(written) \
                and written not in _RESERVED_LEADERS:
            self.named, self.declares = True, self.fields[0] in ASSIGNING_BUILTINS
        self._start()


# The executor table (task 8fd94cd7, design §3.5 table three): the commands that run a command named in
# their arguments, and where that command is. The one list of them, read by runs_of alone: the arguments of
# any other command are data (`ssh host git ...`, `grep "rm -rf" .`), and a command word only known at
# runtime (`$G branch -D x`) is read the same way. Reserved words and assignments before a command word
# are skipped at every level (`time IFS= read`, `env A=1 git`).
_RESERVED_LEADERS = frozenset({"if", "while", "until", "then", "do", "else", "elif", "!", "{", "("})


class _Executor(NamedTuple):
    """How one executor hands a command over."""

    how: str  # "argv": the words after its options; "line": those words joined into one shell line;
    #          "shell": the script of -c, else what it reads on stdin; "find": each -exec ... ; command;
    #          "later": its first operand, a shell line run later (on a signal or at exit)
    takes_value: frozenset = frozenset()  # options that take the next word as their value
    leading: int = 0  # operands before the command (timeout's duration, flock's lock file)
    chdir: frozenset = frozenset()  # options whose value is the directory the command runs in
    here: bool = False  # what it runs runs in this shell, builtins and cd included
    names_only: frozenset = frozenset()  # options under which it runs nothing (`command -v`, `bash --version`)
    ends: frozenset = frozenset()  # words that end the command it is handed (parallel's :::)
    dialect: Dialect | None = None  # the shell its line runs in; None: the reading at hand (design §3.5)
    feeds: bool = False  # it puts what it reads into the command at runtime (xargs; find's {} is _read_find's)
    joined_value: frozenset = frozenset()  # short options whose value may only be joined to them: they end a cluster


_SHELL = _Executor("shell", frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}),
                   names_only=frozenset({"-n", "--version", "--help"}), dialect=BASH)
_EXECUTORS: dict[str, _Executor] = {
    "command": _Executor("argv", here=True, names_only=frozenset({"-v", "-V"})),
    "builtin": _Executor("argv", here=True),
    "time": _Executor("argv", frozenset({"-o", "-f", "--output", "--format"}), here=True),
    "exec": _Executor("argv", frozenset({"-a"})),
    "nohup": _Executor("argv"),
    "chronic": _Executor("argv"),
    "unbuffer": _Executor("argv"),
    "env": _Executor("argv", frozenset({"-u", "--unset", "-S", "--split-string", "-P"}),
                     chdir=frozenset({"-C", "--chdir"})),
    "sudo": _Executor("argv", frozenset({"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group",
                                         "--host", "--prompt", "--role", "--type", "--other-user", "--close-from",
                                         "--command-timeout"}), chdir=frozenset({"-D", "--chdir"})),
    "doas": _Executor("argv", frozenset({"-u", "-C"})),
    "nice": _Executor("argv", frozenset({"-n", "--adjustment"})),
    "ionice": _Executor("argv", frozenset({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"})),
    "stdbuf": _Executor("argv", frozenset({"-i", "-o", "-e"})),
    "caffeinate": _Executor("argv", frozenset({"-t", "-w"})),
    # GNU and BSD; -e, -i, -l, --eof, --replace, --max-lines take a value only joined to them (`-l5`, `--eof=x`)
    "xargs": _Executor("argv", frozenset({"-I", "-J", "-R", "-S", "-L", "-n", "-P", "-s", "-E", "-d", "-a",
                                          "--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars",
                                          "--process-slot-var"}),
                       feeds=True, joined_value=frozenset({"-e", "-i", "-l"})),
    "coproc": _Executor("argv"),  # its command runs in a subshell of its own
    "timeout": _Executor("argv", frozenset({"-s", "--signal", "-k", "--kill-after"}), leading=1),
    "flock": _Executor("argv", frozenset({"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"}), leading=1),
    "watch": _Executor("line", frozenset({"-n", "--interval", "-q", "--equexit"}), dialect=BASH),  # sh -c
    "parallel": _Executor("line", frozenset({"-j", "--jobs", "-P", "-S", "--sshlogin", "-a", "--arg-file", "-d",
                                             "--delimiter", "-n", "--max-args", "-N", "-I", "-E", "-C", "--colsep",
                                             "--joblog", "--results", "--tmpdir", "--timeout", "--delay", "-L",
                                             "--max-lines"}),
                          chdir=frozenset({"--wd", "--workdir"}), ends=frozenset({":::", ":::+", "::::", "::::+"})),
    "find": _Executor("find"),
    "eval": _Executor("line", here=True),
    "trap": _Executor("later"),
    **dict.fromkeys(("sh", "bash", "dash"), _SHELL),
    "ksh": _SHELL._replace(dialect=_KSH),
    "zsh": _SHELL._replace(dialect=ZSH),
}
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_NESTING_LIMIT = 3  # shell lines inside shell lines read at most this deep; deeper is "cannot tell"
# Command substitutions nest in the line's own text (`$(basename $(dirname $(dirname $d)))`): a level more costs
# one more pass over that text. Read this deep, apart from _NESTING_LIMIT; 21 days of real commands went to 4.
_SUBSTITUTION_LIMIT = 8
_CHAIN_LIMIT = 16  # executors one command may be handed through on one word list; the next is a program of its own
# The reserved words a command may follow in this shell (bash 5): `((` opens an arithmetic command only where a
# command starts, that is after nothing but these on its part (`if((x))`, `then ((x))`, `time -p -- ((x))`,
# `! ((x))`), and `for((` a C-style loop header there; after any other word, however short or long (`echo((1))`,
# `A=1 ((x))`, `env ((x))`), bash reports a syntax error, and the reader takes the parentheses for what follows that
# word. Not coproc: what it runs, it runs in a subshell, so an arithmetic command there assigns nothing here.
_COMMAND_LEADERS = frozenset({"!", "{", "if", "elif", "then", "else", "while", "until", "do", "time"})
_LONGEST_LEADER = max(map(len, _COMMAND_LEADERS))


def _leads(previous: str, word: str) -> bool:
    """`word`, after `previous` on its part, is one a command may follow (_COMMAND_LEADERS, or time's `-p`, `--`)."""
    return (word in _COMMAND_LEADERS or (word == "-p" and previous == "time")
            or (word == "--" and previous in ("time", "-p")))


class Run(NamedTuple):
    """A command a simple command runs, as a slice of its words (runs_of)."""

    at: int  # index of its command word
    end: int  # index just past its last word
    dirs: tuple = ()  # what the executors it runs under move it into, as written ("{}": find -execdir)
    here: bool = True  # it runs in this shell: under no executor but command, builtin, time, eval
    via: tuple = ()  # the executors it runs under, outermost first
    waiting: bool = False  # an executor whose command has not come yet (`time` before its `(`)
    assigns: tuple = ()  # the assignments it is run with (`GIT_DIR=x git`, `env GIT_DIR=x git`), in order
    fed: tuple = ()  # what the executors it runs under put in its words at runtime, outermost first (fed_at_runtime)


def fed_at_runtime(words: list[str], run: Run) -> bool:
    """An executor puts words of its own into `run`'s at runtime: xargs adds what it reads after them (`""`), or
    puts it where its one -I string stands (_xargs_fill); find puts what it found where `{}` stands. Without that
    string among them (`find . -exec rm -rf /tmp/x \\;`, `xargs -0 -I@ rm -rf /tmp/x`) nothing is put in."""
    return any(not fill or any(fill in word for word in words[run.at + 1:run.end]) for fill in run.fed)


# The options of xargs that leave where its input goes alone. Beside them, one -I puts it where its string stands
# and nowhere else; under any other (-J, -i, -n, -L, -l, -E, -e, one not known here), or with no -I at all, it may be
# added after the command's words (fed_at_runtime: the stricter reading).
_XARGS_NEUTRAL = frozenset({"-0", "--null", "-r", "--no-run-if-empty", "-t", "--verbose", "-P", "--max-procs", "-d",
                            "--delimiter"})


def _xargs_fill(given: list[tuple[str, str | None]]) -> str:
    """Where xargs puts what it reads (`given`: its options in order, _executor_options): the string of its one
    -I when nothing else it is given moves it (_XARGS_NEUTRAL), else "" (anywhere among the command's words)."""
    replaces = [value for option, value in given if option == "-I"]
    if len(replaces) == 1 and replaces[0] and all(option == "-I" or option in _XARGS_NEUTRAL for option, _v in given):
        return replaces[0]
    return ""


# Where a handed-over shell line runs, which decides what it sees of the line and what it leaves behind.
IN_THIS_SHELL = "this shell"  # eval: the line's names, and a place it moves is the line's
IN_SUBSHELL = "subshell"  # a command or process substitution: the line's names, nothing comes back out
IN_CHILD = "child"  # another process (`bash -c`, watch): none of the line's names, nothing comes back out
LATER = "later"  # trap: run on a signal or at exit, where and with which values the line cannot tell


class Script(NamedTuple):
    """A shell line a command hands over (`bash -c`, eval, a command substitution): read as a line of its own."""

    text: str  # the line, its words as the reader has them (the walk: known names expanded, table four)
    dirs: tuple
    via: tuple
    scope: str = IN_CHILD
    dialect: Dialect | None = None  # the shell it runs in (_Executor.dialect); None: the reading at hand
    assigns: tuple = ()  # the assignments the command handing it over runs with (Run.assigns): its environment


def levels_into(script: Script, depth: int, substituted: int) -> tuple[int, int] | None:
    """The (depth, substituted) a shell line handed over at those levels is read at; None past _NESTING_LIMIT or
    _SUBSTITUTION_LIMIT, where it is read like a script the line does not hold (_script): not at all."""
    if script.scope == IN_SUBSHELL:
        return (depth, substituted + 1) if substituted < _SUBSTITUTION_LIMIT else None
    return (depth + 1, substituted) if depth < _NESTING_LIMIT else None


def runs_of(words: list[str], stdin: str = "") -> tuple[list[Run], list[Script]]:
    """What a simple command runs: its command word and every command an executor hands over, in order;
    and the shell lines handed over, which are read as lines of their own. The one reader of _EXECUTORS.

    `stdin` is the script its standard input holds (_drop_redirections): a shell with no script of its own runs it.
    """
    runs: list[Run] = []
    scripts: list[Script] = []
    _read_run(words, 0, Run(0, len(words)), stdin, runs, scripts)
    return runs, scripts


def _read_run(words, i, under: Run, stdin, runs, scripts) -> None:
    """The command at or after `words[i]`, up to `under.end`, run under `under`'s executors.

    An executor that hands over the rest of its words is followed in a loop, one more level of `under`
    each; past _CHAIN_LIMIT levels (`sudo sudo ...`, `find -exec find -exec ...`) an executor is a program
    of its own, its arguments data, like a script the line does not hold (_script).
    """
    i, under = _past_leaders(words, i, under)
    while i < under.end:
        name = program_name(words[i])
        executor = _EXECUTORS.get(name) if len(under.via) < _CHAIN_LIMIT else None
        run = under._replace(at=i)
        if executor is None:
            runs.append(run)
            return
        # A path (`/usr/bin/time`) is a program of its own, never the shell's keyword or builtin.
        inner = under._replace(at=i, here=under.here and executor.here and words[i] == name, via=under.via + (name,))
        if executor.how == "find":
            runs.append(run)
            _read_find(words, i + 1, inner, runs, scripts)
            return
        j, dirs, given = _executor_options(words, i + 1, under.end, executor)
        options = {option for option, _value in given}
        fills = (_xargs_fill(given),) if executor.feeds else ()
        inner = inner._replace(dirs=inner.dirs + dirs, fed=inner.fed + fills)
        if executor.names_only & options:  # `command -v X` says what X is, `bash --version` prints: neither runs
            runs.append(run)
            return
        if executor.how == "argv":
            i, under = _past_leaders(words, j + executor.leading, inner)
            if i < under.end:
                continue
            runs.append(run._replace(waiting=True))  # its command is still to come, or it runs none (`env A=1`)
            return
        runs.append(run)
        scripts.extend(script._replace(dialect=executor.dialect)
                       for script in _handed_over(executor, words, j, inner, options, stdin))
        return


def _handed_over(executor: _Executor, words, j, under: Run, options: set, stdin: str) -> list[Script]:
    """The shell lines a shell, line or later executor hands over, its options read up to `words[j]`."""
    if executor.how == "shell":
        return _shell_script(words, j, under, options, stdin)
    if executor.how == "line":
        return _line_scripts(words, j, under, executor.ends)
    if j < under.end and words[j] not in ("", "-"):  # trap's line; `trap - INT`, `trap '' INT` reset or ignore
        return [script._replace(scope=LATER) for script in _script(words[j], under)]
    return []


def _past_leaders(words, i, under: Run) -> tuple[int, Run]:
    """Past the reserved words and assignments before a command word (`time IFS= read`, `env A=1 git`); the
    assignments go with the command they are run with (Run.assigns)."""
    start = i
    while i < under.end and (words[i] in _RESERVED_LEADERS or _ASSIGNMENT_RE.fullmatch(words[i])):
        i += 1
    assigns = tuple(word for word in words[start:i] if word not in _RESERVED_LEADERS)
    return i, (under._replace(assigns=under.assigns + assigns) if assigns else under)


def _executor_options(words, j, end, executor: _Executor) -> tuple[int, tuple, list[tuple[str, str | None]]]:
    """Past an executor's options from `words[j]`: (index after them, the directories its chdir options name,
    the options given in order, each with the value it was given or None; a short cluster as its letters: `-lc`
    is -l and -c). A short option that takes a value ends its cluster (`-uroot`), and so does one whose value may
    only be joined to it (GNU xargs' `-eJ`: J is -e's, not BSD's -J taking the next word)."""
    dirs: tuple = ()
    given: list[tuple[str, str | None]] = []
    prefixes = "-+" if executor.how == "shell" else "-"
    valued = executor.takes_value | executor.chdir
    ends_cluster = valued | executor.joined_value
    while j < end:
        word = words[j]
        if word == "--":
            return j + 1, dirs, given
        if len(word) < 2 or word[0] not in prefixes:
            break
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            attached = value if equals else None
        else:
            cut = next((k for k in range(1, len(word)) if word[0] + word[k] in ends_cluster), len(word) - 1)
            given += [(word[0] + letter, None) for letter in word[1:cut]]
            option, attached = word[0] + word[cut], word[cut + 1:] or None
        if option in valued and attached is None:
            attached = words[j + 1] if j + 1 < end else ""
            j += 1
        given.append((option, attached))
        if option in executor.chdir:
            dirs += (attached,)
        j += 1
    return j, dirs, given


def _script(text: str, under: Run) -> list[Script]:
    """The shell line `text` that `under`'s executor hands over, as a list of one; none when there is no text (a
    script read from a pipe or a file). What it holds is visible as far as the reader expanded it (table four):
    the walk reads `bash -c "$CMD"` with CMD's literal value. A part still only known at runtime (`bash -c "$X"`,
    `eval "$(ssh-agent -s)"`) reads as a command word that is a runtime value: its arguments are data, like
    `./cleanup.sh` (design §3.5, the channels; the maintainer's ruling of 2026-11-30)."""
    if not text.strip():
        return []
    return [Script(text, under.dirs, under.via, IN_THIS_SHELL if under.here else IN_CHILD, assigns=under.assigns)]


def _shell_script(words, j, under: Run, options: set, stdin: str) -> list[Script]:
    """The script a shell runs: -c's operand, or what it reads on stdin (_script); [] for a script file."""
    if "-c" in options:
        return _script(words[j], under) if j < under.end else []
    if j < under.end and "-s" not in options:
        return []  # a script file: what it holds is not on the line, its arguments are data
    return _script(stdin, under)


def _line_scripts(words, j, under: Run, ends: frozenset) -> list[Script]:
    """eval's, watch's, parallel's line: the words after the options joined (as the executor does), up to an end
    word; with none before it, each argument after `:::` is a line of its own (_script). Commands parallel takes
    from a file or stdin are not on the line."""
    stop = next((k for k in range(j, under.end) if words[k] in ends), under.end)
    if j < stop:
        return _script(" ".join(words[j:stop]), under)
    if stop == under.end or words[stop].startswith("::::"):  # nothing to run, or commands from stdin or files
        return []
    return [script for word in words[stop + 1:under.end] if word not in ends for script in _script(word, under)]


def _read_find(words, k, under: Run, runs, scripts) -> None:
    """Each command of find's -exec, -execdir, -ok, -okdir, up to its `;` (or a `+` right after `{}`)."""
    while k < under.end:
        if words[k] not in _FIND_EXEC:
            k += 1
            continue
        stop = next((m for m in range(k + 1, under.end)
                     if words[m] == ";" or (words[m] == "+" and words[m - 1] == "{}")), under.end)
        dirs = under.dirs + (("{}",) if words[k] in ("-execdir", "-okdir") else ())  # where it found the entry
        _read_run(words, k + 1, under._replace(end=stop, dirs=dirs, fed=under.fed + ("{}",)), "", runs, scripts)
        k = stop + 1


def command_word(words: list[str], runs: list[Run] | None = None) -> tuple[str, int, bool]:
    """(name, index, runs in this shell) of the command a simple command runs: the first of its runs (runs_of).

    The name is "" when it runs none: it only assigns.
    """
    runs = runs_of(words)[0] if runs is None else runs
    return (words[runs[0].at], runs[0].at, runs[0].here) if runs else ("", len(words), True)


def command_name(words: list[str]) -> tuple[str, int]:
    """(name, index) of the command a simple command runs (command_word)."""
    name, at, _here = command_word(words)
    return name, at


_BODY_OPENERS = {"if": "if", "while": "loop", "until": "loop", "for": "loop", "select": "loop", "case": "case"}
_BODY_MIDDLES = {"then": "if", "elif": "if", "else": "if", "do": "loop"}
_BODY_CLOSERS = {"fi": "if", "done": "loop", "esac": "case"}


class _PartText:
    """The text of the part being read, with what the reader asks of it kept up as it grows.

    Its words (split on whitespace, as `str.split` would), whether it is blank, the
    length of the word being read, whether a command may still start (_leads) and
    where its command word is are kept as characters arrive, and the word being read
    is joined only once it ends, so no question re-reads the text: the line is read in
    linear time, whatever it holds (a word re-joined at every `(` glued to it once took
    seconds, task a13520b9).
    """

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.words: list[str] = []  # the words ended so far
        self._word: list[str] = []  # the word being read, one piece per character until it ends
        self._length = 0  # characters of the word being read
        self.blank = True
        self._command_at: int | None = None  # index of the command word, once there is one
        self._leading = True  # every word ended so far is one a command may follow (_leads)
        self._leading_before = True  # ... every one before the last

    def add(self, chunk: str) -> None:
        self.chunks.append(chunk)
        for ch in chunk:
            if ch.isspace():
                if self._word:
                    word = "".join(self._word)
                    self._leading_before = self._leading
                    self._leading = self._leading and _leads(self.words[-1] if self.words else "", word)
                    self.words.append(word)
                    self._word.clear()
                    self._length = 0
            else:
                self._word.append(ch)
                self._length += 1
                self.blank = False

    def last_chunk(self) -> str:
        return self.chunks[-1] if self.chunks else ""

    def last_word_is(self, word: str) -> bool:
        """The word read last (the one being read, else the last one ended) is `word`; its length is looked at
        before its characters, so asking costs nothing while a long word grows."""
        if self._word:
            return self._length == len(word) and "".join(self._word) == word
        return bool(self.words) and self.words[-1] == word

    def leads(self, drop_last: bool = False) -> bool:
        """A command may start where the part has been read to: each of its words so far (the last left out) is one
        a command may follow (_leads). The word being read is looked at only while it is no longer than such a
        word, so asking costs nothing while a long word grows."""
        if not self._word:
            return self._leading_before if drop_last else self._leading
        if drop_last:
            return self._leading
        return self._leading and self._length <= _LONGEST_LEADER and _leads(
            self.words[-1] if self.words else "", "".join(self._word))

    def ends_with(self, suffix: str) -> bool:
        return "".join(self.chunks[-len(suffix):]).endswith(suffix)

    def no_command_yet(self) -> bool:
        """No command word among its words (only reserved words, assignments, executors whose command is to come)."""
        count = len(self.words) + (1 if self._word else 0)
        at = self._command_at
        if at is None:  # looked for only while there is none; such a part ends at the next `(` anyway
            runs = runs_of(self.words + (["".join(self._word)] if self._word else []))[0]
            at = runs[0].at if runs and not runs[0].waiting else None  # `time (`: time's command is to come
            if at is not None and at < len(self.words):  # an ended word stays the command word
                self._command_at = at
        return at is None or at >= count


def _line_parts(cmd: str) -> list[tuple[str, str, str, str]]:
    """The line as (kind, text, operator before, operator after) parts, in order: the one reading of it.

    kind "cmd" is a simple command; "(" / ")" a subshell bracket and "{" / "}" a brace
    group, both only where a command word stands. Quotes, backticks, `$( ... )` and
    the process substitutions `<( ... )`, `>( ... )` are never cut; `>&` and `&>` are
    redirections, not operators; a comment (an unquoted `#` starting a word) is dropped
    up to the end of its line. Every part carries the operator before it, a closing
    bracket too (`{ a & }`: the `&` ends `a` inside the group). Linear in the length of
    the line (_PartText), so it needs no deadline: whatever has to be decided with the
    deadline gone can still read it.
    """
    parts: list[tuple[str, str, str, str]] = []
    buf = _PartText()
    before, quote, subst, word_parens = "", "", 0, 0

    def flush(after: str) -> None:
        nonlocal buf, before
        text = "".join(buf.chunks).strip()
        if text:
            parts.append(("cmd", text, before, after))
            before = ""
        buf = _PartText()

    i = 0
    while i < len(cmd):
        ch, nxt = cmd[i], cmd[i + 1 : i + 2]
        # Whether a command word may start here: nothing but blanks read so far in this part.
        at_word = ch in "({}\n" and buf.blank
        last = buf.last_chunk()
        if ch == "\\" and quote != "'":
            buf.add(cmd[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
            buf.add(ch)
        elif ch in "'\"`":
            quote = ch
            buf.add(ch)
        elif subst:
            subst += {"(": 1, ")": -1}.get(ch, 0)
            buf.add(ch)
        elif ch == "#" and (not buf.chunks or buf.chunks[-1] in (" ", "\t")):  # a word starts here (not after `\ `)
            end = cmd.find("\n", i)
            i = len(cmd) if end < 0 else end
            continue
        elif ch == "(" and last in ("$", "<", ">"):  # `$( ... )`, `<( ... )`, `>( ... )`: one word whatever it holds
            subst = 1
            buf.add(ch)
        elif ch == "{" and buf.ends_with("()"):  # `f(){`: the definition's brace stands apart
            buf.add(" ")
            buf.add(ch)
        elif ch == "(" and nxt == "(" and buf.last_word_is("for") \
                and buf.leads(drop_last=True):  # `for (( ... ))`: the C-style header stays one part, `;` and all;
            end = _closing_paren(cmd, i)  # `coproc (( ... ))`: what it runs in its subshell, over lines too
            buf.add(cmd[i:end])
            i = end
            continue
        elif ch == "(" and nxt == "(" and buf.leads():
            if not buf.blank:
                flush("")  # `if ((N++))`: the keyword stands apart from the arithmetic command
            end = _closing_paren(cmd, i)  # `(( ... ))` runs in this shell: one command
            buf.add(cmd[i:end])
            i = end
            continue
        elif ch in "({" and at_word and (ch == "(" or not nxt or nxt.isspace()):
            parts.append((ch, ch, before, ""))
            before, buf = "", _PartText()
        elif ch == "(" and (not buf.chunks or last.isspace()) and buf.no_command_yet():
            ahead = before  # `then (`, `time (`, `! (`: a subshell where the command word stands
            flush("")
            parts.append((ch, ch, ahead, ""))
            before, buf = "", _PartText()
        elif ch == "(":  # not where a command word stands (`f(`, `echo (`)
            word_parens += 1
            buf.add(ch)
        elif ch == ")" and word_parens:
            word_parens -= 1
            buf.add(ch)
        elif ch == ")" or (ch == "}" and at_word and (not nxt or nxt.isspace() or nxt in ";&|)")):
            flush(ch)
            parts.append((ch, ch, before, ""))
            before = ""
        elif ch == "&" and (nxt == ">" or (last and last in "<>")):
            buf.add(ch)
        elif ch == "|" and last == ">":  # `>|` forces the redirection, it is no pipe
            buf.add(ch)
        elif ch == "\n" and before in ("&&", "||", "|") and at_word:
            pass  # `a ||` then a newline: the next line is still that operator's right side
        elif ch in ";\n&|":
            op = cmd[i : i + 2] if cmd[i : i + 2] in ("&&", "||") else ch
            flush(op)
            before = op
            i += len(op)
            continue
        else:
            buf.add(ch)
        i += 1
    flush("")
    return parts


_SUBSHELL = "("  # a subshell's frame; a body's is what opened it (_BODY_OPENERS, or "{")


class Syntax:
    """The compound syntax open where a line has been read to, innermost last: the bodies of if, loops, case and
    brace groups, and subshells. The one reader of the words that open, continue and close them (a line whose
    brackets or keywords do not pair is one whose targets cannot be told, design §3.1). Whoever reads the line
    beside it may leave a note of its own on a frame (what a subshell returns to, how a loop is read)."""

    def __init__(self) -> None:
        self._frames: list[tuple[str, object]] = []  # (kind, the note left on it)

    @property
    def depth(self) -> int:
        """How many frames are open."""
        return len(self._frames)

    def body_notes(self) -> list:
        """The note on each open body, outermost first, subshells left out (None where none was left)."""
        return [note for kind, note in self._frames if kind != _SUBSHELL]

    def note(self, note: object) -> None:
        """Leave `note` on the innermost frame (the loop whose header was read last)."""
        self._frames[-1] = (self._frames[-1][0], note)

    def enter_subshell(self, note: object) -> None:
        """A `(` part opens a subshell, `note` on it."""
        self._frames.append((_SUBSHELL, note))

    def close_paren(self) -> tuple[bool, object]:
        """A `)` part: (whether it pairs, the note on the subshell it closes; None when it closes none: the `)` that
        ends a case pattern)."""
        if self._open(_SUBSHELL):
            return True, self._frames.pop()[1]
        return self._open("case"), None

    def group(self, kind: str) -> bool:
        """A `{` or `}` part: whether it pairs."""
        return self.command([kind], [kind], None)[1]

    def command(self, tokens: list[str], raw: list[str], names: "Names | None") -> tuple[list[str], bool]:
        """The compound-syntax words heading a command, paired: (the command left, whether they pair).

        Only unquoted words count (`raw` is the command as written). The header of a
        for/select loop is no command (its variable becomes unknown); after `case WORD in`
        and at each `pattern)` the command that follows is read.
        """
        paired, n = True, 0
        while n < len(tokens):
            tok = tokens[n]
            if n >= len(raw) or raw[n] != tok:
                break  # quoted, or past what can be lined up with the text: an ordinary word
            if tok in _BODY_OPENERS:
                self._frames.append((_BODY_OPENERS[tok], None))
                if tok in ("for", "select"):
                    if n + 1 < len(tokens) and names is not None:
                        names.forget_loop_variable(tokens[n + 1])
                    return [], paired
                if tok == "case":
                    if "in" not in tokens[n:]:
                        return [], paired
                    n = tokens.index("in", n)
            elif tok in _BODY_MIDDLES:
                paired = paired and self._open(_BODY_MIDDLES[tok])
            elif tok in _BODY_CLOSERS or tok == "}":
                if self._open(_BODY_CLOSERS.get(tok, "{")):
                    self._frames.pop()
                else:
                    paired = False
            elif tok == "{":
                self._frames.append(("{", None))
            elif tok == "function":
                n += 1  # and its name
            elif n + 1 < len(tokens) and tokens[n + 1] == "()" and raw[n + 1 : n + 2] == ["()"]:
                n += 1  # `f () { ...` defines f
            elif not (tok == "!" or tok.endswith("()") or (self._open("case") and tok.endswith(")"))):
                break
            n += 1
        return tokens[n:], paired

    def _open(self, kind: str) -> bool:
        """The innermost frame is a `kind`."""
        return bool(self._frames) and self._frames[-1][0] == kind


# A redirection operator, optionally fused with its target (`2>&1`, `>/dev/null`,
# `<<<"$x"`); bare, its target is the next word.
_REDIRECTION_RE = re.compile(r"(?:\d+|&)?(?:>>?|<<<|<<-?|<>|<&|>&|>\||<)(.*)", re.S)


def _continues_operator(out: list[str]) -> bool:
    """The text so far ends inside a redirection operator (`>` of `>>`, `<` of `<<<`, `>&`, `>|`)."""
    return bool(out) and (out[-1] in "<>" or (out[-1] in "&|" and len(out) > 1 and out[-2] in "<>"))


def _space_redirections(text: str) -> str:
    """`text` with each unquoted redirection operator set apart from the word it is glued to.

    The shell ends a word at an unquoted `<` or `>`: `dir>/dev/null` is the word
    `dir` and a redirection, and so is `"dir">x`. Only a word of digits right before
    is the operator's descriptor (`2>`), and an `&` right before belongs to it
    (`&>`). Quotes, backquotes, `$( ... )` and the process substitutions `<( ... )`,
    `>( ... )` (no redirections) are left alone.
    """
    if "<" not in text and ">" not in text:
        return text
    out: list[str] = []
    word_start, quote, depth = 0, "", 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            out.extend(text[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
        elif depth:
            depth += {"(": 1, ")": -1}.get(ch, 0)
        elif ch in "'\"`":
            quote = ch
        elif ch == "(" and out and out[-1] in "$<>":
            depth = 1
        elif ch.isspace():
            word_start = len(out) + 1
        elif ch in "<>" and text[i + 1 : i + 2] != "(" and not _continues_operator(out):
            glued = "".join(out[word_start:])
            cut = len(out) - 1 if ch == ">" and glued.endswith("&") else len(out)
            if glued and not glued.isdigit() and cut > word_start:
                out.insert(cut, " ")
                word_start = cut + 1
        out.append(ch)
        i += 1
    return "".join(out)


def _drop_redirections(words: list[str], raw: list[str]) -> tuple[list[str], str]:
    """`words` without redirection operators and their targets, which are no words of the command;
    and the script a shell reading its standard input would run ("": none the line holds).

    Done before the command is read at all, wherever the redirection stands
    (`git >"/dev/null" worktree remove x` is `git worktree remove x`). Only an
    unquoted operator redirects; its target may be quoted. `raw` is the words as
    written, lined up with `words`: a word an expansion gave is no operator either.
    Standard input is a script only when descriptor 0 has one input redirection and
    it is a here-string (a heredoc is one by now: parts_of); one from a file, a
    descriptor or another heredoc besides (zsh reads them all) is not on the line,
    and `3<<EOF` feeds descriptor 3 (design §3.5, the channels a script comes through).
    """
    if not any(w[:1] in "<>&" or w[:1].isdigit() for w in words):
        return words, ""
    kept: list[str] = []
    inputs: list[str | None] = []  # descriptor 0's input redirections in order: a here-string's text, or None
    i = 0
    while i < len(words):
        redirection = None if words[i][:2] in ("<(", ">(") else _REDIRECTION_RE.fullmatch(words[i])
        operator = words[i][: redirection.start(1)] if redirection is not None else ""
        if redirection is not None and not raw[i].startswith(operator):
            redirection = None  # the operator itself was quoted: a word, not a redirection
        if redirection is None:
            kept.append(words[i])
            i += 1
            continue
        target = redirection.group(1) or (words[i + 1] if i + 1 < len(words) else "")
        if operator.lstrip("0").startswith("<"):  # input on descriptor 0 (written as such, or by default)
            inputs.append(target if operator.endswith("<<<") else None)
        i += 1 if redirection.group(1) else 2
    return kept, (inputs[0] or "") if len(inputs) == 1 else ""


# Compound syntax that may stand before a loop header in one part: `do for`, `then for`,
# `{ for`, `f() { for`, `function f { for`.
_FOR_HEADER_RE = re.compile(
    r"((?:(?:do|then|else|elif|!|\{|[A-Za-z_][\w-]*\s*\(\)|function\s+[A-Za-z_][\w-]*)\s+)+)(for\s.*)", re.S)


def _split_loop_headers(parts: list[tuple[str, str, str, str]]) -> list[tuple[str, str, str, str]]:
    """`do for b in ...` becomes `do` and `for b in ...`, so a loop header heads its own part."""
    out = []
    for part in parts:
        kind, text, before, after = part
        header = _FOR_HEADER_RE.fullmatch(text) if kind == "cmd" else None
        if header is None:
            out.append(part)
        else:
            out.append(("cmd", header.group(1).strip(), before, ";"))
            out.append(("cmd", header.group(2), ";", after))
    return out


def command_words(text: str, syntax: Syntax, names: "Names | None", expand=None, splits: bool = True
                  ) -> tuple[list[str], bool, str, bool]:
    """The words of one simple command: compound syntax (`syntax`) and redirections taken out, references
    to the names `expand(text)` gives expanded (_split_words: the bash reading, with `splits` False the zsh
    one); whether its syntax pairs up; what it reads on stdin (_drop_redirections, _here_document); whether
    bash and zsh read its words otherwise."""
    spaced = _space_redirections(text)
    known = expand(spaced) if expand else None
    written = _split_words(spaced, known, splits)
    tokens, raw = [word.value for word in written], [word.raw for word in written]
    words, ok = syntax.command(tokens, raw, names)
    kept, stdin = _drop_redirections(words, raw[len(raw) - len(words):])
    return kept, ok, _here_document(stdin, known), any(word.dialectal for word in written)


# Heredocs (design §3.5 table four), read only here, as the shell reads them: the operators on a line take the
# lines after it as their bodies, in order, each up to the line holding only its delimiter (blanks before it
# allowed, or a `)` right after it: bash ends one there inside `$( ... )`); `EOFX`, `EOF is ...` are body. The
# rest of an operator's line is still its command; a heredoc that never ends is left as written.
_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)[ \t]*(['\"]?)(\w+)\2")
_HEREDOC_END_RE = re.compile(r"[ \t]*(\w+)(?=[ \t]*$|\))")
# A heredoc handed to its command: a here-string of a word no shell syntax is in (the body hex-coded behind
# this mark and "q" for a quoted delimiter, kept as written, or "e", expanded).
_HEREDOC_MARK = "\ue000"  # private use: no whitespace, no shell syntax


def _rewrite_heredocs(cmd: str, rewrite) -> str:
    """`cmd` with each heredoc's operator replaced by `rewrite(body, quoted)`, its body and delimiter line taken
    out. Linear: each line is read once, and the line ending a heredoc is looked up, not searched for."""
    lines = cmd.split("\n")
    ends: dict[str, list[int]] = {}  # delimiter -> the lines that could end it, last first
    for index in range(len(lines) - 1, -1, -1):
        if found := _HEREDOC_END_RE.match(lines[index]):
            ends.setdefault(found.group(1), []).append(index)
    out: list[str] = []
    i = 0
    while i < len(lines):
        line, i = lines[i], i + 1
        pieces, tails, last = [], [], 0
        for operator in _HEREDOC_RE.finditer(line):
            dash, quote, delimiter = operator.groups()
            candidates = ends.get(delimiter, [])
            while candidates and candidates[-1] < i:
                candidates.pop()
            if not candidates:
                break  # it never ends: left as written, and so is the rest of its line
            end = candidates.pop()
            body = [row.lstrip("\t") if dash else row for row in lines[i:end]]
            pieces += [line[last:operator.start()], rewrite("".join(row + "\n" for row in body), bool(quote))]
            tails.append(lines[end][_HEREDOC_END_RE.match(lines[end]).end():])  # a `)` after the delimiter
            last, i = operator.end(), end + 1
        out.append("".join(pieces) + line[last:] + "".join(tails))
    return "\n".join(out)


def _heredoc_as_stdin(body: str, quoted: bool) -> str:
    return f"<<<{_HEREDOC_MARK}{'q' if quoted else 'e'}{body.encode('utf-8', 'surrogatepass').hex()}"


_HEREDOC_WORD_RE = re.compile(_HEREDOC_MARK + "([qe])([0-9a-f]*)")


def _heredoc_body(match: "re.Match | None") -> tuple[str, bool] | None:
    """(body, expanded by the line) of a heredoc handed to its command (_heredoc_as_stdin, matched by
    _HEREDOC_WORD_RE); None for no match, or one _heredoc_as_stdin did not write."""
    if match is None:
        return None
    try:
        return bytes.fromhex(match.group(2)).decode("utf-8", "surrogatepass"), match.group(1) == "e"
    except ValueError:
        return None


def _here_document(stdin: str, names: "Names | None") -> str:
    """What a command reads from its here-string: a heredoc's body (_heredoc_as_stdin), expanded like
    double-quoted text when its delimiter was unquoted; any other here-string as it is."""
    heredoc = _heredoc_body(_HEREDOC_WORD_RE.fullmatch(stdin))
    if heredoc is None:  # not one _heredoc_as_stdin wrote: text like any other
        return stdin
    body, expanded = heredoc
    return _double_quoted(body, 0, names, closing=None)[0] if expanded else body


def strip_heredocs(cmd: str) -> str:
    """`cmd` without its heredocs (S1's text warnings read the command line, not what it feeds a command)."""
    return _rewrite_heredocs(cmd, lambda _body, _quoted: "") if "<<" in cmd else cmd


def parts_of(cmd: str) -> list[tuple[str, str, str, str]]:
    """The parts of a line (_line_parts): each heredoc handed to its command as what it reads on stdin, a
    backslash-newline read as the continuation it is."""
    return _parts(cmd, None)


def _parts(cmd: str, budget: "_Budget | None") -> list[tuple[str, str, str, str]]:
    """parts_of, the line charged to `budget` as the reader is to read it (its heredocs written out as the words
    they become, up to eight characters a byte) before it is cut: what follows is linear in it."""
    text = re.sub(r"\\[ \t]*\n", " ", _rewrite_heredocs(cmd, _heredoc_as_stdin) if "<<" in cmd else cmd)
    if budget is not None:
        budget.spend(len(text))
    return _split_loop_headers(_line_parts(text))


# The shell lines a part runs while its words are expanded (design §3.5, the channels a script comes through).
_SUBSTITUTION = "命令替换"


def substitutions(text: str) -> list[Script]:
    """The command substitutions (`$( ... )`, backquotes) and process substitutions (`<( ... )`, `>( ... )`) in a
    part as written, the outermost ones, in order: each a shell line run in a subshell that sees the line's names,
    before the part's command. Single quotes hide them, double quotes hide the process substitutions; a heredoc
    body handed over unquoted (_heredoc_as_stdin) is read like double-quoted text, a quoted one is data;
    `$(( ... ))` is arithmetic, only what it holds may be one. Linear."""
    found: list[str] = []
    if any(opener in text for opener in ("$(", "`", "<(", ">(", _HEREDOC_MARK)):
        _find_substitutions(text, False, found)
    return [Script(line, (), (_SUBSTITUTION,), IN_SUBSHELL) for line in found]


def _find_substitutions(text: str, body: bool, found: list[str]) -> None:
    """substitutions of `text`; `body`: it is a heredoc body or arithmetic, where quotes are characters."""
    i, n, quoted = 0, len(text), False  # quoted: inside double quotes
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
        elif ch == "'" and not (quoted or body):
            end = text.find("'", i + 1)
            i = n if end < 0 else end + 1
        elif ch == '"' and not body:
            quoted, i = not quoted, i + 1
        elif text.startswith("$((", i) and body:  # arithmetic within arithmetic or a body: read on the same way
            i += 3
        elif text.startswith("$((", i):
            end = _closing_paren(text, i + 1)
            _find_substitutions(text[i + 3:end], True, found)
            i = end
        elif text.startswith("$(", i) or (text[i:i + 2] in ("<(", ">(") and not (quoted or body)):
            end = _closing_paren(text, i + 1)
            found.append(text[i + 2:end - 1] if text[end - 1:end] == ")" else text[i + 2:end])
            i = end
        elif ch == "`":
            end = i + 1
            while end < n and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            found.append(re.sub(r"\\([$`\\])", r"\1", text[i + 1:end]))
            i = end + 1
        elif ch == _HEREDOC_MARK and not body:
            heredoc = _heredoc_body(_HEREDOC_WORD_RE.match(text, i))
            if heredoc is not None and heredoc[1]:
                _find_substitutions(heredoc[0], True, found)
            i += 1
        else:
            i += 1


def _lexed_parts(parts: list[tuple[str, str, str, str]], budget: "_Budget | None"):
    """The parts as written: (words, the script its stdin holds, its text) per simple command (command_words,
    nothing expanded; an arithmetic command has no words), each charged to `budget` before it is read. Linear
    and deadline-free: what has to be known of a line with the time gone (which guard it is for) is read from
    here."""
    syntax = Syntax()
    for kind, text, _before, _after in parts:
        if kind in "{}":
            syntax.group(kind)
        elif kind == "cmd":
            if budget is not None:
                budget.spend(_PART_COST)
            if text.startswith("(("):
                yield [], "", text
            else:
                words, _ok, stdin, _dialectal = command_words(text, syntax, None)
                yield words, stdin, text


def reads(cmd: str):
    """Each simple command of the line as written, and of every shell line it runs (substitutions, and what
    an executor hands over), read the same way down to the limits (levels_into): (words, its runs). Deadline-free,
    like _lexed_parts; linear in what it reads, each line handed over read again at its level."""
    return _reads(cmd, 0, 0, None)


def reads_parts(parts: list[tuple[str, str, str, str]]):
    """reads of parts already cut (parts_of)."""
    return _reads_parts(parts, 0, 0, None)


def _reads(cmd: str, depth: int, substituted: int, budget: "_Budget | None"):
    """reads of a line at those levels; `budget`: what is left to read, every level together (guards_due)."""
    return _reads_parts(_parts(cmd, budget), depth, substituted, budget)


def _reads_parts(parts, depth: int, substituted: int, budget: "_Budget | None"):
    """_reads of parts already cut."""
    for words, stdin, text in _lexed_parts(parts, budget):
        yield from _reads_scripts(substitutions(text), depth, substituted, budget)  # run while its words expand
        runs, scripts = runs_of(words, stdin)
        yield words, runs
        yield from _reads_scripts(scripts, depth, substituted, budget)


def _reads_scripts(scripts: list[Script], depth: int, substituted: int, budget: "_Budget | None"):
    """_reads of each shell line handed over at those levels, one level down (levels_into)."""
    for script in scripts:
        levels = levels_into(script, depth, substituted)
        if levels is not None:
            yield from _reads(script.text, *levels, budget)


def split_flags_operands(args: list[str]) -> tuple[list[str], list[str]]:
    """Split argument tokens into (flags, operands). `--` ends the flag section."""
    flags: list[str] = []
    operands: list[str] = []
    after_ddash = False
    for tok in args:
        if after_ddash:
            operands.append(tok)
        elif tok == "--":
            after_ddash = True
        elif tok.startswith("-") and len(tok) > 1:
            flags.append(tok)
        else:
            operands.append(tok)
    return flags, operands


def git_subcommand(args: list[str]) -> tuple[str, str, list[str]]:
    """(command, action word, the words after it) of a git argument list.

    The command's own options before its action word are skipped
    (`submodule -q update`, `worktree --quiet list`), so every place that asks
    "is this `worktree remove` / `submodule update`" reads the action the same way.
    For a command without action words the "action" is just its first operand.
    """
    if not args:
        return "", "", []
    i = 1
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        i += 1
    i += 1 if i < len(args) and args[i] == "--" else 0
    return args[0], (args[i] if i < len(args) else ""), args[i + 1:]


def rm_invocations(tokens: list[str], runs: list[Run] | None = None) -> list[tuple[Run, list[str], list[str]]]:
    """Every `rm ...` a token list runs (runs_of), as (its run: where it is moved, what hands it over; flags,
    operands).

    Not only the command word: `sudo rm -rf x`, `... | xargs rm -rf` and
    `find <dir> -exec rm -rf {} +` all run rm, and the last two carry their targets
    outside the token list entirely - which the caller resolves conservatively
    rather than skipping.
    """
    return [(run, *split_flags_operands(tokens[run.at + 1:run.end]))
            for run in (runs_of(tokens)[0] if runs is None else runs) if program_name(tokens[run.at]) == "rm"]


# git's own options before its subcommand that take the next word as their value (design §3.5 table two): the
# one list of them. -C moves the call and --git-dir names its repository; --work-tree only names the work tree
# a commit takes its files from, which neither S4 (refs, worktrees, HEAD) nor S5 (the branch a commit lands
# on) reads. The others name no place at all.
_GIT_VALUED_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                                 "--attr-source", "--super-prefix"})


class GitWords(NamedTuple):
    """One git a simple command runs, as written (git_calls)."""

    run: Run
    options: list[tuple[str, str]]  # its own options before the subcommand, each with its value, in order
    args: list[str]  # its subcommand and the words after it


def git_calls(tokens: list[str], runs: list[Run] | None = None) -> list[GitWords]:
    """Every `git ...` a token list runs (runs_of), its own options (_GIT_VALUED_OPTIONS take the next word) read
    apart from its subcommand."""
    calls: list[GitWords] = []
    for run in runs_of(tokens)[0] if runs is None else runs:
        if program_name(tokens[run.at]) != "git":
            continue
        options: list[tuple[str, str]] = []
        i = run.at + 1
        while i < run.end and tokens[i].startswith("-"):
            if tokens[i] in _GIT_VALUED_OPTIONS:
                options.append((tokens[i], tokens[i + 1] if i + 1 < run.end else ""))
                i += 2
            else:
                option, _equals, value = tokens[i].partition("=")
                options.append((option, value))
                i += 1
        calls.append(GitWords(run, options, tokens[i:run.end]))
    return calls


def deletes_branch(flag: str) -> bool:
    """An option word that makes `git branch` delete: --delete, or a short-option cluster holding d or D."""
    if flag.startswith("--"):
        return flag.split("=", 1)[0] == "--delete"
    return bool(set(flag[1:]) & set("dD"))


def update_ref_delete_refs(args: list[str]) -> tuple[list[str], list[str]]:
    """`git update-ref -d <ref>` deletes a ref just as thoroughly as branch -D: (the ref, or the operand only
    known at runtime)."""
    flags, operands = split_flags_operands(args[1:])
    if not any(flag in _REF_DELETE_FLAGS for flag in flags):
        return [], []
    refs: list[str] = []
    unknown: list[str] = []
    for op in operands[:1]:
        if is_indeterminate_token(op):
            unknown.append(op)
        elif op.startswith("refs/"):
            refs.append(op)
    return refs, unknown


# Far above any real command: the longest of 127,951 Bash commands over 21 days was 18,815 characters once heredocs
# were stripped, 99.9% under 2,500, and none of 97,584 later ones passed it, heredocs and all. Past it the line is
# not read at all: the guards whose words it names are due on those words (guards_due), and S4 blocks it unread.
MAX_LINE = 64 * 1024
# What one judgment of a line may read, the shell lines it hands over included (reads): a line handed on through
# a substitution is read once more at every level (`bash -c "$(bash -c "$(...)")"`), a heredoc is read as the word
# it becomes (up to eight characters a byte), and every simple command costs about what _PART_COST characters do
# (`a;a;a;...`, thousands of backquotes), so a crafted line would cost the watchdog its margin (design §4.0). Each
# is charged before it is read; past the limit the words decide, as they do for a defect in the reading.
_READ_LIMIT = 2 * MAX_LINE
_PART_COST = 32


class _ReadLimitError(Exception):
    """A judgment read past _READ_LIMIT and was not through."""


class _Budget:
    """What one judgment has left to read (guards_due), in characters."""

    def __init__(self, chars: int):
        self.left = chars

    def spend(self, chars: int) -> None:
        self.left -= chars
        if self.left < 0:
            raise _ReadLimitError


# ── Which guards read a line (design §4.0) ───────────────────────────────────
#
# The one judgment of which guards a Bash line is for, made on the line as written: the main flow asks it before
# the guards run, and the watchdog when time runs out, the rest of the hook loaded or not (task a13520b9: reading
# words alone there, a line that only ran inside a worktree directory, or removed one file, was blocked as a
# teardown). S4 for a command the line runs (reads) that tears a worktree or a ref down, or may: a recursive rm,
# `git worktree remove`, a branch deletion, `update-ref -d`, the words that decide it only known at runtime.
# S5 for `git commit`. Either one for what the walk may read otherwise than written, where the line names that
# guard's words at all (_named_guards): a command word or git subcommand only known at runtime, a git subcommand
# the line defines as an alias, a shell alias defined on the line. Each comes with what made it so, said for the
# S4 timeout message. Read once per line (lru_cache): the answer depends on the text alone.
_TEARDOWN_WORDS = ("worktree", "branch", "update-ref")
_REF_DELETE_FLAGS = ("-d", "--delete")
_SAID_WORKTREE_REMOVE = "git worktree remove"
_SAID_BRANCH_DELETE = "git branch 带删除参数（{}）"
_SAID_REF_DELETE = "git update-ref -d"
_SAID_RECURSIVE_RM = "rm 带递归参数（{}）"
_SAID_RUNTIME_RM = "rm 的参数要到运行时才确定（{}）"
_SAID_RUNTIME_COMMAND = "命令词要到运行时才确定（{}）"
_SAID_RUNTIME_GIT = "git 子命令要到运行时才确定（{}）"
_SAID_RUNTIME_GIT_WORD = "git {} 后面的动作或选项要到运行时才确定（{}）"
_SAID_GIT_ALIAS = "git 子命令 {} 是本行用 {} 定义的别名"
_SAID_SHELL_ALIAS = "本行用 alias 定义了命令"
_SAID_COMMIT = "git commit"
_SAID_TOO_LONG = "这条命令长 {} 个字符，超过读命令行的上限 {}，按行里的词算"
_SAID_TOO_DEEP = "这一行要读的命令太多（层层交出去的脚本也算），超过读命令行的上限，按行里的词算"
_SAID_UNREAD = "读这一行时出错（{}），按行里的词算"
_SHOWN = 60  # characters of a word a said shows: a runtime word may run the whole line


def guards_due(cmd: str) -> dict[str, str]:
    """The guards that read the line ("S4", "S5", in that order), each with what made it theirs. A line past
    MAX_LINE, past _READ_LIMIT to read, or one the reader fails on is theirs on its words alone."""
    return dict(_due(cmd))


@functools.lru_cache(maxsize=8)
def _due(cmd: str) -> tuple[tuple[str, str], ...]:
    named = _named_guards(cmd)
    if len(cmd) > MAX_LINE:
        return tuple((guard, _SAID_TOO_LONG.format(len(cmd), MAX_LINE)) for guard in named)
    try:
        commands = list(_reads(cmd, 0, 0, _Budget(_READ_LIMIT))) if named else []
        said = [(guard, _first_said(commands, _JUDGES[guard])) for guard in named]
    except _ReadLimitError:
        said = [(guard, _SAID_TOO_DEEP) for guard in named]
    except Exception as exc:  # a defect in the reading must not let the line through unjudged
        said = [(guard, _SAID_UNREAD.format(type(exc).__name__)) for guard in named]
    return tuple((guard, why) for guard, why in said if why)


def _named_guards(cmd: str) -> tuple[str, ...]:
    """The guards whose words are on the line at all ("S4", "S5", in that order), quotes and backslashes taken
    out first (`worktr''ee` still counts): a line without them is neither guard's, and is not read."""
    text = cmd.replace('"', "").replace("'", "").replace("\\", "")
    s4 = any(word in text for word in _TEARDOWN_WORDS) or _has_word(text, "rm")
    return ("S4",) * s4 + ("S5",) * ("commit" in text)


def _has_word(text: str, word: str) -> bool:
    """`word` stands in `text` as a word of its own: no letter, digit or underscore right beside it."""
    at = text.find(word)
    while at >= 0:
        end = at + len(word)
        if not _word_char(text[at - 1:at]) and not _word_char(text[end:end + 1]):
            return True
        at = text.find(word, at + 1)
    return False


def _word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _said(template: str, *words: str) -> str:
    """`template` with `words` filled in, each cut to _SHOWN characters."""
    return template.format(*(word if len(word) <= _SHOWN else word[:_SHOWN] + "…" for word in words))


def _first_said(commands: list, judge) -> str:
    """What the first command the line runs (`commands`: reads of it) is, as `judge(words, runs)` says it, or may be
    (_read_otherwise); "" when none is. Read as written, nothing expanded; deadline-free, so it decides the same
    with the time gone."""
    for words, runs in commands:
        said = _read_otherwise(words, runs) or judge(words, runs)
        if said:
            return said
    return ""


def _read_otherwise(words: list[str], runs: list[Run]) -> str:
    """What the walk may read as a command of its own where the line, as written, has none, said: an expansion
    at or before a command word (`$G commit`, `env A=$H git`, the line `bash -c "$CMD"` hands over: the walk
    expands what the line assigns, design §3.5 table four), or a shell alias the line defines (`alias` with no
    NAME=value only lists them)."""
    head = words[:max(run.at for run in runs) + 1] if runs else ()
    loose = next((word for word in head if is_indeterminate_token(word)), "")
    if loose:
        return _said(_SAID_RUNTIME_COMMAND, loose)
    defines = any(program_name(words[run.at]) == "alias" and any("=" in word for word in words[run.at + 1:run.end])
                  for run in runs)
    return _SAID_SHELL_ALIAS if defines else ""


def _teardown_said(words: list[str], runs: list[Run]) -> str:
    """The teardown S4 weighs among the commands a simple command runs, said; "" for none."""
    for run in runs:
        said = _rm_said(words[run.at + 1:run.end]) if program_name(words[run.at]) == "rm" else ""
        if said:
            return said
    return next(filter(None, (git_teardown(git.args) or _git_teardown_unread(git.args) or _git_unread(git)
                              for git in git_calls(words, runs))), "")


def _commit_said(words: list[str], runs: list[Run]) -> str:
    """The commit S5 weighs among the commands a simple command runs, said; "" for none."""
    return next(filter(None, (_SAID_COMMIT if git.args[:1] == ["commit"] else _git_unread(git)
                              for git in git_calls(words, runs))), "")


_JUDGES = {"S4": _teardown_said, "S5": _commit_said}


def _rm_said(args: list[str]) -> str:
    """What makes an rm S4's, said: a recursive flag, or a word only known at runtime where an option may stand
    (it may be one; past `--` every word is an operand)."""
    recursive = recursive_flag(split_flags_operands(args)[0])
    if recursive:
        return _said(_SAID_RECURSIVE_RM, recursive)
    options = args[:args.index("--")] if "--" in args else args
    loose = next((word for word in options if is_indeterminate_token(word)), "")
    return _said(_SAID_RUNTIME_RM, loose) if loose else ""


def recursive_flag(flags: list[str]) -> str:
    """The first of rm's flags that makes it recursive: --recursive, or a short-option cluster holding r or R."""
    return next((flag for flag in flags if flag == "--recursive"
                 or (not flag.startswith("--") and any(c in "rR" for c in flag[1:]))), "")


def git_teardown(args: list[str]) -> str:
    """A git call S4 weighs, said: `worktree remove`, a branch deletion, `update-ref -d` (read without the disk);
    "" for any other."""
    verb, action, _rest = git_subcommand(args)
    if verb == "worktree":
        return _SAID_WORKTREE_REMOVE if action == "remove" else ""
    if verb == "branch":
        deleting = next((flag for flag in split_flags_operands(args[1:])[0] if deletes_branch(flag)), "")
        return _said(_SAID_BRANCH_DELETE, deleting) if deleting else ""
    return _SAID_REF_DELETE if verb == "update-ref" and any(update_ref_delete_refs(args)) else ""


# The options of branch and update-ref that take the next word as their value: a runtime word there is no option
# (`git branch -a --contains $c`, 8 of 93,727 real commands).
_TEARDOWN_VALUED = {"branch": frozenset({"--contains", "--no-contains", "--merged", "--no-merged", "--points-at",
                                         "--sort", "--format", "-u", "--set-upstream-to"}),
                    "update-ref": frozenset({"-m"})}


def _git_teardown_unread(args: list[str]) -> str:
    """A teardown subcommand whose action or options are only known at runtime, said: worktree's action (a
    runtime option before it is taken for it), a word of branch or update-ref before `--` that may be an option.
    The walk expands what the line assigns (`A=remove; git worktree "$A" wt`) and decides; "" for any other."""
    verb, action, _rest = git_subcommand(args)
    if verb == "worktree":
        deciding = [action]
    elif verb in _TEARDOWN_VALUED:
        words = args[1:args.index("--")] if "--" in args else args[1:]
        deciding = [word for before, word in zip(["", *words], words) if before not in _TEARDOWN_VALUED[verb]]
    else:
        return ""
    loose = next((word for word in deciding if is_indeterminate_token(word)), "")
    return _said(_SAID_RUNTIME_GIT_WORD, verb, loose) if loose else ""


def _git_unread(git: "GitWords") -> str:
    """git's subcommand when the line does not say what it runs, said: only known at runtime, or an alias the
    line defines for it (`git -c alias.x=... x`, `git --config-env=alias.x=VAR x`)."""
    subcommand = git.args[0] if git.args else ""
    if is_indeterminate_token(subcommand):
        return _said(_SAID_RUNTIME_GIT, subcommand)
    alias = f"alias.{subcommand.lower()}"
    defined = next((option for option, value in git.options
                    if option in ("-c", "--config-env") and value.partition("=")[0].lower() == alias), "")
    return _said(_SAID_GIT_ALIAS, subcommand, defined) if subcommand and defined else ""
