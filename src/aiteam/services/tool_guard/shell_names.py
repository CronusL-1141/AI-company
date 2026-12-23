"""What a command line says about its shell variables: which names hold a value it wrote itself.

line_walk keeps a Names as it goes and expands words with it; every name it does not know
comes with the reason, for the refusal that has to say which variable could not be read.
"""

from __future__ import annotations

import re

from aiteam.services.tool_guard import shell_lexer as lx

# Same-line literal assignments (task 3adfedf9): `W=/abs/path; git -C "$W" commit`
# and `W=/abs/path && cd "$W"` name their directory as plainly as the literal does,
# so S4 and S5 read them that way. A name is remembered only from a command that
# certainly runs in this shell and assigns it a literal outright (plainly or through
# an assigning builtin; a relative path too since task 8fd94cd7, ruling D5: it is
# read against the directory where it is used, as the shell does); after && it
# holds for the rest of that chain. Any
# other word that may assign it - after ||, in a pipeline or background job, inside a
# compound structure, as a prefix assignment or an append (+=) - forgets it, and so
# does a command that can rebind names out of sight. A subshell restores the names
# it was entered with. References are expanded, and split, where words are read
# (lx.command_words). Every name the walk does not know carries the reason, for the
# block that has to say which variable it could not read and why.
_REBINDING_COMMANDS = frozenset({"eval", "source", ".", "read", "unset", "mapfile", "readarray", "getopts"})
_NOT_LITERAL = frozenset("$`\\\"'\n")

WHY_NEVER_ASSIGNED = "这一行里没有给它赋值，值来自环境或更早的命令"
WHY_AFTER_AND = "在 && 之后赋值，只在那条 && 链内可信"
_WHY_MAYBE_SKIPPED = "在 || 之后赋值，可能没有执行"
_WHY_DETACHED = "在管道或后台命令里赋值，那是另一个子 shell，赋的值带不出来（zsh 的管道末段除外，按不可信读）"
WHY_IN_BODY = "在 if/while/for/case/花括号等复合结构里赋值，可能没有执行"
_WHY_LOOP_NOT_UNROLLED = "是循环变量，循环的词表不是纯字面量（含变量、通配或花括号）或多于 32 个，值要到运行时才确定"
WHY_LOOP_MAY_NOT_RUN = (
    "在循环里取值或赋值，而循环可能没执行或没跑完（在 &&、||、管道之后，在条件或函数里，或循环体里有 "
    "break/continue），出了循环就判不出"
)
_WHY_NOT_LITERAL = "赋的值含变量、命令替换或转义，不是字面量"
_WHY_ATTRIBUTES = "经 declare/typeset 或带选项的 export/local/readonly 赋值或加了属性（-i 会做算术），不一定是字面量"
_WHY_ARITHMETIC = "被算术运算（(( )) 或 let 里的 ++、--、赋值运算符）改写"
WHY_LOOP_EARLY_EXIT = "在含 break/continue 的循环体里赋值，下一轮可能没执行到这里"
WHY_PREFIX = "是前缀赋值，只对紧跟的那条命令生效"
WHY_EVAL_PREFIX = "是交给 eval 的前缀赋值，按前缀赋值不可信；bash 导出给 eval 跑的命令，zsh、ksh、dash 不导出"
_WHY_APPEND = "用 += 追加赋值"
_WHY_REBOUND = "可能被 eval/read/source/unset/let/printf -v 等命令改写"
_WHY_SUBSHELL = "在子 shell ( ) 里赋值，出了括号就失效"
WHY_CHILD_SHELL = "在交给另一个 shell 执行的脚本里（bash -c 等），本行的变量没有导出就看不到"
WHY_LATER = "trap 的命令在收到信号或退出时才执行，那时在哪个目录、变量是什么值都判不出"
_ANY_NAME = ""  # the reason for every name nothing more specific is known about


class Names:
    """The names the walk knows a literal value for, and why it does not know the others."""

    def __init__(self, known: dict[str, str] | None = None, why: dict[str, str] | None = None,
                 attributed: set[str] | None = None, default: str = WHY_NEVER_ASSIGNED):
        self.known = dict(known or {})
        self.why = dict(why or {})
        self.attributed = set(attributed or ())  # given attributes (`declare -i`): a later assignment may compute
        self.default = default  # why a name the line never touched is unknown

    def __bool__(self) -> bool:
        return bool(self.known)

    def copy(self) -> Names:
        return Names(self.known, self.why, self.attributed, self.default)

    def get(self, name: str) -> str | None:
        return self.known.get(name)

    def field_separators(self) -> str | None:
        """IFS as the line leaves it, for splitting an unquoted expansion; None when it cannot be told.

        Only a word naming IFS changes it: a line that never does leaves the default every shell starts with, a
        prefix assignment (`IFS=: read`) sets it for its one command only. read, printf -v and the like assign
        the names they are given, whatever else the walk forgets on their account (design §7.2: eval and source
        setting IFS out of sight are not modelled).
        """
        value = self.get("IFS")
        if value is not None:
            return value
        return lx.DEFAULT_IFS if self.why.get("IFS", WHY_PREFIX) == WHY_PREFIX else None

    def forget_loop_variable(self, name: str) -> None:
        """The variable of a loop that is not unrolled (lx.Syntax.command)."""
        self.forget(name, _WHY_LOOP_NOT_UNROLLED)

    def set(self, name: str, value: str) -> None:
        self.known[name] = value
        self.why.pop(name, None)

    def forget(self, name: str, why: str) -> None:
        self.known.pop(name, None)
        self.why[name] = why

    def forget_all(self, why: str) -> None:
        for name in list(self.known):
            self.forget(name, why)
        self.why[_ANY_NAME] = why

    def touched(self, name: str) -> bool:
        """The line may have set `name`: it is known, was forgotten, or every name was (eval, read ...)."""
        return name in self.known or name in self.why or _ANY_NAME in self.why

    def leave_subshell(self, inner: Names) -> None:
        """Back from `( ... )`: what was assigned inside is gone again."""
        for name in inner.known:
            if name not in self.known:
                self.why[name] = _WHY_SUBSHELL

    def swept_since(self, outer: Names) -> str | None:
        """Why the code run since these names were `outer` may have set any name out of sight (eval, read, source:
        forget_all); None when it could not."""
        anything = self.why.get(_ANY_NAME)
        return anything if anything is not None and anything != outer.why.get(_ANY_NAME) else None

    def after_detached(self, outer: Names, here: bool) -> Names:
        """These names were `outer` until code that ran apart from the rest of the line (a pipeline element, a
        background job: Walk._end) took over: `outer` again, with each name that code assigned not trusted
        (design §3.2). What it may have set out of sight counts only `here`, when it ran in this shell (zsh's
        last pipeline element): code in a subshell of its own cannot set this shell's names (table one)."""
        names = outer.copy()
        names.attributed |= self.attributed
        swept = self.swept_since(outer)
        if swept is not None and here:
            names.forget_all(swept)
        for name in (set(self.known) | set(self.why)) - {_ANY_NAME}:
            changed = self.known.get(name) != outer.known.get(name) or self.why.get(name) != outer.why.get(name)
            only_swept = not here and name not in self.known and self.why.get(name) == swept
            if changed and not only_swept:
                names.forget(name, _WHY_DETACHED)
        return names

    def explain(self, name: str) -> str:
        return self.why.get(name) or self.why.get(_ANY_NAME) or self.default


def _assignment_doubt(certain: bool, standalone: bool, appends: bool, value: str) -> str:
    """Why an assignment is not taken as its name's value ("" when it is)."""
    if not certain:
        return _WHY_MAYBE_SKIPPED
    if not standalone:
        return WHY_PREFIX
    if appends:
        return _WHY_APPEND
    if _NOT_LITERAL & set(value):  # empty is a literal too: unquoted, it expands to no word at all
        return _WHY_NOT_LITERAL
    return ""


def _rebinds(words: list[str], runs: list[lx.Run]) -> bool:
    """A command among `runs` (lx.runs_of) that runs in this shell and may assign names out of sight: eval, read,
    source and `.`, `printf -v` and the like. Only a command word counts: `git add .` sources nothing."""
    return any(run.here and (words[run.at] in _REBINDING_COMMANDS
                             or (words[run.at] == "printf" and _printf_assigns(words[run.at + 1:run.end])))
               for run in runs)


def _printf_assigns(args: list[str]) -> bool:
    """`printf -v NAME ...`: among the options before its format, one assigns a name."""
    for word in args:
        if not word.startswith("-") or word == "--":
            return False
        if word.startswith("-v"):
            return True
    return False


# Rule for a known literal (review 3): only a plain `VAR=literal`, or `export`,
# `local`, `readonly` without options before `VAR=literal`. declare and typeset
# always, the other three with any option (-i, -n, -l, -u, -a, -A ...), give names
# attributes under which a later value may be computed: those names stay unknown
# for the rest of the line.
_ATTRIBUTE_BUILTINS = frozenset({"declare", "typeset"})
_PLAIN_EXPORTERS = frozenset({"export", "local", "readonly"})


# An arithmetic assignment: `N++`, `--N`, `N = 1`, `N += 1`, `N <<= 1` (not `==`, `<=`, `>=`, `!=`).
_ARITHMETIC_ASSIGNMENT_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\+\+|--|(?:<<|>>|[-+*/%&^|])?=(?!=))|(?:\+\+|--)\s*([A-Za-z_][A-Za-z0-9_]*)")


def _arithmetic_expression(tokens: list[str]) -> str | None:
    """The expression of an arithmetic command (`(( ... ))`, `let ...`); None for any other command."""
    head, at = lx.command_name(tokens)
    if head == "let":
        return " ".join(tokens[at + 1:])
    if head.startswith("(("):
        return " ".join(tokens[at:])
    return None


def forget_arithmetic(expression: str, names: Names) -> None:
    """Forget every name an arithmetic expression assigns; all of them when it cannot be told (`$`, `[`)."""
    if any(ch in expression for ch in "$[`"):
        names.forget_all(_WHY_ARITHMETIC)
        return
    for target, prefixed in _ARITHMETIC_ASSIGNMENT_RE.findall(expression):
        names.forget(target or prefixed, _WHY_ARITHMETIC)


def _declared_names(args: list[str]) -> list[str]:
    """The names a declare/typeset/export/local/readonly argument list sets or gives attributes to."""
    names = []
    for word in args:
        name = word.split("=", 1)[0].removesuffix("+")
        if not word.startswith(("-", "+")) and lx.is_name(name):
            names.append(name)
    return names


def note_assignments(tokens: list[str], runs: list[lx.Run], names: Names, certain: bool
                       ) -> tuple[bool, list[str]]:
    """Update `names` from one simple command and what it runs (`runs`): (does it only assign, the names it
    remembered).

    `certain`: whenever a later command of its chain runs, it ran (not after ||; Walk._join). An assigning
    builtin an executor runs elsewhere (`sudo export W=x`) assigns nothing here.
    """
    head, at, here = lx.command_word(tokens, runs)
    if _rebinds(tokens, runs):
        names.forget_all(_WHY_REBOUND)
        return False, []
    expression = _arithmetic_expression(tokens)
    if expression is not None:
        forget_arithmetic(expression, names)
        return False, []
    for prefix in filter(None, map(lx.assignment, tokens[:at])):
        names.forget(prefix.name, WHY_PREFIX)  # temporary, or kept by a special builtin: not trusted
    args = tokens[at + 1:]
    if here and (head in _ATTRIBUTE_BUILTINS
                 or (head in _PLAIN_EXPORTERS and any(a.startswith(("-", "+")) for a in args))):
        if any("n" in a[1:] for a in args if a.startswith(("-", "+")) and not a.startswith("--")):
            names.forget_all(_WHY_REBOUND)  # a nameref makes another name an alias
        for name in _declared_names(args):
            names.attributed.add(name)
            names.forget(name, _WHY_ATTRIBUTES)
        return False, []
    exporting = here and head in _PLAIN_EXPORTERS
    assignments = list(filter(None, map(lx.assignment, args if exporting else tokens)))
    pure = not head
    recorded = []
    for assigned in assignments:
        doubt = _WHY_ATTRIBUTES if assigned.name in names.attributed else _assignment_doubt(
            certain, pure or exporting, assigned.appends, assigned.value)
        if doubt:
            names.forget(assigned.name, doubt)
        else:
            names.set(assigned.name, assigned.value)
            recorded.append(assigned.name)
    return pure, recorded


def forget_assigned(tokens: list[str], runs: list[lx.Run], names: Names, why: str = WHY_IN_BODY) -> None:
    """Where nothing is tracked, every name a word may assign is forgotten."""
    if _rebinds(tokens, runs):
        names.forget_all(_WHY_REBOUND)
    expression = _arithmetic_expression(tokens)
    if expression is not None:
        forget_arithmetic(expression, names)
    head, at = lx.command_name(tokens)
    if head in _ATTRIBUTE_BUILTINS | _PLAIN_EXPORTERS:
        names.attributed.update(_declared_names(tokens[at + 1:]))
    for assigned in filter(None, map(lx.assignment, tokens)):
        names.forget(assigned.name, why)
