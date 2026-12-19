#!/usr/bin/env python3
"""Release rehearsal: the release checklist on a throwaway copy, up to the steps that cannot be
undone, without touching anything real.

    python3 scripts/release_rehearsal.py --version 1.19.0 --previous v1.18.2 \\
        (--candidate REV | --worktree DIR) --title "v1.19.0 - <subtitle>" \\
        --words <word list kept outside the repository> [--message <commit message draft>] \\
        [--only STAGE ...] [--skip STAGE ...] [--keep]

The first time a push command, an install path or a migration runs should not be the
release itself. Everything happens below one folder (``--workdir``, by default
``.worktrees/release-<version>/`` of this checkout, which Git ignores):

  * an independent clone (not a worktree) at the candidate: a commit, or a snapshot of a
    worktree with its uncommitted and untracked files;
  * the trial release commit in that clone: the version set and both dashboard builds
    rebuilt as the release sets them, the commit message draft as its message; the real
    repository gets no commit and no tag;
  * two local bare repositories standing in for the remotes, seeded from one
    ``git ls-remote`` of the real ones and refusing what the real ones refuse (non
    fast-forward pushes, deletions); the clone holds no address of a real remote;
  * isolated home, configuration, data, cache and temporary folders, and free ports.

The guard wraps every command: on macOS each runs under the kernel sandbox (writes only
below the work folder, port 8000 closed) unless it sandboxes itself or is the full test run
(run as a developer or a CI runner runs it, home and data still isolated); after each one, what
the install lifecycle check compares (site-packages, the real Claude Code, OS and Codex
install surfaces, the repository's ``git status``) and the names in the real OS data folder
are compared with the start. A change there, or a write the sandbox refused on one of those
places, stops the rehearsal at once (exit 3); nothing real is cleaned up by this script.

Every git, copy and probe command goes through that same runner, so none of them reads the
account's Git configuration (its hooks included) or writes outside the work folder unseen.

Each run writes its logs and every file a stage reads into a folder of its own,
``runs/<local time>-<pid>/``; a stage reads only what this run wrote there, from a command
that exited as it should, about this candidate. Every stage ends pass, fail or unverified (with
why and what covers it later); a pass whose details carry an item marked ``?`` (not verified,
with what covers it) is unverified, and a stage that crashes fails. A stage that does not apply
is skipped, with why. The results go to ``result.json`` and ``result.md``, the release's fixed
values to ``state.json`` (read by scripts/release_commands.py), with the commit each stage last
passed on (``passed``): a pass holds for that commit only. The trial commit takes the candidate's
commit date, so the same input makes the same commit and a run of some stages (``--only``) keeps
the passes of the others; a changed draft makes another commit, which the stages not rerun have
not passed on (release_commands.py --scanned-sha refuses it). The clone, stand-ins and
isolated folders are removed at the end unless ``--keep``. Judging the results (CHANGELOG,
upgrade notes, scan hits, failures) is the rehearsal agent's work; this script decides nothing
it can only guess.

Exit: 0 no stage failed, 1 a stage failed, 2 usage error, 3 the guard stopped the run.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
PASS, FAIL, UNVERIFIED, SKIPPED = "pass", "fail", "unverified", "skipped"
# What a command inherits: where the tools are, the locale, the terminal, and how to reach the network.
INHERITED = frozenset({"PATH", "SHELL", "USER", "LOGNAME", "LANG", "TZ", "TERM", "__CF_USER_TEXT_ENCODING",
                       "http_proxy", "https_proxy", "all_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                       "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"})
STARTUP_LIMIT = 300  # seconds to healthy on a copy of the real database (scripts/release_drill.py)
STAGE_TIMEOUT = 3600
VOLATILE = re.compile(r"(-wal|-shm|-journal|\.lock|\.pid|\.tmp)$")  # names a running service makes and removes
NETWORK = re.compile(r"could not resolve|timed? ?out|connection refused|network is unreachable|no such host|"
                     r"ENOTFOUND|EAI_AGAIN|getaddrinfo|Failed to connect|unable to access|error connecting", re.I)
LATER = "打 tag 前在公开测试仓跑完整矩阵（登记 6d73ccdb），或发版后看公开仓 CI"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


lifecycle = _load("check_install_lifecycle", ROOT / "scripts" / "check_install_lifecycle.py")
utc_now = _load("_rehearsal_clock", ROOT / "src" / "aiteam" / "clock.py").utc_now
core = _load("_rehearsal_hook_core", ROOT / "src" / "aiteam" / "hooks" / "hook_core.py")
triage = _load("_rehearsal_dependency_triage", ROOT / "scripts" / "dependency_triage.py")


class Outcome(NamedTuple):
    status: str
    summary: str
    details: list[str] = []
    compensation: str = ""


class GuardTripped(Exception):  # noqa: N818 - a verdict that stops the run, not an error
    """Something real changed, or the sandbox refused a write to a real place."""


class Guard:
    """What must not change: the lifecycle check's real surfaces, and the names in the real data folder."""

    def __init__(self, repo: Path, data_dir: Path | None, work: Path) -> None:
        self.repo, self.data_dir, self.work = repo, data_dir, work
        self.before = self.snapshot()
        # Where a refused write counts: the repository, the data folder, and the folders of the install surfaces.
        surfaces = {str(Path(key.split(" [")[0]).parent) for key in self.before if key.startswith("/")}
        self.places = sorted({str(repo), *([str(data_dir)] if data_dir else []), *surfaces})

    def snapshot(self) -> dict:
        state = lifecycle.snapshot(self.repo)
        if self.data_dir and self.data_dir.is_dir():
            state[f"names in {self.data_dir}"] = sorted(n for n in os.listdir(self.data_dir) if not VOLATILE.search(n))
        return state

    def check(self, command: str, output: str, *, sandboxed: bool = False) -> None:
        """Raise GuardTripped when a watched place changed since the start, or ``command`` was refused a write there."""
        after = self.snapshot()
        moved = lifecycle.changed(self.before, after)
        refused = [line.strip()[:300] for line in output.splitlines() if "Operation not permitted" in line
                   and any(place in line.replace(str(self.work), "<work>") for place in self.places)]
        lines = []
        for key in moved:
            lines.append(f"「{command}」之后真实目录有变化：{key}")
            if key.startswith("names in "):
                lines += [f"  新出现 {key[9:]}/{name}" for name in sorted(set(after[key]) - set(self.before[key]))]
        if moved and sandboxed and not refused:
            lines.append("  这条命令在内核沙箱里跑，沙箱没有拒绝过写入：变化多半来自本机别的进程，核实是谁改的再重跑")
        lines += [f"「{command}」试图写真实目录，被内核沙箱拒绝：{line}" for line in refused]
        if lines:
            raise GuardTripped("\n".join(lines))


def said(result: subprocess.CompletedProcess) -> str:
    """Everything a command printed (its output, then its errors): for reading, never for parsing."""
    return "\n".join(part.rstrip("\n") for part in (result.stdout, result.stderr) if part.strip())


def tail(text: str, lines: int = 25) -> list[str]:
    return [line[:400] for line in text.strip().splitlines()[-lines:]]


def checklist(results: dict[str, subprocess.CompletedProcess], lines: int = 8) -> tuple[list[str], list[str]]:
    """Failed names, and one line per check with the failures' output tails."""
    failed = [name for name, result in results.items() if result.returncode != 0]
    details = []
    for name, result in results.items():
        details.append(f"{'✗' if name in failed else '✓'} {name}")
        details += [f"  {line}" for line in tail(said(result), lines)] if name in failed else []
    return failed, details


class Rehearsal:
    STAGES = (("trial", "试发版提交"), ("preflight", "预检与构建"), ("full_tests", "全量测试"),
              ("lifecycle", "生命周期"), ("upgrade_drill", "升级演练"), ("facts", "事实与基线"),
              ("docs", "文档结构"), ("dependencies", "依赖"), ("public_scan", "公开面"),
              ("stand_in_release", "替身发版"), ("other_systems", "别的系统"), ("external_state", "只读外部状态"))

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.source = (args.worktree or ROOT).resolve()
        self.work = (args.workdir or ROOT / ".worktrees" / f"release-{args.version}").resolve()
        self.clone = self.work / "clone"
        # This run's logs and outputs, never an earlier run's.
        self.logs = self.work / "runs" / f"{utc_now().astimezone():%Y%m%d-%H%M%S-%f}-{os.getpid()}"
        self.state_path = self.work / "state.json"
        self.state: dict = {"version": args.version, "previous": args.previous, "title": args.title}
        self.state["passed"] = self.earlier_passes()
        self.results: list[dict] = []
        self.sandbox = sys.platform == "darwin" and not args.no_sandbox
        resolved = core.resolve_data_dir()
        self.data_dir = args.data_dir or (Path(resolved.path) if resolved.mode != "missing" else None)
        self.guard: Guard | None = None
        self._facts: dict | None = None
        self._seeds: tuple[dict[str, dict[str, str]], list[str]] | None = None

    # ------------------------------------------------------------ running things

    def env(self, **extra: str) -> dict[str, str]:
        """A command's environment, the way a CI runner starts one: this machine's tools, locale and network
        settings only (nothing a shell, a session or a test runner set); every folder a tool writes points into
        the work folder, and the host folders follow the isolated home."""
        keep = {k: v for k, v in os.environ.items() if k in INHERITED or k.startswith("LC_")}
        iso = self.work / "iso"
        return {**keep, "HOME": str(iso / "home"), "TMPDIR": str(iso / "tmp"), "XDG_CACHE_HOME": str(iso / "cache"),
                "XDG_CONFIG_HOME": str(iso / "config"), "XDG_DATA_HOME": str(iso / "share"),
                "UV_CACHE_DIR": str(iso / "cache" / "uv"), "npm_config_cache": str(iso / "cache" / "npm"),
                "PIP_CACHE_DIR": str(iso / "cache" / "pip"), "AITEAM_DATA_DIR": str(iso / "data"),
                "PYTHONPATH": str(self.clone / "src"), **extra}

    def run(self, name: str, argv: list[str], *, env: dict | None = None, sandboxed: bool = True,
            timeout: int = STAGE_TIMEOUT) -> subprocess.CompletedProcess:
        """One command, logged to <this run>/<name>.log, sandboxed on macOS unless it sandboxes itself, then guarded."""
        command = lifecycle.sandboxed(argv, self.work, autostart=False) if sandboxed and self.sandbox else argv
        started = time.monotonic()
        process = subprocess.Popen(command, cwd=self.clone if self.clone.is_dir() else self.work,
                                   env=env or self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            out, err = process.communicate()
            err += f"\n[rehearsal] timed out after {timeout}s".encode()
            process.returncode = 124
        # Kept apart: what some commands print on stdout is data (JSON, refs, a script), their warnings are not.
        result = subprocess.CompletedProcess(argv, process.returncode, out.decode("utf-8", errors="replace"),
                                             err.decode("utf-8", errors="replace"))
        with (self.logs / f"{name}.log").open("a", encoding="utf-8") as log:
            log.write(f"$ {' '.join(argv)}\n{said(result)}\n"
                      f"[exit {process.returncode}, {time.monotonic() - started:.1f}s]\n\n")
        if self.guard is not None:
            self.guard.check(name, said(result), sandboxed=sandboxed and self.sandbox)
        return result

    def script(self, name: str, script: str, *args: str, **kwargs) -> subprocess.CompletedProcess:
        """One of the candidate's own scripts (the clone's copy)."""
        return self.run(name, [sys.executable, str(self.clone / "scripts" / script), *args], **kwargs)

    def git(self, cwd: Path, *args: str, check: bool = True, **kwargs) -> str:
        """git in ``cwd`` through ``run`` (logged to git.log): its output, raising on failure when ``check``."""
        result = self.run("git", ["git", "-C", str(cwd), *args], **kwargs)
        if check and result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
        return result.stdout.strip()

    def git_ok(self, cwd: Path, *args: str) -> bool:
        return self.run("git", ["git", "-C", str(cwd), *args]).returncode == 0

    def main_checkout(self) -> Path:
        """The checkout the source belongs to: its ignored docs are private, its dashboard packages reusable."""
        return Path(self.git(self.source, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent

    @staticmethod
    def account_env(**extra: str) -> dict[str, str]:
        """This account's environment without what a calling Git sets: for what must see the account's Git
        configuration (credentials, global ignore rules) or reach the network."""
        return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **extra}

    @staticmethod
    def output(result: subprocess.CompletedProcess, path: Path, *, codes: tuple[int, ...] = (0,), **about):
        """What a command wrote to ``path`` in this run, when it exited with one of ``codes`` and the output names
        ``about`` (the candidate it is for); None otherwise."""
        data = _json(path) if result.returncode in codes else None
        if not isinstance(data, dict) or any(data.get(key) != value for key, value in about.items()):
            return None
        return data

    def save_state(self) -> None:
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def earlier_passes(self) -> dict[str, str]:
        """The commit each stage last passed on in earlier runs of this release here; none once its version,
        previous release or tag title changed."""
        earlier = _json(self.state_path)
        if not isinstance(earlier, dict) or any(earlier.get(key) != self.state[key]
                                                for key in ("version", "previous", "title")):
            return {}
        passed = earlier.get("passed")
        return dict(passed) if isinstance(passed, dict) else {}

    def record(self, name: str, status: str) -> None:
        """Bind a stage's pass to the commit it ran on; a stage that ran and did not pass has no pass left."""
        if status == PASS and self.state.get("sha"):
            self.state["passed"][name] = self.state["sha"]
        else:
            self.state["passed"].pop(name, None)

    def left_out(self, name: str) -> str:
        """Why a stage did not run, and whether its last pass holds for this run's commit."""
        passed = self.state["passed"].get(name)
        if passed is None:
            return "按 --only/--skip 没跑"
        if passed == self.state.get("sha"):
            return f"按 --only/--skip 没跑；上次在同一个发版提交 {passed[:12]} 上通过"
        return f"按 --only/--skip 没跑；上次通过是在 {passed[:12]}，不是本次的发版提交"

    def facts(self) -> dict:
        """The upgrade fact table, previous release against the trial commit (computed once)."""
        if self._facts is None:
            out = self.logs / "facts.json"
            found = self.script("facts", "release_facts.py", self.args.previous, self.state["sha"], "--repo",
                                str(self.clone), "--json", str(out))
            self._facts = self.output(found, out, previous=self.args.previous, candidate=self.state["sha"])
            if self._facts is None:
                raise RuntimeError("升级事实表没生成：" + " ".join(tail(said(found), 3)))
        return self._facts

    # ------------------------------------------------------------ 1 trial release commit

    def stage_trial(self) -> Outcome:
        shutil.rmtree(self.clone, ignore_errors=True)
        self.git(self.work, "clone", "--quiet", "--no-checkout", str(self.source), str(self.clone))
        self.git(self.clone, "remote", "remove", "origin")
        base = self.git(self.source, "rev-parse", f"{self.args.candidate or 'HEAD'}^{{commit}}")
        self.git(self.clone, "fetch", "-q", str(self.source), base)
        self.git(self.clone, "checkout", "-q", "-B", "master", base)
        details = []
        if self.args.worktree:
            self.git(self.clone, "read-tree", "--reset", "-u", self.snapshot(base))
            details.append(f"候选是工作树 {self.source} 的快照（git add -A 所见：含未提交、未跟踪与已暂存的删除），"
                           f"底座 {base}")
        self.state["candidate"] = base
        self.link_node_modules()
        if self.args.no_trial_commit:
            details.append("按 --no-trial-commit 不改版本号、不重建 dist：候选原样当作发版提交")
        else:
            for name, script, args in (("trial-version", "release_version.py", (self.args.version,)),
                                       ("trial-dist", "release_dist.py", ("--root", str(self.clone)))):
                result = self.script(name, script, *args)
                if result.returncode != 0:
                    return Outcome(FAIL, f"{script} 失败", tail(said(result)))
                details.append(tail(result.stdout, 1)[0] if result.stdout.strip() else f"{script}：完成")
        self.git(self.clone, "add", "-A")
        if self.git_ok(self.clone, "diff", "--cached", "--quiet"):
            details.append("候选已是发版形态：没有试发版提交，候选本身即发版提交")
        else:
            message = self.args.message or self.logs / "commit-message.txt"
            if not self.args.message:
                message.write_text(f"release: v{self.args.version} (rehearsal trial commit)\n", encoding="utf-8")
            self.git(self.clone, "commit", "-q", "-F", str(message),
                     env=self.env(**self.identity(), **self.dated(base)))
            details.append("试发版提交的说明取" + (f"草稿 {self.args.message}" if self.args.message else "占位文字"))
        self.state["sha"] = self.git(self.clone, "rev-parse", "HEAD")
        self.state["tree"] = self.git(self.clone, "rev-parse", "HEAD^{tree}")
        self.save_state()
        details.append(f"发版提交（副本内）{self.state['sha']}，树 {self.state['tree']}")
        return Outcome(PASS, "副本与试发版提交就绪", details)

    def snapshot(self, base: str) -> str:
        """The worktree's tree as a commit made there would take it: ``git add -A`` into a temporary index started
        from ``base``, under the account's ignore rules, its objects written to the clone (nothing to the source)."""
        index = self.logs / "snapshot.index"
        env = self.account_env(GIT_INDEX_FILE=str(index), GIT_OBJECT_DIRECTORY=str(self.clone / ".git" / "objects"))
        self.git(self.source, "read-tree", base, env=env)
        self.git(self.source, "add", "-A", env=env)
        return self.git(self.source, "write-tree", env=env)

    def dated(self, base: str) -> dict[str, str]:
        """The candidate's commit date as the trial commit's: the same input makes the same commit, so a rerun of
        some stages keeps the passes of the others (``passed``), and a changed draft makes a new commit."""
        when = self.git(self.clone, "log", "-1", "--format=%cd", "--date=raw", base)
        return {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}

    def identity(self) -> dict[str, str]:
        """The author and committer a commit made in the source would name (its configured user, read only)."""
        found = {}
        for key, names in (("user.name", ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME")),
                           ("user.email", ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"))):
            value = self.git(self.source, "config", "--get", key, check=False, env=self.account_env())
            found.update(dict.fromkeys(names, value) if value else {})
        return found

    def link_node_modules(self) -> None:
        """The dashboard's installed packages, copied on write from the source (npm ci when the lock differs)."""
        candidates = (self.source / "dashboard" / "node_modules", self.main_checkout() / "dashboard" / "node_modules")
        installed = next((p.resolve() for p in candidates if p.is_dir()), None)
        target = self.clone / "dashboard" / "node_modules"
        lock = self.clone / "dashboard" / "package-lock.json"
        if installed and (installed.parent / "package-lock.json").read_bytes() == lock.read_bytes():
            copied = self.run("node-modules", ["cp", "-cR" if sys.platform == "darwin" else "-R", str(installed),
                                               str(target)])
            if copied.returncode != 0:
                raise RuntimeError(f"前端依赖没复制成（见 {self.logs / 'node-modules.log'}）")
        elif self.run("npm-ci", ["npm", "--prefix", str(self.clone / "dashboard"), "ci"]).returncode != 0:
            raise RuntimeError(f"npm ci 失败，前端依赖没装上（见 {self.logs / 'npm-ci.log'}）")

    # ------------------------------------------------------------ 2 preflight and build

    def stage_preflight(self) -> Outcome:
        dist = self.logs / "dist"
        checks = {"预检（ruff、eslint、机检）": self.run("preflight", ["bash", "scripts/preflight.sh", "--fast"]),
                  "前端回归": self.run("dashboard-test", ["npm", "--prefix", "dashboard", "test"]),
                  "打包": self.run("build", ["uvx", "--from", "build", "pyproject-build", "--outdir", str(dist), "."])}
        archives = sorted(dist.glob("ai_team_os-*.tar.gz"))
        if archives:
            checks["sdist 内容门禁"] = self.script("sdist", "check_sdist_contents.py", str(archives[-1]))
        failed, details = checklist(checks, 10)
        if failed == ["打包"] and NETWORK.search(said(checks["打包"])):
            return Outcome(UNVERIFIED, "打包要联网取构建后端，没取到", details, "联网后重跑本阶段")
        passed = "预检、前端回归、打包与 sdist 门禁通过"
        return Outcome(FAIL if failed else PASS, "预检或构建失败" if failed else passed, details)

    # ------------------------------------------------------------ 3 the full test run

    def stage_full_tests(self) -> Outcome:
        """The suite the way a CI runner runs it: outside the kernel sandbox (which refuses ``ps``) and with a
        short temporary folder in /tmp. Below a work folder whose path has spaces some hundred tests fail on the
        spaces alone, below a test scheduler's long temporary path a few on the length. The home and data
        folders stay isolated, and the guard still looks."""
        scratch = Path(tempfile.mkdtemp(prefix="ar-", dir="/tmp" if Path("/tmp").is_dir() else None))
        try:
            tests = self.run("full-tests", [sys.executable, "-m", "pytest", "tests/", "-n", "auto", "--dist",
                                            "loadfile", "-q", "-p", "no:cacheprovider"],
                             env=self.env(TMPDIR=str(scratch)), sandboxed=False, timeout=STAGE_TIMEOUT * 2)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        summary = next((line for line in reversed(tests.stdout.splitlines())
                        if re.search(r"\d+ (passed|failed|error)", line)), f"退出码 {tests.returncode}")
        failures = [line for line in tests.stdout.splitlines() if line.startswith(("FAILED ", "ERROR "))]
        unexplained = tail(said(tests), 15) if tests.returncode and not failures else []  # e.g. collection broke
        return Outcome(PASS if tests.returncode == 0 else FAIL, summary.strip("= "), failures[:40] or unexplained)

    # ------------------------------------------------------------ 4 install lifecycle and the Codex surface

    def stage_lifecycle(self) -> Outcome:
        check = self.script("lifecycle", "check_install_lifecycle.py", "--repo", str(self.clone), "--ref",
                            self.state["sha"], "--old", self.args.previous, sandboxed=False)
        codex = self.script("codex-isolated", "check_codex_isolated_install.py", "--work",
                            str(self.logs / "codex-isolated"))
        # Exit 2 with its own words is a machine without Codex; any other exit 2 (a usage error) is a failure.
        no_codex = codex.returncode == 2 and "Codex is not installed" in codex.stdout
        checks = {"新装、从上一版更新、回退再更新": check}
        if not no_codex:
            checks["Codex 装进隔离目录、核对预览、更新、对账"] = codex
        failed, details = checklist(checks, 12)
        if no_codex:
            details.append("? Codex 装机面未验：本机没有 Codex（补偿：装了 Codex 的机器上重跑本阶段）")
        if failed:
            return Outcome(FAIL, "生命周期或 Codex 装机面有失败", details)
        return Outcome(PASS, "生命周期" + ("通过" if no_codex else "与 Codex 隔离对账通过"), details)

    # ------------------------------------------------------------ 5 upgrade drill on a copy of the real data

    def stage_upgrade_drill(self) -> Outcome:
        if sys.platform != "darwin":
            return Outcome(SKIPPED, "只在 macOS 上演练（裁定 2）")
        if not self.args.force_drill and not self.facts()["modules"]["upgrade_drill"]:
            return Outcome(SKIPPED, "本版没动迁移与表结构（升级事实表）")
        if self.data_dir is None or not (self.data_dir / "aiteam.db").is_file():
            return Outcome(UNVERIFIED, "本机没有真实数据库可演练", [], "维护者升级后留意首次启动耗时")
        expect = ["--expect-version", self.args.version]
        if not self.args.force_drill:
            expect += ["--expect-generation", str(self.facts()["generations"]["candidate"]["schema_generation"])]
        drill = self.script("upgrade-drill", "release_drill.py", "--data-dir", str(self.data_dir), "--work",
                            str(self.logs / "drill"), "--limit", str(self.args.startup_limit), *expect,
                            sandboxed=False, timeout=self.args.startup_limit + 600)
        log = self.logs / "drill" / "api.log"
        if log.is_file():
            self.guard.check("upgrade-drill api", log.read_text(encoding="utf-8", errors="replace"))
        details = tail(said(drill), 12)
        if drill.returncode != 0:
            return Outcome(FAIL, "升级演练失败：" + (details[1] if len(details) > 1 else "见日志"), details)
        return Outcome(PASS, details[0] if details else "升级演练通过", details)

    # ------------------------------------------------------------ 6 facts and the published baseline

    def stage_facts(self) -> Outcome:
        modules = self.facts()["modules"]
        baseline = self.script("baseline", "release_baseline.py", "--previous", self.args.previous, "--candidate",
                               self.state["sha"], "--repo", str(self.clone))
        details = [f"事实表 {self.logs / 'facts.json'}（全文交判读）",
                   "生效的条件模块：" + json.dumps(modules, ensure_ascii=False), *tail(said(baseline), 12)]
        if baseline.returncode != 0:
            return Outcome(FAIL, "候选与已发布的代号基线不一致", details)
        return Outcome(PASS, "事实表已生成，代号基线一致", details)

    # ------------------------------------------------------------ 7 documents

    def stage_docs(self) -> Outcome:
        failed, details = checklist({
            "中英 CHANGELOG 镜像（I45）": self.script("docs-mirror", "check_changelog_mirror.py"),
            f"CHANGELOG 有 {self.args.version} 段、版本五处一致": self.script(
                "docs-notes", "release_notes.py", self.args.version, *self.repo_arg(), "--out",
                str(self.logs / "notes.md")),
            "MCP 启动方式、旧版本号、frontmatter（I46）": self.script("docs-surfaces", "check_release_surfaces.py")})
        return Outcome(FAIL if failed else PASS, f"{len(failed)} 项文档结构检查失败" if failed else "文档结构一致",
                       details)

    # ------------------------------------------------------------ 8 dependencies

    def stage_dependencies(self) -> Outcome:
        """The alerts, read by the triage's own parser, then triaged with the human judgments given (--judge)."""
        missing, inputs = [], []
        npm = self.args.npm_audit or self.logs / "npm-audit.json"
        if not self.args.npm_audit:
            audit = self.run("npm-audit", ["npm", "--prefix", "dashboard", "audit", "--json"])
            npm.write_text(audit.stdout, encoding="utf-8")
        bot = self.args.dependabot or self.logs / "dependabot.json"
        if not self.args.dependabot:
            slug = self.public_slug()
            alerts = self.run("dependabot", ["gh", "api", "--paginate", f"repos/{slug}/dependabot/alerts?state=open"],
                              env=self.account_env(), sandboxed=False, timeout=120) if slug else None
            bot.write_text(alerts.stdout if alerts and alerts.returncode == 0 else "", encoding="utf-8")
        for flag, path, read, what in (("--npm-audit", npm, triage.from_npm_audit, "npm audit 没有可读的结果"),
                                       ("--dependabot", bot, triage.from_dependabot, "公开仓的依赖告警读不到")):
            try:
                read(path.read_text(encoding="utf-8"))
            except triage.INPUT_ERRORS as exc:
                missing.append(f"{what}：{type(exc).__name__}: {str(exc)[:160]}")
            else:
                inputs += [flag, str(path)]
        python_status, python_lines = self.python_audit()
        details = python_lines + missing
        holding = False
        if inputs:
            judged = [arg for ghsa, impact in self.args.judge for arg in ("--judge", f"{ghsa}={impact}")]
            result = self.script("triage", "dependency_triage.py", *inputs, *judged, sandboxed=False)
            overridden = [line.strip() for line in result.stdout.splitlines() for ghsa, impact in self.args.judge
                          if f" {ghsa} " in line and f" judged {impact}: " in line]
            details = [f"按人工判定（--judge）定级：{line}" for line in overridden] + tail(said(result), 20) + details
            holding = result.returncode != 0
        if holding or python_status == FAIL:
            return Outcome(FAIL, "有挡发版的依赖告警", details)
        if missing or python_status == UNVERIFIED:
            return Outcome(UNVERIFIED, "依赖告警的来源没取全", details,
                           f"按 {self.logs} 下 npm-audit、dependabot、pip-audit 三份日志查明原因（断网就联网）后重跑"
                           "本阶段，或用 --npm-audit、--dependabot、--pip-audit 交入结果文件")
        return Outcome(PASS, "依赖分流没有挡发版项", details)

    def python_audit(self) -> tuple[str, list[str]]:
        """The candidate's Python runtime dependencies through pip-audit (it gives no severity: any hit holds)."""
        if self.args.pip_audit:
            report = _json(self.args.pip_audit)
        else:
            pyproject = tomllib.loads((self.clone / "pyproject.toml").read_text(encoding="utf-8"))
            specs = triage.runtime_requirements(pyproject)
            requirements = self.logs / "requirements.txt"
            requirements.write_text("\n".join(specs) + "\n", encoding="utf-8")
            audit = self.run("pip-audit", ["uvx", "pip-audit", "-r", str(requirements), "--format", "json",
                                           "--progress-spinner", "off", "--output", str(self.logs / "pip-audit.json")],
                             timeout=600)
            report = _json(self.logs / "pip-audit.json") if audit.returncode in (0, 1) else None
        if not isinstance(report, dict):
            return UNVERIFIED, ["候选的 Python 运行期依赖：pip-audit 没有结果"]
        found = [f"  {dep['name']} {dep['version']}: {v['id']} {v.get('aliases', [])}"
                 for dep in report.get("dependencies", []) for v in dep.get("vulns", [])]
        if found:
            return FAIL, ["候选的 Python 运行期依赖有已知漏洞（pip-audit 不给级别，按分流第 3 条从严，修好或写出"
                          "不可达证据才发版）：", *found]
        return PASS, [f"候选的 Python 运行期依赖：{len(report.get('dependencies', []))} 个包，没有已知漏洞"]

    def repo_arg(self) -> list[str]:
        """release_notes.py's --repo: the clone has no real remote to read it from."""
        slug = self.public_slug()
        return ["--repo", slug] if slug else []

    def public_slug(self) -> str | None:
        match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$",
                          self.git(self.source, "remote", "get-url", "public", check=False))
        return match.group(1) if match else None

    # ------------------------------------------------------------ 9 public surface

    def stage_public_scan(self) -> Outcome:
        if not self.args.words or not self.args.words.is_file():
            return Outcome(FAIL, "没给词表（--words）：公开面扫描不能当作零命中")
        title = self.logs / "tag-message.txt"
        title.write_text(f"{self.args.title}\n", encoding="utf-8")
        out = self.logs / "scan.json"
        argv = ["--words", str(self.args.words), "--base", self.args.previous, "--head", self.state["sha"],
                "--repo", str(self.clone), "--private-docs-from", str(self.main_checkout()),
                "--tag-message", str(title), "--json", str(out)]
        argv += ["--worktree", str(self.source)] if self.args.worktree else []
        argv += ["--message", str(self.args.message)] if self.args.message else []
        scan = self.script("scan", "release_scan.py", *argv, sandboxed=False)
        found = self.output(scan, out, codes=(0, 1), base=self.args.previous, head=self.state["sha"])
        # Exit 1 is hits, and also an uncaught error: only a result whose hits match the exit code is the scan's.
        if found is None or scan.returncode != (1 if found["hits"] else 0):
            return Outcome(FAIL, "公开面扫描没跑完", tail(said(scan)))
        hits, identities = found["hits"], found["new_identities"]
        terms: dict[str, int] = {}
        for hit in hits:
            terms[hit["term"]] = terms.get(hit["term"], 0) + 1
        details = [f"命中全文 {out}（逐条交判读）", "按词计数：" + "，".join(f"{t} {n}" for t, n in
                                                         sorted(terms.items(), key=lambda item: -item[1]))]
        details += [f"[{h['kind']}] {h['term']} @ {h['where']}: {h['text'][:120]}" for h in hits[:15]]
        details += [f"… 另有 {len(hits) - 15} 处"] if len(hits) > 15 else []
        details += [f"首次公开的身份：{who}" for who in identities]
        summary = f"六类公开面扫完：命中 {len(hits)} 处、首次公开的身份 {len(identities)} 个，待判读"
        return Outcome(PASS, summary, details)

    # ------------------------------------------------------------ 10 stand-in release

    def stage_stand_in_release(self) -> Outcome:
        seeds, notes = self.seeds()
        details, failed, shells = list(notes), False, []
        tag = self.run("tag", ["bash", "--noprofile", "--norc", "-c", self.commands("tag")])
        ref = f"refs/tags/v{self.args.version}"
        made = self.git(self.clone, "rev-parse", "-q", "--verify", ref, check=False)
        if tag.returncode != 0 or not made:
            return Outcome(FAIL, "生成的打 tag 命令失败", details + tail(said(tag), 8))
        kind = self.git(self.clone, "cat-file", "-t", made)
        peeled = self.git(self.clone, "rev-parse", f"{ref}^{{commit}}")
        if kind != "tag" or peeled != self.state["sha"]:
            return Outcome(FAIL, f"tag 不合格：类型 {kind}（应为 annotated），指向 {peeled[:12]}", details)
        self.state["tag_object"] = made
        self.save_state()
        title = self.script("title", "release_notes.py", self.args.version, "--title-from-tag", *self.repo_arg(),
                            "--out", str(self.logs / "notes.md"))
        details.append(("✓" if title.returncode == 0 else "✗") + " tag 说明按 Release 工作流的规则校验")
        details += [f"  {line}" for line in tail(said(title), 6)] if title.returncode else []
        failed |= title.returncode != 0
        public = seeds.get("public", {}).get("refs/heads/master")
        if public and not self.git_ok(self.clone, "merge-base", "--is-ancestor", public, self.state["sha"]):
            details.append(f"✗ 公开仓 master {public[:12]} 不是发版提交的祖先：推送不能快进")
            failed = True
        for shell in (["zsh", "-f", "-c"], ["bash", "--noprofile", "--norc", "-c"]):
            if shutil.which(shell[0]) is None:
                details.append(f"? 本机没有 {shell[0]}：这一种 shell 下的推送未验"
                               f"（补偿：在有 {shell[0]} 的机器上重跑本阶段）")
                continue
            ok, why = self.push_with(shell, seeds)
            mark, note = ("✓", "") if ok else ("✗", f"：{why}")
            details.append(f"{mark} {shell[0]} 下执行生成的推送命令并核对两个替身远端{note}")
            failed |= not ok
            shells.append(shell[0])
        if failed:
            return Outcome(FAIL, "替身发版有失败项", details)
        pushed = f"与 {'、'.join(shells)} 下的推送" if shells else ""
        return Outcome(PASS, f"annotated tag、标题校验{pushed}通过", details)

    def commands(self, section: str) -> str:
        self.save_state()
        rendered = self.script(f"commands-{section}", "release_commands.py", str(self.state_path), "--section", section,
                               sandboxed=False)
        if rendered.returncode != 0:
            raise RuntimeError(said(rendered).strip())
        return rendered.stdout

    def seeds(self) -> tuple[dict[str, dict[str, str]], list[str]]:
        """Where the real remotes' master and version tags point: one ls-remote each per rehearsal."""
        if self._seeds is None:
            seeds, notes = {}, []
            for remote in ("origin", "public"):
                listed = self.run("ls-remote", ["git", "-C", str(self.source), "ls-remote", remote, "refs/heads/master",
                                                "refs/tags/v*"], env=self.account_env(), sandboxed=False, timeout=60)
                refs = {ref: sha for sha, ref in (line.split("\t") for line in listed.stdout.splitlines()
                                                  if "\t" in line) if not ref.endswith("^{}")}
                if listed.returncode != 0:
                    local = self.git(self.source, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/master",
                                     check=False)
                    refs = {"refs/heads/master": local} if local else {}
                    notes.append(f"? 读不到 {remote}（{listed.stderr.strip()[:80]}），按本地跟踪引用播种，"
                                 "能否快进没核实（补偿：联网后重跑本阶段）")
                override = getattr(self.args, f"{remote}_master")
                if override:
                    refs["refs/heads/master"] = self.git(self.source, "rev-parse", f"{override}^{{commit}}")
                    notes.append(f"{remote} 的 master 按 --{remote}-master 播种为 {override}")
                seeds[remote] = refs
            self._seeds = seeds, notes or ["替身远端按真实远端当前指向播种（各读一次 ls-remote）"]
        return self._seeds

    def push_with(self, shell: list[str], seeds: dict[str, dict[str, str]]) -> tuple[bool, str]:
        """Fresh stand-ins, the generated push commands in ``shell``, then the generated remote check."""
        self.git(self.clone, "fetch", "-q", str(self.source), "+refs/remotes/*:refs/seed/*",
                 "+refs/tags/*:refs/seed-tags/*")
        for remote, refs in seeds.items():
            bare = self.work / "remotes" / f"{remote}.git"
            shutil.rmtree(bare, ignore_errors=True)
            self.git(self.work, "init", "-q", "--bare", str(bare))
            self.git(bare, "config", "receive.denyNonFastForwards", "true")
            self.git(bare, "config", "receive.denyDeletes", "true")
            absent = [f"{ref} {sha[:12]}" for ref, sha in refs.items()
                      if not self.git_ok(self.clone, "cat-file", "-e", sha)]
            if absent:
                return False, f"真实远端 {remote} 指向本地没有的对象（先 git fetch {remote}）：{absent[:3]}"
            if refs:
                self.git(self.clone, "push", "-q", str(bare), *[f"{sha}:{ref}" for ref, sha in refs.items()])
            self.git(self.clone, "remote", "remove", remote, check=False)
            self.git(self.clone, "remote", "add", remote, str(bare))
        pushed = self.run(f"push-{shell[0]}", [*shell, self.commands("push")])
        if pushed.returncode != 0:
            return False, " ".join(tail(said(pushed), 2)) or f"退出码 {pushed.returncode}"
        verified = self.script(f"verify-{shell[0]}", "release_commands.py", str(self.state_path), "--verify", "--repo",
                               str(self.clone))
        return verified.returncode == 0, " ".join(tail(said(verified), 2))

    # ------------------------------------------------------------ 11 other systems

    def stage_other_systems(self) -> Outcome:
        details = [f"Windows：本机跑不了，未验；补偿：{LATER}"]
        docker = self.run("docker", ["docker", "info", "--format", "{{.ServerVersion}}"], env=self.account_env(),
                          sandboxed=False, timeout=30) if shutil.which("docker") else None
        if docker is None or docker.returncode != 0:
            details.insert(0, f"PEP 668（带外部管理标记的 Python）：没有在跑的容器环境，未验；补偿：{LATER}")
            return Outcome(UNVERIFIED, "别的系统都未验", details, LATER)
        pep = self.script("pep668", "check_pep668_lifecycle.py", "--old", self.args.previous, sandboxed=False,
                          env=self.account_env(TMPDIR=str(self.work / "iso" / "tmp")))
        details.insert(0, "PEP 668（容器里的生命周期）：" + ("通过" if pep.returncode == 0 else "失败"))
        if pep.returncode != 0:
            return Outcome(FAIL, "PEP 668 生命周期失败", details + tail(said(pep), 10))
        return Outcome(UNVERIFIED, "PEP 668 通过，Windows 未验", details, LATER)

    # ------------------------------------------------------------ 12 external state, read only

    def stage_external_state(self) -> Outcome:
        details, unread = [], []
        slug = self.public_slug()
        listed = self.run("desktop-variable", ["gh", "api", "--paginate", f"repos/{slug}/actions/variables"],
                          env=self.account_env(), sandboxed=False, timeout=60) if slug else None
        variables = _json_text(listed.stdout) if listed and listed.returncode == 0 else None
        if isinstance(variables, dict):
            chosen = {v["name"]: v["value"] for v in variables.get("variables", [])}.get("AITEAM_DESKTOP_RELEASE")
            this = chosen == f"v{self.args.version}"
            note = "指向本版" if this else "不是本版" if chosen else "未设置：本版不带桌面包"
            details.append(f"桌面包选择变量 AITEAM_DESKTOP_RELEASE：{chosen or '空'}（{note}）")
        else:
            unread.append("? 公开仓的桌面包选择变量读不到")
        prices = self.logs / "prices.json"
        stale = self.script("prices", "refresh_bundled_pricing.py", "--stale-only", "--root", str(self.clone), "--json",
                            str(prices), sandboxed=False)
        report = self.output(stale, prices)
        if report is not None:
            for provider, part in report.items():
                rows = part.get("stale", []) if isinstance(part, dict) else []
                details.append(f"随包 {provider} 价目核对超过 30 天：{len(rows)} 条（提醒，不挡发版）")
                models: dict[str, list[str]] = {}
                for row in rows:
                    models.setdefault(row["model"], []).append(row["verified_at"][:10])
                details += [f"  {model}：{len(days)} 条，核对于 {min(days)}" for model, days in models.items()]
        else:
            unread.append("? 随包价目新鲜度没查成：" + " ".join(tail(said(stale), 2))[:200])
        for remote in ("origin", "public"):
            branches = self.run("ls-remote", ["git", "-C", str(self.source), "ls-remote", remote, "refs/heads/ci/*"],
                                env=self.account_env(), sandboxed=False, timeout=60)
            if branches.returncode == 0:
                left = [line.split("\t")[1] for line in branches.stdout.splitlines() if "\t" in line]
                details.append(f"{remote} 上残留的 ci/* 分支：{', '.join(left) or '无'}")
            else:
                unread.append(f"? {remote} 的 ci/* 分支读不到")
        return Outcome(PASS, "外部状态已读", details + unread, "联网后重跑本阶段" if unread else "")

    # ------------------------------------------------------------ the run

    def wanted(self, name: str) -> bool:
        return name == "trial" or ((not self.args.only or name in self.args.only) and name not in self.args.skip)

    def stage(self, name: str) -> tuple[Outcome, str | None]:
        """One stage's outcome, and what the guard said when it stopped the rehearsal."""
        if name != "trial" and not self.state.get("sha"):
            return Outcome(UNVERIFIED, "试发版提交没做成，依赖它的阶段没跑", [], "修好第 1 阶段后重跑"), None
        try:
            outcome = getattr(self, f"stage_{name}")()
        except GuardTripped as exc:
            return Outcome(FAIL, "守卫停下了整次预演", str(exc).splitlines()), str(exc)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            return Outcome(FAIL, f"阶段崩溃：{type(exc).__name__}: {str(exc)[:300]}"), None
        # The summary agrees with the details: a pass that lists an item not verified is not a pass.
        open_items = [line[1:].strip() for line in outcome.details if line.startswith("?")]
        if outcome.status == PASS and open_items:
            outcome = Outcome(UNVERIFIED, f"{outcome.summary}；另有 {len(open_items)} 项未验", outcome.details,
                              outcome.compensation or "；".join(open_items))
        return outcome, None

    def execute(self) -> int:
        for folder in (self.work, *(self.work / "iso" / n for n in ("home", "tmp", "cache", "data"))):
            folder.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True)  # a folder of this run's own: nothing in it comes from an earlier run
        self.guard = Guard(self.source, self.data_dir, self.work)
        started, tripped = utc_now().astimezone(), None
        for number, (name, title) in enumerate(self.STAGES, 1):
            began, ran_on = time.monotonic(), None
            if not self.wanted(name):
                outcome = Outcome(SKIPPED, self.left_out(name))
            else:
                print(f"[{number:>2}] {title} …", flush=True)
                outcome, tripped = self.stage(name)
                ran_on = self.state.get("sha")
                self.record(name, outcome.status)
                print(f"     {outcome.status}: {outcome.summary}", flush=True)
            self.results.append({"number": number, "stage": name, "title": title, **outcome._asdict(), "sha": ran_on,
                                 "seconds": round(time.monotonic() - began, 1)})
            if tripped:
                break
        code = self.finish(started, tripped)
        if not self.args.keep:
            for leftover in (self.clone, self.work / "remotes", self.work / "iso",
                             *(self.logs / name for name in ("codex-isolated", "drill", "dist", "snapshot.index"))):
                shutil.rmtree(leftover, ignore_errors=True) if leftover.is_dir() else leftover.unlink(missing_ok=True)
        return code

    def finish(self, started: dt.datetime, tripped: str | None) -> int:
        result = {"version": self.args.version, "previous": self.args.previous, "state": self.state,
                  "started": started.isoformat(timespec="seconds"),
                  "finished": utc_now().astimezone().isoformat(timespec="seconds"),
                  "load": os.getloadavg(), "sandbox": self.sandbox, "guard": tripped or "真实目录没有变化",
                  "run": str(self.logs),
                  "stages": self.results}
        self.state["result"] = str(self.work / "result.json")
        self.save_state()
        text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        (self.work / "result.json").write_text(text, encoding="utf-8")
        lines = [f"# 发版预演 v{self.args.version}（上一版 {self.args.previous}）", "",
                 f"候选 {self.state.get('candidate')}，发版提交（副本内）{self.state.get('sha')}，"
                 f"树 {self.state.get('tree')}",
                 f"{result['started']} 到 {result['finished']}，负载 {result['load']}，内核沙箱"
                 f"{'开' if self.sandbox else '关'}，守卫：{result['guard']}", f"本次运行的日志与输出：{self.logs}", "",
                 "| # | 阶段 | 结果 | 摘要 |", "|---|---|---|---|"]
        lines += [f"| {r['number']} | {r['title']} | {r['status']} | {r['summary']} |" for r in self.results]
        for r in self.results:
            lines += ["", f"## {r['number']} {r['title']}：{r['status']}（{r['seconds']} 秒）"]
            lines += [f"- {d}" for d in r["details"]] + ([f"- 补偿：{r['compensation']}"] if r["compensation"] else [])
        (self.work / "result.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"结果 {self.work / 'result.md'}")
        if tripped:
            print(f"✗ 守卫：{tripped}")
            return 3
        return 1 if any(r["status"] == FAIL for r in self.results) else 0


def _json_text(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _json(path: Path):
    """A JSON file's content; None when missing or unreadable."""
    try:
        return _json_text(path.read_text(encoding="utf-8"))
    except OSError:
        return None


def arguments() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", required=True, help="the version being released, x.y.z")
    parser.add_argument("--previous", required=True, help="the previous release's tag")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--candidate", help="candidate commit (any revision of this repository)")
    source.add_argument("--worktree", type=Path, help="candidate worktree: HEAD plus uncommitted and untracked files")
    parser.add_argument("--title", default="", help="tag message draft: v<version> - <subtitle>")
    parser.add_argument("--message", type=Path, help="release commit message draft (the trial commit's message)")
    parser.add_argument("--words", type=Path, help="word list for the public surface scan (kept outside the repo)")
    stages = [name for name, _ in Rehearsal.STAGES]
    parser.add_argument("--only", nargs="*", default=[], choices=stages, help="run only these (the trial always runs)")
    parser.add_argument("--skip", nargs="*", default=[], choices=stages[1:], help="skip these stages")
    parser.add_argument("--workdir", type=Path, help="work folder (default .worktrees/release-<version>)")
    parser.add_argument("--keep", action="store_true", help="keep the clone, stand-ins and isolated folders")
    parser.add_argument("--data-dir", type=Path, help="data folder whose database the upgrade drill copies")
    parser.add_argument("--startup-limit", type=int, default=STARTUP_LIMIT, help="upgrade drill: seconds to healthy")
    parser.add_argument("--force-drill", action="store_true", help="run the upgrade drill whatever the facts say")
    parser.add_argument("--no-trial-commit", action="store_true", help="take the candidate as the release commit")
    parser.add_argument("--npm-audit", type=Path, help="this npm audit result instead of running npm audit")
    parser.add_argument("--dependabot", type=Path, help="these public alerts instead of reading them")
    parser.add_argument("--pip-audit", type=Path, help="this pip-audit JSON instead of running pip-audit")
    parser.add_argument("--judge", type=triage.judgment, action="append", default=[],
                        help="impact class of a build or dev alert, as for dependency_triage.py: GHSA-...=<class>")
    parser.add_argument("--origin-master", help="seed the private stand-in's master here instead of where it is")
    parser.add_argument("--public-master", help="seed the public stand-in's master here instead of where it is")
    parser.add_argument("--no-sandbox", action="store_true", help="macOS: run the commands without the kernel sandbox")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = arguments()
    args = parser.parse_args(argv)
    if not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        parser.error(f"not a version: {args.version}")
    return Rehearsal(args).execute()


if __name__ == "__main__":
    sys.exit(main())
