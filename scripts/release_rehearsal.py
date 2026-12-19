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

Every stage ends pass, fail or unverified (with why and what covers it later); a stage that
does not apply is skipped, with why. The results go to ``result.json`` and ``result.md``,
the release's fixed values to ``state.json`` (read by scripts/release_commands.py); the
clone, stand-ins and isolated folders are removed at the end unless ``--keep``. Judging
the results (CHANGELOG, upgrade notes, scan hits, failures) is the rehearsal agent's work;
this script decides nothing it can only guess.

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


def git(cwd: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8",
                            errors="replace", check=False)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


def git_ok(cwd: Path, *args: str) -> bool:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=False).returncode == 0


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
        self.main_checkout = Path(git(self.source, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
        self.work = (args.workdir or ROOT / ".worktrees" / f"release-{args.version}").resolve()
        self.clone, self.logs = self.work / "clone", self.work / "logs"
        self.state_path = self.work / "state.json"
        self.state: dict = {"version": args.version, "previous": args.previous, "title": args.title}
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
        """One command, logged to logs/<name>.log, sandboxed on macOS unless it sandboxes itself, then guarded."""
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

    def save_state(self) -> None:
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def facts(self) -> dict:
        """The upgrade fact table, previous release against the trial commit (computed once)."""
        if self._facts is None:
            out = self.logs / "facts.json"
            found = self.script("facts", "release_facts.py", self.args.previous, self.state["sha"], "--repo",
                                str(self.clone), "--json", str(out))
            if found.returncode != 0:
                raise RuntimeError("升级事实表没生成：" + " ".join(tail(said(found), 3)))
            self._facts = json.loads(out.read_text(encoding="utf-8"))
        return self._facts

    # ------------------------------------------------------------ 1 trial release commit

    def stage_trial(self) -> Outcome:
        shutil.rmtree(self.clone, ignore_errors=True)
        git(self.work, "clone", "--quiet", "--no-checkout", str(self.source), str(self.clone))
        git(self.clone, "remote", "remove", "origin")
        base = git(self.source, "rev-parse", f"{self.args.candidate or 'HEAD'}^{{commit}}")
        git(self.clone, "fetch", "-q", str(self.source), base)
        git(self.clone, "checkout", "-q", "-B", "master", base)
        details = []
        if self.args.worktree:
            self.mirror_worktree()
            details.append(f"候选是工作树 {self.source} 的快照（含未提交与未跟踪文件），底座 {base}")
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
        git(self.clone, "add", "-A")
        if git_ok(self.clone, "diff", "--cached", "--quiet"):
            details.append("候选已是发版形态：没有试发版提交，候选本身即发版提交")
        else:
            message = self.args.message.read_text(encoding="utf-8") if self.args.message else \
                f"release: v{self.args.version} (rehearsal trial commit)\n"
            subprocess.run(["git", "-C", str(self.clone), "commit", "-q", "-F", "-"], input=message, text=True,
                           check=True, capture_output=True)
            details.append("试发版提交的说明取" + (f"草稿 {self.args.message}" if self.args.message else "占位文字"))
        self.state["sha"] = git(self.clone, "rev-parse", "HEAD")
        self.state["tree"] = git(self.clone, "rev-parse", "HEAD^{tree}")
        self.save_state()
        details.append(f"发版提交（副本内）{self.state['sha']}，树 {self.state['tree']}")
        return Outcome(PASS, "副本与试发版提交就绪", details)

    def mirror_worktree(self) -> None:
        """Make the clone's files the worktree's: changed, added and untracked files (links stay links), deletions."""
        listed = git(self.source, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        present = "\0".join(name for name in listed.split("\0") if name and (self.source / name).exists())
        packed = subprocess.run(["tar", "-C", str(self.source), "--null", "-T", "-", "-cf", "-"],
                                input=present.encode(), capture_output=True, check=True)
        subprocess.run(["tar", "-C", str(self.clone), "-xf", "-"], input=packed.stdout, capture_output=True, check=True)
        for name in filter(None, git(self.source, "ls-files", "-z", "--deleted").split("\0")):
            (self.clone / name).unlink(missing_ok=True)

    def link_node_modules(self) -> None:
        """The dashboard's installed packages, copied on write from the source (npm ci when the lock differs)."""
        candidates = (self.source / "dashboard" / "node_modules", self.main_checkout / "dashboard" / "node_modules")
        installed = next((p.resolve() for p in candidates if p.is_dir()), None)
        target = self.clone / "dashboard" / "node_modules"
        lock = self.clone / "dashboard" / "package-lock.json"
        if installed and (installed.parent / "package-lock.json").read_bytes() == lock.read_bytes():
            subprocess.run(["cp", "-cR" if sys.platform == "darwin" else "-R", str(installed), str(target)],
                           check=True)
        elif self.run("npm-ci", ["npm", "--prefix", str(self.clone / "dashboard"), "ci"]).returncode != 0:
            raise RuntimeError("npm ci 失败，前端依赖没装上（见 logs/npm-ci.log）")

    # ------------------------------------------------------------ 2 preflight and build

    def stage_preflight(self) -> Outcome:
        dist = self.work / "dist"
        shutil.rmtree(dist, ignore_errors=True)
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
                            str(self.work / "codex-isolated"))
        failed, details = checklist({"新装、从上一版更新、回退再更新": check,
                                     "Codex 装进隔离目录、核对预览、更新、对账": codex}, 12)
        if failed:
            return Outcome(FAIL, "生命周期或 Codex 装机面有失败", details)
        if codex.returncode == 2:
            return Outcome(UNVERIFIED, "生命周期通过，Codex 装机面未验（本机没有 Codex）", details,
                           "装了 Codex 的机器上重跑本阶段")
        return Outcome(PASS, "生命周期与 Codex 隔离对账通过", details)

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
                            str(self.work / "drill"), "--limit", str(self.args.startup_limit), *expect,
                            sandboxed=False, timeout=self.args.startup_limit + 600)
        log = self.work / "drill" / "api.log"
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
                str(self.work / "notes.md")),
            "MCP 启动方式、旧版本号、frontmatter（I46）": self.script("docs-surfaces", "check_release_surfaces.py")})
        return Outcome(FAIL if failed else PASS, f"{len(failed)} 项文档结构检查失败" if failed else "文档结构一致",
                       details)

    # ------------------------------------------------------------ 8 dependencies

    def stage_dependencies(self) -> Outcome:
        missing, inputs = [], []
        npm = self.args.npm_audit or self.logs / "npm-audit.json"
        if not self.args.npm_audit:
            audit = self.run("npm-audit", ["npm", "--prefix", "dashboard", "audit", "--json"])
            npm.write_text(audit.stdout, encoding="utf-8")
        if _json(npm, "auditReportVersion") is None:
            missing.append("npm audit 没有结果：" + " ".join(tail(npm.read_text(encoding="utf-8"), 2))[:200])
        else:
            inputs += ["--npm-audit", str(npm)]
        bot = self.args.dependabot or self.logs / "dependabot.json"
        if not self.args.dependabot:
            slug = self.public_slug()
            alerts = self.run("dependabot", ["gh", "api", "--paginate", f"repos/{slug}/dependabot/alerts?state=open"],
                              env=dict(os.environ), sandboxed=False, timeout=120) if slug else None
            bot.write_text(alerts.stdout if alerts and alerts.returncode == 0 else "", encoding="utf-8")
        if _json(bot) is None:
            missing.append("公开仓的依赖告警读不到")
        else:
            inputs += ["--dependabot", str(bot)]
        python_status, python_lines = self.python_audit()
        details = python_lines + missing
        holding = False
        if inputs:
            triage = self.script("triage", "dependency_triage.py", *inputs, sandboxed=False)
            details = tail(said(triage), 20) + details
            holding = triage.returncode != 0
        if holding or python_status == FAIL:
            return Outcome(FAIL, "有挡发版的依赖告警", details)
        if missing or python_status == UNVERIFIED:
            return Outcome(UNVERIFIED, "依赖告警的来源没取全", details,
                           "按 logs 下 npm-audit、dependabot、pip-audit 三份日志查明原因（断网就联网）后重跑本阶段，"
                           "或用 --npm-audit、--dependabot、--pip-audit 交入结果文件")
        return Outcome(PASS, "依赖分流没有挡发版项", details)

    def python_audit(self) -> tuple[str, list[str]]:
        """The candidate's Python runtime dependencies through pip-audit (it gives no severity: any hit holds)."""
        if self.args.pip_audit:
            report = _json(self.args.pip_audit)
        else:
            project = tomllib.loads((self.clone / "pyproject.toml").read_text(encoding="utf-8"))["project"]
            specs = project["dependencies"]
            requirements = self.work / "requirements.txt"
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
                          git(self.source, "remote", "get-url", "public", check=False))
        return match.group(1) if match else None

    # ------------------------------------------------------------ 9 public surface

    def stage_public_scan(self) -> Outcome:
        if not self.args.words or not self.args.words.is_file():
            return Outcome(FAIL, "没给词表（--words）：公开面扫描不能当作零命中")
        title = self.work / "tag-message.txt"
        title.write_text(f"{self.args.title}\n", encoding="utf-8")
        out = self.logs / "scan.json"
        argv = ["--words", str(self.args.words), "--base", self.args.previous, "--head", self.state["sha"],
                "--repo", str(self.clone), "--private-docs-from", str(self.main_checkout), "--tag-message", str(title),
                "--json", str(out)]
        argv += ["--worktree", str(self.source)] if self.args.worktree else []
        argv += ["--message", str(self.args.message)] if self.args.message else []
        scan = self.script("scan", "release_scan.py", *argv, sandboxed=False)
        if scan.returncode not in (0, 1) or not out.is_file():
            return Outcome(FAIL, "公开面扫描没跑完", tail(said(scan)))
        found = json.loads(out.read_text(encoding="utf-8"))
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
        details, failed = list(notes), False
        guessed = any(note.startswith("?") for note in notes)
        tag = self.run("tag", ["bash", "--noprofile", "--norc", "-c", self.commands("tag")])
        ref = f"refs/tags/v{self.args.version}"
        made = git(self.clone, "rev-parse", "-q", "--verify", ref, check=False)
        if tag.returncode != 0 or not made:
            return Outcome(FAIL, "生成的打 tag 命令失败", details + tail(said(tag), 8))
        kind, peeled = git(self.clone, "cat-file", "-t", made), git(self.clone, "rev-parse", f"{ref}^{{commit}}")
        if kind != "tag" or peeled != self.state["sha"]:
            return Outcome(FAIL, f"tag 不合格：类型 {kind}（应为 annotated），指向 {peeled[:12]}", details)
        self.state["tag_object"] = made
        self.save_state()
        title = self.script("title", "release_notes.py", self.args.version, "--title-from-tag", *self.repo_arg(),
                            "--out", str(self.work / "notes.md"))
        details.append(("✓" if title.returncode == 0 else "✗") + " tag 说明按 Release 工作流的规则校验")
        details += [f"  {line}" for line in tail(said(title), 6)] if title.returncode else []
        failed |= title.returncode != 0
        public = seeds.get("public", {}).get("refs/heads/master")
        if public and not git_ok(self.clone, "merge-base", "--is-ancestor", public, self.state["sha"]):
            details.append(f"✗ 公开仓 master {public[:12]} 不是发版提交的祖先：推送不能快进")
            failed = True
        for shell in (["zsh", "-f", "-c"], ["bash", "--noprofile", "--norc", "-c"]):
            if shutil.which(shell[0]) is None:
                details.append(f"? 本机没有 {shell[0]}：这一种 shell 未验")
                continue
            ok, why = self.push_with(shell, seeds)
            mark, note = ("✓", "") if ok else ("✗", f"：{why}")
            details.append(f"{mark} {shell[0]} 下执行生成的推送命令并核对两个替身远端{note}")
            failed |= not ok
        if failed:
            return Outcome(FAIL, "替身发版有失败项", details)
        if guessed:
            return Outcome(UNVERIFIED, "命令都通过，但替身远端没能按真实远端播种，能否快进没核实", details,
                           "联网后重跑本阶段")
        return Outcome(PASS, "annotated tag、标题校验与两种 shell 下的推送都通过", details)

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
                listed = subprocess.run(["git", "-C", str(self.source), "ls-remote", remote, "refs/heads/master",
                                         "refs/tags/v*"], capture_output=True, text=True, check=False, timeout=60)
                refs = {ref: sha for sha, ref in (line.split("\t") for line in listed.stdout.splitlines()
                                                  if "\t" in line) if not ref.endswith("^{}")}
                if listed.returncode != 0:
                    local = git(self.source, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/master",
                                check=False)
                    refs = {"refs/heads/master": local} if local else {}
                    notes.append(f"? 读不到 {remote}（{listed.stderr.strip()[:80]}），按本地跟踪引用播种")
                override = getattr(self.args, f"{remote}_master")
                if override:
                    refs["refs/heads/master"] = git(self.source, "rev-parse", f"{override}^{{commit}}")
                    notes.append(f"{remote} 的 master 按 --{remote}-master 播种为 {override}")
                seeds[remote] = refs
            self._seeds = seeds, notes or ["替身远端按真实远端当前指向播种（各读一次 ls-remote）"]
        return self._seeds

    def push_with(self, shell: list[str], seeds: dict[str, dict[str, str]]) -> tuple[bool, str]:
        """Fresh stand-ins, the generated push commands in ``shell``, then the generated remote check."""
        git(self.clone, "fetch", "-q", str(self.source), "+refs/remotes/*:refs/seed/*", "+refs/tags/*:refs/seed-tags/*")
        for remote, refs in seeds.items():
            bare = self.work / "remotes" / f"{remote}.git"
            shutil.rmtree(bare, ignore_errors=True)
            git(self.work, "init", "-q", "--bare", str(bare))
            git(bare, "config", "receive.denyNonFastForwards", "true")
            git(bare, "config", "receive.denyDeletes", "true")
            absent = [f"{ref} {sha[:12]}" for ref, sha in refs.items() if not git_ok(self.clone, "cat-file", "-e", sha)]
            if absent:
                return False, f"真实远端 {remote} 指向本地没有的对象（先 git fetch {remote}）：{absent[:3]}"
            if refs:
                git(self.clone, "push", "-q", str(bare), *[f"{sha}:{ref}" for ref, sha in refs.items()])
            git(self.clone, "remote", "remove", remote, check=False)
            git(self.clone, "remote", "add", remote, str(bare))
        pushed = self.run(f"push-{shell[0]}", [*shell, self.commands("push")])
        if pushed.returncode != 0:
            return False, " ".join(tail(said(pushed), 2)) or f"退出码 {pushed.returncode}"
        verified = self.script(f"verify-{shell[0]}", "release_commands.py", str(self.state_path), "--verify", "--repo",
                               str(self.clone))
        return verified.returncode == 0, " ".join(tail(said(verified), 2))

    # ------------------------------------------------------------ 11 other systems

    def stage_other_systems(self) -> Outcome:
        details = [f"Windows：本机跑不了，未验；补偿：{LATER}"]
        docker = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True,
                                check=False, timeout=30) if shutil.which("docker") else None
        if docker is None or docker.returncode != 0:
            details.insert(0, f"PEP 668（带外部管理标记的 Python）：没有在跑的容器环境，未验；补偿：{LATER}")
            return Outcome(UNVERIFIED, "别的系统都未验", details, LATER)
        pep = self.script("pep668", "check_pep668_lifecycle.py", "--old", self.args.previous, sandboxed=False,
                          env=dict(os.environ, TMPDIR=str(self.work / "iso" / "tmp")))
        details.insert(0, "PEP 668（容器里的生命周期）：" + ("通过" if pep.returncode == 0 else "失败"))
        if pep.returncode != 0:
            return Outcome(FAIL, "PEP 668 生命周期失败", details + tail(said(pep), 10))
        return Outcome(UNVERIFIED, "PEP 668 通过，Windows 未验", details, LATER)

    # ------------------------------------------------------------ 12 external state, read only

    def stage_external_state(self) -> Outcome:
        details, unread = [], []
        slug = self.public_slug()
        listed = self.run("desktop-variable", ["gh", "api", "--paginate", f"repos/{slug}/actions/variables"],
                          env=dict(os.environ), sandboxed=False, timeout=60) if slug else None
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
        report = _json(prices) if stale.returncode in (0, 1) else None
        if isinstance(report, dict):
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
            branches = subprocess.run(["git", "-C", str(self.source), "ls-remote", remote, "refs/heads/ci/*"],
                                      capture_output=True, text=True, check=False, timeout=60)
            if branches.returncode == 0:
                left = [line.split("\t")[1] for line in branches.stdout.splitlines() if "\t" in line]
                details.append(f"{remote} 上残留的 ci/* 分支：{', '.join(left) or '无'}")
            else:
                unread.append(f"? {remote} 的 ci/* 分支读不到")
        if unread:
            return Outcome(UNVERIFIED, "部分外部状态读不到", details + unread, "联网后重跑本阶段")
        return Outcome(PASS, "外部状态已读", details)

    # ------------------------------------------------------------ the run

    def wanted(self, name: str) -> bool:
        return name == "trial" or ((not self.args.only or name in self.args.only) and name not in self.args.skip)

    def stage(self, name: str) -> tuple[Outcome, str | None]:
        """One stage's outcome, and what the guard said when it stopped the rehearsal."""
        if name != "trial" and not self.state.get("sha"):
            return Outcome(UNVERIFIED, "试发版提交没做成，依赖它的阶段没跑", [], "修好第 1 阶段后重跑"), None
        try:
            return getattr(self, f"stage_{name}")(), None
        except GuardTripped as exc:
            return Outcome(FAIL, "守卫停下了整次预演", str(exc).splitlines()), str(exc)
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            return Outcome(FAIL, f"阶段崩溃：{type(exc).__name__}: {str(exc)[:300]}"), None

    def execute(self) -> int:
        for folder in (self.work, self.logs, *(self.work / "iso" / n for n in ("home", "tmp", "cache", "data"))):
            folder.mkdir(parents=True, exist_ok=True)
        self.guard = Guard(self.source, self.data_dir, self.work)
        started, tripped = utc_now().astimezone(), None
        for number, (name, title) in enumerate(self.STAGES, 1):
            began = time.monotonic()
            if not self.wanted(name):
                outcome = Outcome(SKIPPED, "按 --only/--skip 没跑")
            else:
                print(f"[{number:>2}] {title} …", flush=True)
                outcome, tripped = self.stage(name)
                print(f"     {outcome.status}: {outcome.summary}", flush=True)
            self.results.append({"number": number, "stage": name, "title": title, **outcome._asdict(),
                                 "seconds": round(time.monotonic() - began, 1)})
            if tripped:
                break
        code = self.finish(started, tripped)
        if not self.args.keep:
            for leftover in ("clone", "remotes", "iso", "codex-isolated", "drill", "dist"):
                shutil.rmtree(self.work / leftover, ignore_errors=True)
        return code

    def finish(self, started: dt.datetime, tripped: str | None) -> int:
        result = {"version": self.args.version, "previous": self.args.previous, "state": self.state,
                  "started": started.isoformat(timespec="seconds"),
                  "finished": utc_now().astimezone().isoformat(timespec="seconds"),
                  "load": os.getloadavg(), "sandbox": self.sandbox, "guard": tripped or "真实目录没有变化",
                  "stages": self.results}
        self.state["result"] = str(self.work / "result.json")
        self.save_state()
        text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        (self.work / "result.json").write_text(text, encoding="utf-8")
        lines = [f"# 发版预演 v{self.args.version}（上一版 {self.args.previous}）", "",
                 f"候选 {self.state.get('candidate')}，发版提交（副本内）{self.state.get('sha')}，"
                 f"树 {self.state.get('tree')}",
                 f"{result['started']} 到 {result['finished']}，负载 {result['load']}，内核沙箱"
                 f"{'开' if self.sandbox else '关'}，守卫：{result['guard']}", "",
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


def _json(path: Path, key: str | None = None):
    """A JSON file's content (or one key of it); None when missing, unreadable, or without the key."""
    try:
        data = _json_text(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    return data.get(key) if key and isinstance(data, dict) else data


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
