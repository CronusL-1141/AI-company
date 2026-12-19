"""Which dependency alerts hold the release, and what to do with each (release step "依赖分流").

Four steps (maintainer's governance ruling of 12-08, item 18):
1. Each alert's package goes into one bucket:
   - runtime: shipped or run on users' machines (the Python dependencies, the dashboard's
     ``dependencies`` and everything they pull in, which is bundled into plugin/dashboard-dist);
   - build: run by the release build (BUILD_CHAIN below and what it pulls in; the Python
     build backend);
   - dev: every other development dependency (linters, type declarations, test tools).
   A package found in no manifest counts as runtime.
2. A malicious package or a compromised version, in any bucket: handle it now and ask the
   user for an urgent ruling. Holds the release.
3. runtime, high or critical: holds the release until fixed or shown unreachable; one
   exploited in the wild needs a patch release now.
4. build and dev, by impact class, given with --judge after reading the advisory:
   - build: runs code at build time, or alters or injects into build output: as step 3;
   - devserver: a local listening service (a dev server) exposes files or runs code on the
     development machine: does not hold the release, upgrade or stop the service today;
   - other: does not hold the release, remove if unused, upgrade with a regular release.
   An unjudged high or critical alert holds the release until judged.
The number of alerts is not a measure of anything: the output lists them by bucket.

Change BUILD_CHAIN and DEV_TOOLS with the dashboard's build command or dev dependencies
(tests/unit/scripts/test_dependency_triage.py fails until they match).

Usage (in the repository):
    npm --prefix dashboard audit --json > npm-audit.json
    gh api --paginate "repos/<owner>/<name>/dependabot/alerts?state=open" > dependabot.json
    python3 scripts/dependency_triage.py --npm-audit npm-audit.json --dependabot dependabot.json \\
        [--judge GHSA-xxxx-xxxx-xxxx=build|devserver|other ...]
Exit status: 0 nothing holds the release; 1 something does; 2 bad input.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
BUILD_COMMAND = "tsc -b && vite build"  # dashboard/package.json "build"
BUILD_CHAIN = ("typescript", "vite", "@vitejs/plugin-react", "@tailwindcss/vite", "tailwindcss")
DEV_TOOLS = ("@eslint/js", "eslint", "eslint-plugin-react-hooks", "eslint-plugin-react-refresh",
             "typescript-eslint", "globals", "@types/node", "@types/react", "@types/react-dom")
SEVERITY = {"low": 0, "moderate": 1, "medium": 1, "high": 2, "critical": 3}
CLASSES = ("build", "devserver", "other")
MALICIOUS = re.compile(r"\bmalware\b|\bmalicious\b|\bcompromised\b|\bbackdoor", re.I)
GHSA = re.compile(r"GHSA(?:-[0-9a-z]{4}){3}")


class Alert(NamedTuple):
    ghsa: str
    ecosystem: str  # npm / pip
    package: str
    severity: str
    summary: str
    malicious: bool


class Verdict(NamedTuple):
    holds: bool
    step: str
    action: str


class InputError(Exception):
    pass


# What reading an alert file can raise: the file is not what the parsers take (unreadable, not JSON, another shape).
INPUT_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, InputError)


def _pep503(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_name(requirement: str) -> str:
    return _pep503(re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement).group(1))


def runtime_requirements(pyproject: dict) -> list[str]:
    """The Python requirements a user's install can run: the dependencies and every optional
    extra but ``dev`` (an extra is installable on users' machines)."""
    project = pyproject.get("project", {})
    extras = project.get("optional-dependencies", {})
    return [*project.get("dependencies", []),
            *(requirement for extra, reqs in extras.items() if extra != "dev" for requirement in reqs)]


class Buckets:
    """runtime / build / dev for every package the manifests know."""

    def __init__(self, lockfile: dict, pyproject: dict):
        self.npm = self._npm(lockfile.get("packages", {}))
        self.pip: dict[str, str] = {}
        for requirement in pyproject.get("project", {}).get("optional-dependencies", {}).get("dev", []):
            self.pip[_requirement_name(requirement)] = "dev"
        for requirement in pyproject.get("build-system", {}).get("requires", []):
            self.pip[_requirement_name(requirement)] = "build"
        for requirement in runtime_requirements(pyproject):
            self.pip[_requirement_name(requirement)] = "runtime"

    @staticmethod
    def _npm(packages: dict) -> dict[str, str]:
        by_name: dict[str, list[dict]] = {}
        for key, entry in packages.items():
            if key:
                by_name.setdefault(key.rsplit("node_modules/", 1)[-1], []).append(entry)
        build: set[str] = set()
        pending = list(BUILD_CHAIN)
        while pending:
            name = pending.pop()
            if name in build or name not in by_name:
                continue
            build.add(name)
            for entry in by_name[name]:
                optional_peers = {peer for peer, meta in entry.get("peerDependenciesMeta", {}).items()
                                  if meta.get("optional")}
                pending += list(entry.get("dependencies", {})) + list(entry.get("optionalDependencies", {}))
                pending += [peer for peer in entry.get("peerDependencies", {}) if peer not in optional_peers]
        buckets = {}
        for name, entries in by_name.items():
            if any(not entry.get("dev") for entry in entries):
                buckets[name] = "runtime"
            else:
                buckets[name] = "build" if name in build else "dev"
        return buckets

    def of(self, ecosystem: str, package: str) -> str:
        if ecosystem == "npm":
            return self.npm.get(package, "runtime")
        return self.pip.get(_pep503(package), "runtime")


def _documents(text: str) -> list:
    """One JSON document, or several back to back (``gh api --paginate`` prints one per page).

    No document at all is not an empty list of alerts: it is what a failed ``gh api`` leaves behind.
    """
    decoder, position, found = json.JSONDecoder(), 0, []
    text = text.strip()
    while position < len(text):
        document, position = decoder.raw_decode(text, position)
        found.append(document)
        while position < len(text) and text[position].isspace():
            position += 1
    if not found:
        raise InputError("no JSON document: the alerts were not read")
    return found


def _is_malicious(summary: str, cwes: list[str], classification: str | None = None) -> bool:
    return classification == "malware" or "CWE-506" in cwes or MALICIOUS.search(summary) is not None


def from_dependabot(text: str) -> list[Alert]:
    alerts = []
    for document in _documents(text):
        for item in document if isinstance(document, list) else [document]:
            if item.get("state", "open") != "open":
                continue
            advisory, package = item["security_advisory"], item["dependency"]["package"]
            ecosystem = "npm" if package["ecosystem"] == "npm" else "pip"
            cwes = [cwe["cwe_id"] for cwe in advisory.get("cwes") or []]
            alerts.append(Alert(advisory["ghsa_id"], ecosystem, package["name"],
                                item.get("security_vulnerability", {}).get("severity") or advisory["severity"],
                                advisory.get("summary", ""),
                                _is_malicious(advisory.get("summary", ""), cwes, advisory.get("classification"))))
    return alerts


def from_npm_audit(text: str) -> list[Alert]:
    report = json.loads(text)
    if report.get("auditReportVersion") != 2:
        raise InputError("npm audit output must be auditReportVersion 2 (npm 7 or later, --json)")
    alerts = []
    for vulnerability in report.get("vulnerabilities", {}).values():
        for via in vulnerability.get("via", []):
            if isinstance(via, dict):  # a string only points at another package's advisory
                ghsa = GHSA.search(via.get("url", ""))
                alerts.append(Alert(ghsa.group(0) if ghsa else f"npm-{via.get('source')}", "npm", via["name"],
                                    via["severity"], via.get("title", ""),
                                    _is_malicious(via.get("title", ""), via.get("cwe") or [])))
    return alerts


def merge(alerts: list[Alert]) -> list[Alert]:
    """One alert per advisory and package (both sources report npm), the higher severity kept."""
    merged: dict[tuple[str, str, str], Alert] = {}
    for alert in alerts:
        key = (alert.ghsa, alert.ecosystem, alert.package)
        known = merged.get(key, alert)
        higher = alert if SEVERITY.get(alert.severity, 3) > SEVERITY.get(known.severity, 3) else known
        merged[key] = higher._replace(malicious=alert.malicious or known.malicious)
    return list(merged.values())


def verdict(alert: Alert, bucket: str, judgment: str | None) -> Verdict:
    serious = SEVERITY.get(alert.severity, 3) >= SEVERITY["high"]  # unknown severity counts as critical
    if alert.malicious:
        return Verdict(True, "2", "malicious or compromised: handle now, ask the user for an urgent ruling")
    if bucket == "runtime":
        if serious:
            return Verdict(True, "3", "fix, or write down why it is unreachable; exploited in the wild: patch now")
        return Verdict(False, "3", "below high: upgrade with a regular release")
    if judgment == "build":
        if serious:
            return Verdict(True, "4", "runs at build time or alters build output, as step 3: fix or show unreachable")
        return Verdict(False, "4", "build impact, below high: upgrade with a regular release")
    if judgment == "devserver":
        return Verdict(False, "4", "local dev server exposure: upgrade or stop that service today")
    if judgment == "other":
        return Verdict(False, "4", "remove if unused, otherwise upgrade with a regular release")
    if serious:
        return Verdict(True, "4", "not judged yet: holds the release until judged (--judge)")
    return Verdict(False, "4", "below high: judge it; a dev server exposure is upgraded or stopped today")


def report(alerts: list[Alert], buckets: Buckets, judgments: dict[str, str]) -> tuple[str, bool]:
    lines, holding = [], False
    rows = sorted(((buckets.of(a.ecosystem, a.package), a) for a in alerts),
                  key=lambda row: (("runtime", "build", "dev").index(row[0]), -SEVERITY.get(row[1].severity, 3)))
    for bucket in ("runtime", "build", "dev"):
        bucket_rows = [alert for name, alert in rows if name == bucket]
        lines.append(f"[{bucket}]" + ("" if bucket_rows else " none"))
        for alert in bucket_rows:
            decided = verdict(alert, bucket, judgments.get(alert.ghsa))
            holding = holding or decided.holds
            mark = "HOLDS" if decided.holds else "ok   "
            judged = f" judged {judgments[alert.ghsa]}" if alert.ghsa in judgments and bucket != "runtime" else ""
            lines.append(f"  {mark} step {decided.step} {alert.ghsa} {alert.ecosystem}:{alert.package} "
                         f"{alert.severity}{judged}: {decided.action}")
            lines.append(f"        {alert.summary}")
    unused = sorted(set(judgments) - {alert.ghsa for alert in alerts})
    if unused:
        lines.append("judgments for no current alert (typo?): " + ", ".join(unused))
    lines.append("verdict: something holds the release" if holding else "verdict: nothing holds the release")
    return "\n".join(lines), holding


def judgment(value: str) -> tuple[str, str]:
    ghsa, _, impact = value.partition("=")
    if not GHSA.fullmatch(ghsa) or impact not in CLASSES:
        raise argparse.ArgumentTypeError(f"expected GHSA-xxxx-xxxx-xxxx=<{'|'.join(CLASSES)}>, got {value!r}")
    return ghsa, impact


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--npm-audit", type=Path, help="npm --prefix dashboard audit --json output")
    parser.add_argument("--dependabot", type=Path, help="gh api --paginate .../dependabot/alerts?state=open output")
    parser.add_argument("--judge", type=judgment, action="append", default=[],
                        help="impact class of a build or dev alert: GHSA-...=build|devserver|other")
    args = parser.parse_args(argv[1:])
    if not (args.npm_audit or args.dependabot):
        parser.error("give --npm-audit, --dependabot, or both")
    try:
        alerts = []
        if args.npm_audit:
            alerts += from_npm_audit(args.npm_audit.read_text(encoding="utf-8"))
        if args.dependabot:
            alerts += from_dependabot(args.dependabot.read_text(encoding="utf-8"))
        buckets = Buckets(json.loads((ROOT / "dashboard" / "package-lock.json").read_text(encoding="utf-8")),
                          tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8")))
    except INPUT_ERRORS as exc:
        print(f"cannot read the input: {exc!r}", file=sys.stderr)
        return 2
    text, holding = report(merge(alerts), buckets, dict(args.judge))
    print(text)
    return 1 if holding else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
