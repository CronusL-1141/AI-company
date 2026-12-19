"""Every reference to the release checklist from outside it names one of its headings, never a number.

The checklist (.claude/skills/os-release/) numbers its steps only to show their order. Scripts,
workflows, documents and tests cite a step by name: 发版清单「名字」 in Chinese, release step "name"
in English. Before the checklist was restructured (task e48174ca) about thirty places cited steps
by number (第 7b 步, step 10): a step inserted midway could only be called 1b, 6b or 7b, and every
renumbering left references pointing at the wrong step. These tests fail on a name the checklist
does not have, and on any reference by number left anywhere.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECKLIST = ROOT / ".claude" / "skills" / "os-release"
FILES = ("SKILL.md", "judgments.md", "conditional.md", "failures.md", "rationale.md")
# Not instructions: the released history, the design that analyses the old numbered checklist,
# frozen fixtures, the generated Dashboard bundles, and the checklist itself (its own pointers
# are pinned by test_os_release_skill.py).
EXEMPT = ("CHANGELOG.md", "CHANGELOG.zh-CN.md", "docs/release-process-design.md", "tests/fixtures/",
          "plugin/dashboard-dist/", ".claude/skills/os-release/", "tests/unit/test_release_step_names.py")
SUFFIXES = {".py", ".sh", ".yml", ".yaml", ".md", ".json", ".lock", ".toml", ".txt"}
BY_NAME = (
    re.compile(r"发版清单(?:（`?/?os-release`?）)?「([^」]+)」"),
    re.compile(r'(?:release|checklist\'s) step \\?["\']([^"\'\\]+)\\?["\']'),
)
BY_NUMBER = (
    re.compile(r"(?:发版|清单)[^。\n]{0,20}?第 ?\d+[a-z]? ?步"),
    re.compile(r"(?:release|checklist's) step \d", re.I),
    re.compile(r"step \d+[a-z]? of the release checklist", re.I),
    re.compile(r"release checklist[^.\n]{0,40}\bsteps? \d", re.I),
)
# Files whose only subject is the release, where a bare step number can only mean the checklist's.
RELEASE_ONLY = re.compile(r"(?:^|/)(?:test_)?released?_[^/]*$|^\.github/workflows/release\.yml$")
BARE_NUMBER = re.compile(r"第 ?\d+[a-z]? ?步|\bsteps? \d+[a-z]?\b", re.I)


def _headings() -> set[str]:
    """Every heading of the checklist's five files, a step's number dropped."""
    names = set()
    for name in FILES:
        for line in (CHECKLIST / name).read_text(encoding="utf-8").splitlines():
            if re.match(r"#{1,4} ", line):
                names.add(re.sub(r"^#+ (?:\d+ )?", "", line).strip())
    return names


def _files() -> list[str]:
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return sorted({path for path in listed.split("\0") if path and Path(path).suffix in SUFFIXES
                   and not path.startswith(EXEMPT) and (ROOT / path).is_file()})


def _matches(patterns: tuple[re.Pattern, ...], only: re.Pattern | None = None) -> list[tuple[str, int, str]]:
    found = []
    for path in _files():
        if only and not only.search(path):
            continue
        for number, line in enumerate((ROOT / path).read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            for pattern in patterns:
                found += [(path, number, match.group(match.lastindex or 0)) for match in pattern.finditer(line)]
    return found


def test_every_step_name_cited_outside_the_checklist_is_one_of_its_headings():
    headings = _headings()
    assert [hit for hit in _matches(BY_NAME) if hit[2] not in headings] == []


def test_no_reference_to_the_checklist_uses_a_step_number():
    assert _matches(BY_NUMBER) == []


def test_files_about_the_release_name_no_step_by_its_number_even_without_naming_the_checklist():
    assert _matches((BARE_NUMBER,), RELEASE_ONLY) == []


def test_the_patterns_find_the_references_they_are_meant_to_check():
    """A pattern that matches nothing would pass both tests above: the known citations are found,
    and every old numbered form would be caught."""
    cited = {(path, name) for path, _, name in _matches(BY_NAME)}
    assert {
        ("scripts/release_notes.py", "Release 条目"),
        ("scripts/dependency_triage.py", "依赖分流"),
        ("scripts/release_evidence.py", "证据复用"),
        ("scripts/release_reconcile.py", "负载敏感作业"),
        (".github/workflows/release.yml", "Release 条目"),
        ("docs/finding-triage-standard.md", "收尾对账"),
        ("plugin/harness/codex/hook-trust.baseline.lock", "发版后登记"),
    } <= cited
    for old in ("分桶见发版清单第 1b 步", "发版对账（第 12 步）", "发版第 5 步扫的",
                "修正见发版清单（os-release）第 10 步",
                "(release step 7b)", "os-release step 10", "Step 10 of the release checklist (os-release)",
                "the release checklist runs at step 10", "see step 6b of the release checklist"):
        assert any(pattern.search(old) for pattern in BY_NUMBER), old
    assert BARE_NUMBER.search("所以第 8 步打完 tag、第 9 步推送之前")
    assert {"scripts/release_notes.py", "scripts/released_generations.json", ".github/workflows/release.yml",
            "tests/unit/scripts/test_release_notes.py"} <= {path for path in _files() if RELEASE_ONLY.search(path)}
