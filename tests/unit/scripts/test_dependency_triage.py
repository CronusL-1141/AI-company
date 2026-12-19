"""Dependency alerts sorted into buckets and steps (scripts/dependency_triage.py, release step "依赖分流")."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "dependency_triage.py"
_spec = importlib.util.spec_from_file_location("dependency_triage_under_test", SCRIPT)
triage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(triage)

LOCKFILE = {"packages": {
    "": {"name": "dashboard"},
    "node_modules/react": {"dependencies": {"shared": "^1"}},
    "node_modules/shared": {},
    "node_modules/vite": {"dev": True, "dependencies": {"rollup": "^4"},
                          "peerDependencies": {"terser": "^5", "postcss": "^8"},
                          "peerDependenciesMeta": {"terser": {"optional": True}}},
    "node_modules/rollup": {"dev": True, "optionalDependencies": {"@rollup/native": "^4"}},
    "node_modules/@rollup/native": {"dev": True, "optional": True},
    "node_modules/postcss": {"dev": True},
    "node_modules/terser": {"dev": True},
    "node_modules/eslint": {"dev": True, "dependencies": {"debug": "^4"}},
    "node_modules/eslint/node_modules/debug": {"dev": True},
}}
PYPROJECT = {
    "build-system": {"requires": ["hatchling>=1.32,<2"]},
    "project": {"dependencies": ["fastapi>=0.115", "typer[all]>=0.15", "Pydantic_Settings>=2"],
                "optional-dependencies": {"langgraph": ["langgraph>=0.3"], "dev": ["hatchling>=1.32,<2", "pytest"]}},
}


def _alert(package: str, severity: str = "high", *, ecosystem: str = "npm", malicious: bool = False,
           ghsa: str = "GHSA-aaaa-bbbb-cccc") -> triage.Alert:
    return triage.Alert(ghsa, ecosystem, package, severity, "summary", malicious)


# ── the bucket lists follow the manifests ──────────────────────────────


def test_the_build_chain_and_dev_tools_split_the_dashboards_dev_dependencies():
    """Adding or removing a dev dependency, or changing the build command, means deciding its
    bucket in the script in the same change (release step "依赖分流")."""
    package = json.loads((ROOT / "dashboard" / "package.json").read_text(encoding="utf-8"))
    assert package["scripts"]["build"] == triage.BUILD_COMMAND
    assert set(triage.BUILD_CHAIN).isdisjoint(triage.DEV_TOOLS)
    assert set(package["devDependencies"]) == set(triage.BUILD_CHAIN) | set(triage.DEV_TOOLS)


def test_npm_buckets_follow_the_lockfile_and_the_build_chain():
    buckets = triage.Buckets(LOCKFILE, {})
    assert {name: buckets.of("npm", name) for name in
            ("react", "shared", "vite", "rollup", "@rollup/native", "postcss", "terser", "eslint", "debug")} == {
        "react": "runtime", "shared": "runtime", "vite": "build", "rollup": "build", "@rollup/native": "build",
        "postcss": "build", "terser": "dev", "eslint": "dev", "debug": "dev"}
    assert buckets.of("npm", "not-in-the-lockfile") == "runtime"


def test_pip_buckets_follow_pyproject():
    buckets = triage.Buckets({}, PYPROJECT)
    assert [buckets.of("pip", name) for name in ("FastAPI", "typer", "pydantic-settings", "langgraph",
                                                  "hatchling", "pytest", "unlisted")] == [
        "runtime", "runtime", "runtime", "runtime", "build", "dev", "runtime"]


def test_the_real_manifests_put_the_build_chain_and_the_bundle_where_they_belong():
    buckets = triage.Buckets(json.loads((ROOT / "dashboard" / "package-lock.json").read_text(encoding="utf-8")),
                             tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8")))
    assert [buckets.of("npm", name) for name in ("react", "vite", "esbuild", "eslint")] == [
        "runtime", "build", "build", "dev"]
    assert [buckets.of("pip", name) for name in ("fastapi", "hatchling", "ruff")] == ["runtime", "build", "dev"]


# ── steps 2 to 4 ───────────────────────────────────────────────────────


@pytest.mark.parametrize(("alert", "bucket", "judgment", "holds", "step"), [
    (_alert("eslint", "low", malicious=True), "dev", "other", True, "2"),
    (_alert("react", "high"), "runtime", None, True, "3"),
    (_alert("react", "critical"), "runtime", "other", True, "3"),
    (_alert("react", "moderate"), "runtime", None, False, "3"),
    (_alert("vite", "high"), "build", None, True, "4"),
    (_alert("vite", "high"), "build", "build", True, "4"),
    (_alert("vite", "moderate"), "build", "build", False, "4"),
    (_alert("vite", "critical"), "build", "devserver", False, "4"),
    (_alert("eslint", "high"), "dev", "other", False, "4"),
    (_alert("eslint", "moderate"), "dev", None, False, "4"),
], ids=["malicious", "runtime-high", "runtime-judgment-ignored", "runtime-moderate", "build-unjudged",
        "build-impact", "build-impact-moderate", "devserver", "other", "dev-moderate-unjudged"])
def test_each_alert_gets_the_step_that_rules_it(alert, bucket, judgment, holds, step):
    decided = triage.verdict(alert, bucket, judgment)
    assert (decided.holds, decided.step) == (holds, step)


def test_a_devserver_alert_is_upgraded_today():
    assert "today" in triage.verdict(_alert("vite", "critical"), "build", "devserver").action


# ── reading the two sources ────────────────────────────────────────────


def _dependabot(number: int, package: str, severity: str, *, state: str = "open", ecosystem: str = "npm",
                classification: str = "general", cwes: tuple[str, ...] = ()) -> dict:
    return {"number": number, "state": state,
            "dependency": {"package": {"ecosystem": ecosystem, "name": package}, "scope": "runtime"},
            "security_advisory": {"ghsa_id": f"GHSA-{number:04d}-bbbb-cccc", "summary": f"{package} issue",
                                  "severity": severity, "classification": classification,
                                  "cwes": [{"cwe_id": cwe} for cwe in cwes]},
            "security_vulnerability": {"severity": severity}}


def test_dependabot_pages_back_to_back_are_read_and_closed_alerts_dropped():
    pages = json.dumps([_dependabot(1, "react", "high"), _dependabot(2, "vite", "low", state="fixed")]) + "\n" + \
        json.dumps([_dependabot(3, "Pytest", "medium", ecosystem="pip", classification="malware"),
                    _dependabot(4, "eslint", "low", cwes=("CWE-506",))])
    alerts = triage.from_dependabot(pages)
    assert [(a.ghsa, a.ecosystem, a.package, a.severity, a.malicious) for a in alerts] == [
        ("GHSA-0001-bbbb-cccc", "npm", "react", "high", False),
        ("GHSA-0003-bbbb-cccc", "pip", "Pytest", "medium", True),
        ("GHSA-0004-bbbb-cccc", "npm", "eslint", "low", True)]


@pytest.mark.parametrize("text", ["", "  \n"], ids=["empty", "blank"])
def test_an_alert_file_without_a_document_is_bad_input_not_zero_alerts(tmp_path, text):
    """What a failed ``gh api`` leaves behind (release review of e48174ca): read as no alerts, it passed."""
    with pytest.raises(triage.InputError):
        triage.from_dependabot(text)
    alerts = tmp_path / "dependabot.json"
    alerts.write_text(text, encoding="utf-8")
    assert triage.main(["dependency_triage.py", "--dependabot", str(alerts)]) == 2


def test_npm_audit_takes_the_advisories_not_the_pointers():
    report = {"auditReportVersion": 2, "vulnerabilities": {
        "vite": {"name": "vite", "severity": "high", "via": [
            {"source": 1, "name": "vite", "title": "Dev server reads any file", "severity": "high",
             "url": "https://github.com/advisories/GHSA-1111-2222-3333", "cwe": ["CWE-22"]},
            "rollup"]},
        "rollup": {"name": "rollup", "severity": "moderate", "via": [
            {"source": 2, "name": "rollup", "title": "Malware in rollup", "severity": "moderate",
             "url": "https://github.com/advisories/GHSA-4444-5555-6666", "cwe": []}]}}}
    alerts = triage.from_npm_audit(json.dumps(report))
    assert [(a.ghsa, a.package, a.severity, a.malicious) for a in alerts] == [
        ("GHSA-1111-2222-3333", "vite", "high", False), ("GHSA-4444-5555-6666", "rollup", "moderate", True)]
    with pytest.raises(triage.InputError):
        triage.from_npm_audit(json.dumps({"auditReportVersion": 1}))


def test_the_same_advisory_from_both_sources_is_one_alert_at_the_higher_severity():
    merged = triage.merge([_alert("vite", "moderate"), _alert("vite", "high", malicious=False),
                           _alert("vite", "low", malicious=True), _alert("vite", "low", ghsa="GHSA-zzzz-zzzz-zzzz")])
    assert sorted((a.ghsa, a.severity, a.malicious) for a in merged) == [
        ("GHSA-aaaa-bbbb-cccc", "high", True), ("GHSA-zzzz-zzzz-zzzz", "low", False)]


# ── the command ────────────────────────────────────────────────────────


def _run(tmp_path: Path, alerts: list[dict], *args: str) -> subprocess.CompletedProcess[str]:
    source = tmp_path / "dependabot.json"
    source.write_text(json.dumps(alerts), encoding="utf-8")
    return subprocess.run([sys.executable, str(SCRIPT), "--dependabot", str(source), *args],
                          capture_output=True, text=True, encoding="utf-8")


def test_an_unjudged_serious_dev_alert_holds_until_judged(tmp_path: Path):
    alerts = [_dependabot(7, "eslint", "high"), _dependabot(8, "react", "moderate")]
    held = _run(tmp_path, alerts)
    assert held.returncode == 1, held.stdout + held.stderr
    assert "HOLDS step 4 GHSA-0007-bbbb-cccc npm:eslint high" in held.stdout
    assert "[runtime]\n  ok    step 3 GHSA-0008-bbbb-cccc npm:react moderate" in held.stdout
    judged = _run(tmp_path, alerts, "--judge", "GHSA-0007-bbbb-cccc=other", "--judge", "GHSA-9999-bbbb-cccc=other")
    assert judged.returncode == 0, judged.stdout + judged.stderr
    assert "npm:eslint high judged other" in judged.stdout
    assert "judgments for no current alert (typo?): GHSA-9999-bbbb-cccc" in judged.stdout
    assert judged.stdout.rstrip().endswith("verdict: nothing holds the release")


@pytest.mark.parametrize("args", [(), ("--judge", "GHSA-0007-bbbb-cccc=maybe")], ids=["no-input", "bad-judgment"])
def test_bad_input_is_exit_status_2(tmp_path: Path, args):
    if args:
        result = _run(tmp_path, [], *args)
    else:
        result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 2


def test_an_unreadable_source_is_exit_status_2(tmp_path: Path):
    (tmp_path / "audit.json").write_text("not json", encoding="utf-8")
    result = subprocess.run([sys.executable, str(SCRIPT), "--npm-audit", str(tmp_path / "audit.json")],
                            capture_output=True, text=True)
    assert result.returncode == 2 and "cannot read the input" in result.stderr
