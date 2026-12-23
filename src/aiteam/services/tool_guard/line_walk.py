"""One command line, walked: every simple command it runs, where, and with which known variables.

The teardown guard and the commit guard read a line through the same walk (readings), so the
two can never disagree about where a command runs. shell_lexer reads the line as written;
the walk adds what the line does as it goes: assignments, directory changes, directories
made, structures that may or may not run (docs/worktree-teardown-guard-design.md §3.5).
"""

from __future__ import annotations

import os
import re
from typing import NamedTuple

from aiteam.services.tool_guard import shell_lexer as lx
from aiteam.services.tool_guard.look import Look
from aiteam.services.tool_guard.places import (
    GIT_REPOSITORY_VARIABLES,
    GitCall,
    Place,
    cd_destination,
    is_under,
    made_by,
    resolve_path,
    track_unresolved,
)
from aiteam.services.tool_guard.shell_names import (
    WHY_AFTER_AND,
    WHY_CHILD_SHELL,
    WHY_EVAL_PREFIX,
    WHY_IN_BODY,
    WHY_LATER,
    WHY_LOOP_EARLY_EXIT,
    WHY_LOOP_MAY_NOT_RUN,
    WHY_PREFIX,
    Names,
    forget_arithmetic,
    forget_assigned,
    note_assignments,
)

# Which shell runs the line is not known: a host runs the user's login shell (zsh on macOS) or, like
# Codex and Linux often, bash. The line is read once per dialect (readings); a test may narrow this to one.
_READINGS = (lx.BASH, lx.ZSH)


# Scopes (task 3adfedf9, a ruling): compound syntax is paired, not parsed.
# A subshell `( ... )` saves the directory and the known names on entry and restores
# them at its `)`, so nothing inside leaks out. Inside any other compound structure
# (if/while/until/for/select/case, `{ ... }`, a function body) a change of a name or
# of the directory may or may not run, so it makes that name or the directory
# unknown, and any `git checkout`/`git switch` there counts as a branch switch. At
# depth 0 the line is read precisely again; a change after && holds for the rest of
# its chain only. A line whose brackets or keywords do not pair up has an unknown target.
DIRECTORY_CHANGERS = frozenset({"cd", "pushd", "popd"})
_SUCCEEDING = frozenset({"true", ":"})  # commands that succeed for sure (assignments too)
_MOVED_UNSURE = "复合结构或条件执行里换了目录"
_MOVED_BY_EVAL = "eval 执行的脚本可能换了目录"
UNPAIRED = "命令行里的括号或复合语法关键词不成对"
_NO_STARTING_PLACE = "会话没有说命令从哪个目录开始"


class Feed(NamedTuple):
    """The commands before one in its pipeline (Walk._join), what its standard input comes from: a stretch of the
    walk's commands, which are only ever appended to (one copy per command of a long pipeline was quadratic)."""

    commands: list
    start: int
    end: int

    def words(self) -> list[str]:
        return [word for command in self.commands[self.start:self.end] for word in command.tokens]


class SimpleCommand(NamedTuple):
    """One simple command of a line, as the walk read it."""

    segment: str  # the text as written
    tokens: list[str]  # its words: known names expanded, compound keywords and redirections dropped
    cwd: str  # where it runs as far as the line tells
    unresolved: str  # what makes `cwd` unknown ("" when known)
    in_body: bool  # inside a compound structure other than a subshell
    why: dict  # runtime-only name it refers to (in its words or `unresolved`) -> why the walk cannot read it
    made: tuple = ()  # (realpath, a checkout root) made earlier in its && chain: there whenever it runs
    earlier: tuple = ()  # realpaths of everything made earlier on the line, whether it ran or not
    git_env: str = ""  # why git's repository cannot be told here: the line set GIT_DIR as a variable (table two)
    runs: tuple = ()  # what it runs (lx.runs_of), each with the environment handed down to it (Walk.inherited)
    fed: Feed | None = None  # the commands before it in its pipeline (Walk._join): what its stdin comes from


def _runtime_reasons(words: list[str], names: Names) -> dict:
    """The names a command refers to without the walk knowing them, each with the reason."""
    return {name: names.explain(name) for text in words for name in lx.references(text) if names.get(name) is None}


# Literal for loops (task 8fd94cd7, ruling D5; the before/after split settled after
# review 1): `for w in a b c; do ...; done` with a word list of at most
# _UNROLL_VALUES bare literals (nothing the shell would expand: `$`, backquotes,
# globs, braces, `~`, quotes) is read once per value, the variable holding that
# value, as if the body had been written out by hand for each one.
#   - Inside the body that reading is always safe, whatever the loop follows (&&,
#     ||, a pipe) and wherever it sits (if/while/case, a function, a subshell): a
#     loop that does not run does not run its body either. Names in the body follow
#     the rules of the line, directories those of a compound structure; an
#     assigning builtin there (read, mapfile, printf -v, let, eval, source, declare,
#     typeset, local, export, readonly) forgets what it may assign.
#   - After the loop the variable, and whatever the body assigned, hold their last
#     values only when the loop certainly ran to its end at the level of that later
#     use: it starts a list (not after &&, || or a pipe, a newline after the
#     operator included), runs in no pipeline or background, sits in no
#     if/while/case/brace/function body, and its body has no break, continue,
#     return or exit. Otherwise they are unknown from there on.
# A word list longer than that, or one the shell would expand, is not unrolled:
# the variable is unknown inside and after. So is a loop whose unrolled text would
# pass _UNROLL_PARTS parts.
_UNROLL_VALUES = 32
_UNROLL_PARTS = 512
_LOOP_OPENERS = frozenset({"for", "while", "until", "select"})
_HEAD_KEYWORDS = frozenset({"do", "then", "else", "elif", "!"})
_EARLY_EXITS = frozenset({"break", "continue", "return", "exit"})
_LITERAL_WORD_RE = re.compile(r"[^$`*?\[\]{}~'\"\\]+")


def _loop_end(parts: list[tuple[str, str, str, str]], start: int) -> int | None:
    """Index of the `done` closing the loop whose header is `parts[start]`; None when it does not close."""
    depth = 0
    for index in range(start, len(parts)):
        kind, text, _before, _after = parts[index]
        if kind != "cmd":
            continue
        for word in lx.raw_words(text):
            if word in _LOOP_OPENERS:
                depth += 1
            elif word == "done":
                depth -= 1
                if depth == 0:
                    return index
            elif word not in _HEAD_KEYWORDS:
                break
    return None


_UNROLLED_LOOP, _EARLY_EXIT_LOOP = "unrolled", "unrolled, may stop early"
_C_STYLE_FOR_RE = re.compile(r"for\s*\(\(")


def _untracked(notes: list) -> list:
    """Of the bodies open (the walk's notes on them, lx.Syntax.body_notes), those whose assignments are not taken
    as values: every body but a plain unrolled loop."""
    return [note for note in notes if note != _UNROLLED_LOOP]


class _Shell(NamedTuple):
    """What the walk knows of the shell at one point (Walk._save): what a subshell is entered with, and what the
    line returns to once code that ran in a subshell of its own is over."""

    place: Place
    names: Names
    pending: frozenset
    conditional: str
    made: tuple


def _same(one: _Shell, other: _Shell) -> bool:
    """Returning to either leaves the shell the same (made aside: a list after `&` starts with nothing made)."""
    return one is other or (one.place == other.place and one.names.known == other.names.known
                            and one.names.why == other.names.why and one.pending == other.pending
                            and one.conditional == other.conditional)


class _Level:
    """Where the current and-or list, pipeline and pipeline element of one nesting level began (Walk._join)."""

    __slots__ = ("list", "pipeline", "element", "piped", "fed_from")

    def __init__(self, start: _Shell, fed_from: int):
        self.list = self.pipeline = self.element = start
        self.piped = False  # the current pipeline has more than one element
        self.fed_from = fed_from  # index in the walk's commands where the current pipeline's commands begin


_JOINED = "\0"  # the operator of a part that joined the line already: a group's first command, a loop's next round
_LIST_STARTS = frozenset({"", ";", "\n", "&"})


class Walk:
    """The state of one walk over a command line in one dialect, and the simple commands it found."""

    def __init__(self, look: Look, place: Place, depth: int = 0, in_body: bool = False,
                 dialect: lx.Dialect = lx.BASH, names: Names | None = None, substituted: int = 0):
        self.look = look
        self.place, self.names, self.pending = place, names or Names(), set()
        self.depth = depth  # how deep in shell lines executors hand over (lx.runs_of) this one is
        self.substituted = substituted  # how deep in command substitutions (lx.substitutions) it is
        self.in_body = in_body  # handed over by a command inside a compound structure
        self.dialect = dialect  # the shell this walk reads the line as (design §3.5, the two readings)
        self.dialectal = False  # it met a word or operator another dialect reads otherwise
        self.syntax = lx.Syntax()  # the compound syntax open: a subshell noted with what it returns to (_Shell),
        # an unrolled loop with how it was read (_UNROLLED_LOOP, _EARLY_EXIT_LOOP)
        self.paired = True
        self.commands: list[SimpleCommand] = []
        self.carried = ""
        self.parts_left = _UNROLL_PARTS
        self.conditional = ""  # why the place holds only for the rest of its && chain ("" when beyond it too)
        self.sure = True  # the command at hand runs for sure once the line gets there
        self.succeeds = False  # the command before it succeeds for sure
        self.leads = True  # the command at hand starts a list: not after &&, || or a pipe
        self.certain = True  # whenever a later command of its chain runs, it ran: not after ||
        self.chained = False  # it runs only once the && chain before it succeeded: what it assigns holds there
        self.made: list[tuple[str, bool]] = []  # what the current && chain has made (made_by)
        self.earlier: list[str] = []  # everything the line has made so far, sure or not
        self.git_env = ""  # why git's repository is unknown in a line handed over (_git_env of the line)
        self.inherited: tuple = ()  # assignments exported to this line by the commands that handed it over
        self.levels = [_Level(self._save(), 0)]  # one per open frame of the syntax, and one more (_nest)

    def walk(self, parts: list[tuple[str, str, str, str]]) -> None:
        index = 0
        while index < len(parts):
            self.look.at("读命令行")
            end = self._unroll_at(parts, index)
            if end is None:
                self.step(parts[index])
                index += 1
            else:
                index = end + 1

    def _loop_values(self, parts, index) -> tuple[str, list[str], int] | None:
        """(variable, words, index of its done) when `parts[index]` heads a literal loop to unroll."""
        kind, text, _before, _after = parts[index]
        raw = lx.raw_words(text) if kind == "cmd" else []
        if len(raw) < 4 or raw[0] != "for" or raw[2] != "in":
            return None
        name, words = raw[1], raw[3:]
        if not lx.is_name(name) or len(words) > _UNROLL_VALUES \
                or not all(_LITERAL_WORD_RE.fullmatch(word) for word in words):
            return None
        end = _loop_end(parts, index)
        if end is None or (end - index) * len(words) > self.parts_left:
            return None
        return name, words, end

    @staticmethod
    def _leaves_early(parts, index, end) -> bool:
        """A body that runs break, continue, return or exit (lx.reads: command words, and those of the lines it
        hands over): a round may stop before its end."""
        return any(words[run.at] in _EARLY_EXITS
                   for words, runs in lx.reads_parts(parts[index + 1 : end]) for run in runs)

    def _unroll_at(self, parts, index) -> int | None:
        """Unroll the loop headed by `parts[index]` and return its done's index; None when it is not unrolled.

        The loop joins the line once, by the operator before it. Its variable, and whatever the body assigned,
        keep their last values after it only when it certainly ran every round to its end at the level the
        walk is at: it starts a list (_join), sits in no structure whose assignments are untracked, and its
        body cannot stop a round early. A pipe or `&` after its done is _join's: what ran there is undone.
        """
        loop = self._loop_values(parts, index)
        if loop is None:
            return None
        name, words, end = loop
        self.parts_left -= (end - index) * len(words)
        known_before = dict(self.names.known)
        how = _EARLY_EXIT_LOOP if self._leaves_early(parts, index, end) else _UNROLLED_LOOP
        kind, text, before, after = parts[index]
        leads = True
        for round_, word in enumerate(words):
            self.step((kind, text, before if round_ == 0 else _JOINED, after))
            leads = self.leads if round_ == 0 else leads
            self.syntax.note(how)
            self.names.set(name, word)
            self.walk(parts[index + 1 : end + 1])
        if not (leads and how == _UNROLLED_LOOP and not _untracked(self.syntax.body_notes())):
            changed = {n for n, v in self.names.known.items() if known_before.get(n) != v}
            for left in changed | {name}:
                self.names.forget(left, WHY_LOOP_MAY_NOT_RUN)
        return end

    def step(self, part: tuple[str, str, str, str]) -> None:
        kind, text, before, _after = part
        before, self.carried = before or self.carried, ""
        if kind == "(":  # joins the line here; its first command continues from where it stands (_JOINED)
            self._join(before)
            self.syntax.enter_subshell(self._save())
            self.pending = set()  # an outer && change is not carried in: design §5 residual risk 11
            self.carried = _JOINED
        elif kind == ")":
            self._end(before)
            paired, saved = self.syntax.close_paren()
            if saved is not None:
                inner = self.names
                self._restore(saved)
                self.names.leave_subshell(inner)
                self.succeeds = False  # what the subshell's status is, the walk does not know
            self.paired = self.paired and paired
        elif kind == "{":
            self._join(before)
            self.syntax.group(kind)
            self.carried = _JOINED
        elif kind == "}":
            self._end(before)
            self.paired = self.paired and self.syntax.group(kind)
        else:
            self._command(text, before)
        self._nest()

    def _with_pwd(self, text: str) -> Names:
        """The names to expand `text` with: `$PWD` is the directory the walk is in, when it knows it.

        Only then, and only while nothing on the line may have set PWD itself: after a
        cd to a runtime value `$PWD` is a runtime value too.
        """
        if "PWD" not in text or self.place.unknown or self.names.touched("PWD"):
            return self.names
        names = self.names.copy()
        names.set("PWD", self.place.cwd)
        return names

    # The operator table (design §3.5 table one): _join is the one place an operator is read. Whether a cd moves
    # the shell, what the && chain has made, whether an assignment holds and whether a loop ran to its end all
    # come from the state it leaves: a pipeline element or a background job runs in a subshell of its own,
    # undone by returning to the state it started from (_leave) once the operator after it is read.
    def _save(self) -> _Shell:
        return _Shell(self.place, self.names.copy(), frozenset(self.pending), self.conditional, tuple(self.made))

    def _restore(self, saved: _Shell) -> None:
        self.place, self.names, self.conditional = saved.place, saved.names.copy(), saved.conditional
        self.pending, self.made = set(saved.pending), list(saved.made)

    def _nest(self) -> None:
        """One level of list marks per open frame of the syntax; one opened here starts where the walk is."""
        del self.levels[self.syntax.depth + 1:]
        while len(self.levels) <= self.syntax.depth:
            self.levels.append(_Level(self._save(), len(self.commands)))

    def _join(self, before: str) -> None:
        """Advance by the operator before the command at hand: what ends there (_end), then what starts."""
        if before == _JOINED:
            return
        self._end(before)
        level = self.levels[-1]
        self.leads, self.certain = before in _LIST_STARTS, before != "||"
        if before == "|":  # one more element of the pipeline, in the same && chain as the first
            level.element = self._save()
            return
        if before == "&&":  # runs only after success: what the chain made and where it went hold on
            self.sure, self.chained = self.sure and self.succeeds, True
        else:  # a list starts here (`;`, a newline, after `&`), or the right side of `||`: whatever held only
            # for the chain before holds no more, and nothing it made is sure
            for name in self.pending:
                self.names.forget(name, WHY_AFTER_AND)
            self.pending = set()
            if self.conditional:
                self._lose_place(self.conditional)
            self.made, self.sure, self.chained = [], before != "||", False
        start = self._save()
        level.pipeline = level.element = start
        level.fed_from = len(self.commands)
        if self.leads:
            level.list = start

    def _end(self, before: str) -> None:
        """What ends at the operator `before`: a pipeline element (`|`), a pipeline, a list sent to the background
        (`&`). Each that ran in a subshell of its own leaves the shell as it found it (_leave)."""
        if before == _JOINED:
            return
        level = self.levels[-1]
        if before == "|":  # an element before a pipe runs in a subshell, in every shell
            self._leave(level.element)
            level.piped = True
            return
        if before == "&":  # bash: the whole and-or list ran in the background; zsh: its last pipeline
            self.dialectal = self.dialectal or not _same(level.list, level.pipeline)
            self._leave(level.list if self.dialect.background_list else level.pipeline)
        elif level.piped:
            self._end_pipeline(level.element)
        level.piped = False

    def _end_pipeline(self, element: _Shell) -> None:
        """A pipeline of several elements is over. Its last element ran in a subshell (bash), or in this shell
        (zsh, ksh), where a place it moved to is read as unknown all the same (table one); either way the names
        it assigned are not trusted (after_detached), and what it made counts: its status is the pipeline's."""
        moved = self.place != element.place or self.conditional != element.conditional
        self.dialectal = self.dialectal or moved or self.names.swept_since(element.names) is not None
        if not self.dialect.lastpipe:
            self._leave(element, made_counts=True)
            return
        self.names, self.pending = self.names.after_detached(element.names, here=True), set(element.pending)
        if moved:
            self._lose_place(_MOVED_UNSURE)

    def _leave(self, saved: _Shell, made_counts: bool = False) -> None:
        """Back from code that ran in a subshell of its own since `saved` (a pipeline element, a background
        job): the place and the chain are as they were then; names it assigned are not trusted (design §3.2,
        after_detached); what it made counts only when its status reaches the chain (`made_counts`)."""
        made, names = self.made, self.names.after_detached(saved.names, here=False)
        self._restore(saved)
        self.names = names
        if made_counts:
            self.made = made

    def _move(self, head: str, words: list[str], at: int, in_body: bool) -> bool:
        """The place after a cd, pushd or popd (cd_destination); whether it succeeds for sure.

        One run in a subshell of its own (a pipeline element, a background job) moves that subshell: _join
        puts the place back once it is over. A target that is not there now, or a cd that may not run, holds
        for the rest of its && chain only: commands there run only if it did (self.conditional).
        """
        if in_body or head != "cd":
            self._lose_place(_MOVED_UNSURE)
            return False
        target, doubt = cd_destination(words, at)
        if doubt:  # why each name in it is unknown, as it stands now: a later assignment does not change that
            self._lose_place(doubt, {name: self.names.explain(name) for name in lx.references(doubt)})
            return False
        cwd = resolve_path(target, self.place.cwd)
        unknown = track_unresolved(self.place.unknown, target)  # a relative step from nowhere known stays so
        if unknown:
            self.place = Place(cwd, unknown, self.place.why)
            return False
        there = self.look.is_dir(cwd)
        self.place = Place(cwd)
        if not (self.sure and there):
            self.conditional = self.conditional or (
                _MOVED_UNSURE if there else f"目录 {cwd} 在评估时还不存在，cd 到那里会失败，之后的目录都判不出")
        return there

    def _in_body(self) -> bool:
        """Inside a compound structure other than a subshell, here or where the line was handed over: a directory
        changed there may or may not have changed."""
        return self.in_body or bool(self.syntax.body_notes())

    def _command(self, text: str, before: str) -> None:
        self._join(before)
        fed_from = self.levels[-1].fed_from  # its pipeline at its own level, before a structure it opens
        if text.startswith("(("):  # read as it stands: its < and > are operators, not redirections
            self._substitute(text, self._in_body())
            forget_arithmetic(text, self.names)
            return
        if _C_STYLE_FOR_RE.match(text):  # never unrolled; what its header assigns is unknown from here on
            forget_arithmetic(text, self.names)
        words, ok, stdin, dialectal = lx.command_words(text, self.syntax, self.names, self._with_pwd,
                                                     self.dialect.splits)
        self._nest()  # a structure it opens starts here, before it runs
        self.paired = self.paired and ok
        self.dialectal = self.dialectal or dialectal
        in_body = self._in_body()
        self._substitute(text, in_body)  # run while its words are expanded: before it
        if not words:
            return
        runs, scripts = lx.runs_of(words, stdin)
        runs = [run._replace(assigns=self.inherited + run.assigns) for run in runs]  # its environment (table two)
        names = self.names.copy()  # as they stand when it runs: what eval's line reads
        head, at, here = lx.command_word(words, runs)
        self.succeeds = head in _SUCCEEDING
        if head in DIRECTORY_CHANGERS and here:
            self.succeeds = self._move(head, words, at, in_body)
        elif self._assigns_only(words, runs):
            return
        self.commands.append(SimpleCommand(text, words, self.place.cwd, self.place.unknown, in_body,
                                            {**_runtime_reasons(words, self.names), **self.place.why},
                                            tuple(self.made), tuple(self.earlier), self._git_env(), tuple(runs),
                                            Feed(self.commands, fed_from, len(self.commands))))
        if not self.place.unknown:  # what it makes where it runs; _join undoes it if its status does not count
            made = made_by(self.look, words, self.place.cwd, runs)
            self.earlier += [path for path, _root in made]
            self.made += made
        self._hand_over(scripts, names, in_body)

    def _assigns_only(self, words: list[str], runs: list[lx.Run]) -> bool:
        """Note what the command assigns (note_assignments); whether that is all it does."""
        notes = self.syntax.body_notes()
        untracked = _untracked(notes)  # names: not in plain unrolled loops
        in_loop = any(note is not None for note in notes)
        if untracked or (in_loop and lx.command_name(words)[0] in lx.ASSIGNING_BUILTINS):
            why = WHY_LOOP_EARLY_EXIT if untracked and all(note is not None for note in untracked) else WHY_IN_BODY
            forget_assigned(words, runs, self.names, why)
            return False
        only_assigns, recorded = note_assignments(words, runs, self.names, self.certain)
        if self.chained:
            self.pending.update(recorded)
        self.succeeds = self.succeeds or only_assigns
        return only_assigns

    def _git_env(self) -> str:
        """Why git's repository cannot be told from a git command's place and options here: the line set GIT_DIR
        or GIT_COMMON_DIR as a shell variable, exported or not (table two); "" when it did not."""
        for name in GIT_REPOSITORY_VARIABLES:
            if name in self.names.known or self.names.why.get(name, WHY_PREFIX) != WHY_PREFIX:
                return f"本行把 {name} 赋成了 shell 变量，导没导出、导出成什么判不出，git 用哪个仓库判不出"
        return self.git_env

    def _substitute(self, text: str, in_body: bool) -> None:
        """Walk the command and process substitutions of a part (lx.substitutions): each a line run in a subshell
        that sees the line's names, from where the part runs, leaving nothing behind (design §3.5)."""
        scripts = lx.substitutions(text)
        if scripts:
            self._hand_over(scripts, self.names.copy(), in_body)

    def _hand_over(self, scripts: list[lx.Script], names: Names, in_body: bool) -> None:
        """Walk each shell line the command hands over from where it runs; its commands join the line's.

        A line run in this shell (eval) reads the names as they stood and, when it moves the place, leaves it
        unknown after; one run in a subshell (a substitution) reads them too and leaves nothing behind; one run
        in a child shell sees none of the line's names; one run later (trap) knows neither its place nor its
        names. What the chain made before it is there for it; what it makes counts for the line, never for the
        chain. One nested past the limits is not read (lx.levels_into).
        """
        for script in scripts:
            levels = lx.levels_into(script, self.depth, self.substituted)
            if levels is None:
                continue
            later = script.scope == lx.LATER
            start = Place(self.place.cwd, WHY_LATER) if later else self._place_under(script.dirs)
            sees = script.scope in (lx.IN_THIS_SHELL, lx.IN_SUBSHELL)
            inner = Walk(self.look, start, levels[0], in_body, script.dialect or self.dialect,
                          names.copy() if sees else Names(default=WHY_LATER if later else WHY_CHILD_SHELL),
                          levels[1])
            inner.made, inner.earlier, inner.parts_left = list(self.made), self.earlier, self.parts_left
            inner.git_env = self._git_env()
            inner.inherited = self.inherited + (script.assigns if script.scope == lx.IN_CHILD else ())
            if script.scope == lx.IN_THIS_SHELL:  # eval's line: what its command is run with are this shell's names,
                for word in script.assigns:  # exported in bash, not in zsh, ksh, dash (table two)
                    inner.names.forget(lx.assignment(word).name, WHY_EVAL_PREFIX)
            inner.levels = [_Level(inner._save(), 0)]
            inner.walk(lx.parts_of(script.text))
            self.commands += inner.commands
            self.parts_left = inner.parts_left
            self.paired = self.paired and inner.paired and not inner.syntax.depth
            self.dialectal = self.dialectal or (script.dialect is None and inner.dialectal)  # in this line's shell
            if script.scope == lx.IN_THIS_SHELL and (inner.place != start or inner.conditional):
                self._lose_place(_MOVED_BY_EVAL)

    def _lose_place(self, reason: str, why: dict | None = None) -> None:
        """From here on the place is unknown, for `reason` (`why`: each runtime-only name in it, and why)."""
        self.place, self.conditional = Place(self.place.cwd, reason, why or {}), ""

    def _place_under(self, dirs: tuple) -> Place:
        """Where a command runs once the executors it runs under have moved it into `dirs` (lx.Run.dirs)."""
        cwd, unknown, why = self.place
        for raw in dirs:
            unknown, cwd = track_unresolved(unknown, raw), resolve_path(raw, cwd)
        if unknown != self.place.unknown:
            why = {**why, **{name: self.names.explain(name) for name in lx.references(unknown)}}
        return Place(cwd, unknown, why)


class Reading(NamedTuple):
    """The line read in one dialect (readings): its simple commands in order, and whether its syntax pairs up."""

    commands: list[SimpleCommand]
    paired: bool


def readings(look: Look, cmd: str, base_cwd: str) -> list[Reading]:
    """The line read once per dialect a shell may run it in (_READINGS, design §3.5, the two readings).

    Each reading is one walk (S4 and S5 share it, so the two read a command line
    identically): same-line literals expanded, literal for loops unrolled, every
    shell line it hands over read in it, a command that only assigns variables left
    out. S4 and S5 judge each reading on its own, in its own order. A walk that met
    no word or operator another dialect reads otherwise stands for them all. Walked
    once per judgement (`look.memo`). `base_cwd` is where the shell starts, "" when
    the host did not say.
    """
    key = ("readings", cmd, base_cwd)
    if key not in look.memo:
        look.memo[key] = _read_each_way(look, cmd, base_cwd)
    return look.memo[key]


def _read_each_way(look: Look, cmd: str, base_cwd: str) -> list[Reading]:
    start = Place(base_cwd) if base_cwd else Place(os.sep, _NO_STARTING_PLACE)
    parts = lx.parts_of(cmd)
    found = []
    for dialect in _READINGS:
        walk = Walk(look, start, dialect=dialect)
        walk.walk(parts)
        found.append(Reading(walk.commands, walk.paired and not walk.syntax.depth))
        if not walk.dialectal:
            break
    return found


class PlaceVerdict(NamedTuple):
    """How the place a git call or an rm runs in stands (place_of): the one conclusion S4 and S5 read."""

    why: str  # what keeps it from being judged now ("" when nothing); S4 blocks on any
    made: str  # "new": not there now, made earlier in its && chain; "remade": there, made again earlier on the line
    fresh: bool  # a "new" place inside a checkout root made earlier in its && chain: nobody's claim


def _call_unresolved(unresolved: str, dirs: list[str]) -> str:
    """What makes a git call's directory unknown: its line's, then each -C/--work-tree/--git-dir in turn."""
    for raw in dirs:
        unresolved = track_unresolved(unresolved, raw)
    return unresolved


def place_of(look: Look, command: SimpleCommand, cwd: str, dirs: list[str], created_counts: bool = True,
             doubt: str = "") -> PlaceVerdict:
    """Where a git call or an rm of `command` runs, `cwd`, as the place model leaves it (design §3.5).

    Unknown on the line itself (`doubt`; the walk's place, then `-C "$W"` and the other
    directory options in `dirs`); not there now and not made in its && chain; or there
    but made again earlier on the line: what it will hold is not what the guard can
    see. A place made in its && chain is "new" (and "fresh" inside a checkout root made
    there too). `created_counts`: for rm, a directory that is there is read as it is.
    """
    line = doubt or _call_unresolved(command.unresolved, dirs)
    if line:
        return PlaceVerdict(line, "", False)
    here = look.real(cwd)
    if not look.is_dir(cwd):
        roots = [root for path, root in command.made if is_under(here, path)]
        return PlaceVerdict(f"目录 {cwd} 在评估时还不存在", "new" if roots else "", any(roots))
    if created_counts and any(is_under(here, made) for made in command.earlier):
        return PlaceVerdict(f"目录 {cwd} 由本行前面的命令新建", "remade", False)
    return PlaceVerdict("", "", False)


def git_place(look: Look, command: SimpleCommand, call: GitCall) -> PlaceVerdict:
    """place_of a git call of `command`: its options (table two) and the line's git variables included."""
    return place_of(look, command, call.cwd, call.dirs, doubt=call.doubt or command.git_env)
