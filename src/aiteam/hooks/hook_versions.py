#!/usr/bin/env python3
"""One managed hook folder: its version folders, its CURRENT pointer, its entry stubs, its registration.

docs/atomic-install-design.md §3.4. A managed hook folder (a Claude Code config
folder's main chain, a Codex home's observer folder) holds:

* ``versions/<version>-<digest>/``: one whole set of hook files, never changed once
  written; ``.manifest.json`` in it is that folder's receipt (what bytes it holds, and
  which of its files are entries);
* ``CURRENT``: one line naming the version folder in use, switched by one atomic replace;
* one entry stub (``entry_stub.py``'s bytes) under every entry name: what the
  registration runs. The stub binds the process to the folder CURRENT names, so a
  hook process loads one version from start to exit.

This module is the one implementation of that layout for every writer (install.py,
the plugin's self-heal, E11's replacement, the Codex adapter, the chain removal) and
every reader (E11, E13, the doctor, the installers' checks). It decides nothing about
where folders are (callers pass the managed root and the chain folder, taken from the
path section of hook_core) and touches the file system only through ``managed_paths``:
reads may follow a link, writes and deletes never do.

Order of an install (§3.5): ``plan`` (read only) then ``apply`` writes the version
folder, the new stubs and the owner record, and ``switch``es CURRENT once the folder
is whole; the caller then rebuilds the registration (``update_json``,
``merge_registration``) and the fixed-path assets, and only then calls ``prune``,
which removes old versions. A stub is in place before a registration names it and is
never removed by an update: only ``remove`` (the uninstallers) deletes stubs, once
the registration no longer names them and has settled, the copy a running session
still holds included (the lifetime rule, §3.5: ``Registration``).

Standard library only: it ships inside every version folder (the plugin's self-heal
and the chain removal load it from beside themselves) and the installers load it by path.
"""

import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath


def _beside(name: str):
    """The module ``name`` from this file's own folder: the copy already loaded under that name, else a new load."""
    path = Path(__file__).with_name(f"{name}.py")
    module = sys.modules.get(name)
    if module is not None and Path(getattr(module, "__file__", "") or "").resolve() == path.resolve():
        return module
    key = name if module is None else f"_aiteam_{name}_{hashlib.sha256(str(path).encode()).hexdigest()[:8]}"
    module = sys.modules.get(key)
    if module is None:
        spec = importlib.util.spec_from_file_location(key, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return module


if __package__ == "aiteam.hooks":
    from aiteam.hooks import hook_core, http_hooks, managed_paths
else:  # a hook, the plugin's self-heal or an installer loaded this file by path: its siblings, same version
    managed_paths = _beside("managed_paths")
    hook_core = _beside("hook_core")
    http_hooks = _beside("http_hooks")

VERSIONS = "versions"
CURRENT = "CURRENT"
MANIFEST = ".manifest.json"
STUB_SOURCE = "entry_stub.py"
OWNER_FILE = hook_core.CHAIN_OWNER_FILE
# What the owner record holds while a rollback is between its switch and its last record write.
ROLLBACK_TO = "rollback_to"
# Every version folder written in the last day is kept besides the current and the previous
# one: a hook started before a switch runs from its folder until it exits (the longest entry
# timeout is 300 s), and another installer may have written a folder it has not switched to yet.
KEEP_SECONDS = 24 * 3600
# How long a registration file must have stayed unchanged before an uninstall removes the stubs
# it no longer names: a running Claude Code session picks up a changed settings.json within about a second
# (measured 0.93-0.99 s, Claude Code 2.1.333) and runs the commands it held until then.
# AITEAM_HOOK_SETTLE_SECONDS shortens it for the test suite.
SETTLE_SECONDS = 5.0
# Every digest entry_stub.py ever had (the stub's ledger): a root file with one of these is the
# OS's stub, whatever release wrote it. Append, never remove; I1c freezes the current bytes.
STUB_SHA256 = frozenset({
    "f6c1c6a095ab0b1141635470bed6d70744cdd077ed252de3b25ff7c4e375cb64",
})
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_LAST = "session_bootstrap.py"  # replaced last: an older channel_unread may still load it as a module (W3)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stub_bytes() -> bytes:
    """The entry stub the writers put under every registered name (this tree's ``entry_stub.py``, LF line ends).

    Writers only (the installers, the plugin's self-heal, E11): they run from a tree
    that ships ``entry_stub.py``. A version folder holds no stub source, so every
    reader (``current``, the removals) tells the OS's stubs by ``STUB_SHA256`` alone.
    A Windows clone made before the repository pinned LF (``core.autocrlf``) holds the
    source with CRLF; the stub written is the same bytes on every machine.
    """
    return Path(__file__).with_name(STUB_SOURCE).read_bytes().replace(b"\r\n", b"\n")


def stub_at(root: Path, path: Path) -> bool:
    """Whether ``path`` is a plain file holding an entry stub, by the stub ledger (any release's stub)."""
    seen = managed_paths.inspect(root, path)
    return seen.kind == "file" and sha256(seen.data) in STUB_SHA256


def safe_version(version: str) -> str:
    """``version`` as a folder name part: letters, digits, ".", "_" and "-" only ("unknown" when empty)."""
    cleaned = "".join(char if char in _NAME_CHARS else "_" for char in str(version or "")).strip(".")
    return cleaned or "unknown"


def valid_name(name: str) -> bool:
    """What CURRENT may name (the stub's own check)."""
    return 0 < len(name) <= 199 and name not in (".", "..") and set(name) <= _NAME_CHARS


@dataclass(frozen=True)
class Note:
    """One path a reader or a writer names: where, its state, and what is so (``str`` is the printed line).

    ``state``: "missing" (an update writes it), "stale" (an older OS file an update
    replaces), "modified" (other bytes or a folder where the OS's file belongs: an update
    refuses it), "linked" (the user's link), "users" (the user's own file), "unknown"
    (cannot be read), "in_use" (what a registration still reaches: a removal leaves it
    for later).
    """

    path: Path
    state: str
    reason: str               # a predicate of the path: "was modified", "is missing", ...
    link: Path | None = None  # for "linked": the link itself (the path or a folder above it)

    def __str__(self) -> str:
        return f"{self.path} {self.reason}"


def _kind_note(path: Path, seen, absent: str = "is missing") -> Note:
    """The Note for a path where a plain file belongs but is not (absent, a link, unreadable, a folder).

    ``absent``: what to say when nothing is there.
    """
    if seen.kind == "absent":
        return Note(path, "missing", absent)
    if seen.kind == "linked":
        return Note(path, "linked", f"is your own link ({managed_paths.describe_link(seen.link)})", seen.link)
    if seen.kind == "unknown":
        return Note(path, "unknown", "cannot be read")
    return Note(path, "modified", f"is not a plain file ({seen.kind})")


@dataclass(frozen=True)
class Release:
    """One set of hook files: what one version folder holds."""

    version: str
    files: dict[str, bytes]
    entries: tuple[str, ...]  # the files run by name through a stub at the folder root
    legacy: bool = False      # the files a flat folder held before its first switch (design D7)

    @property
    def digest(self) -> str:
        whole = hashlib.sha256()
        for name in sorted(self.files):
            whole.update(f"{name}\0{sha256(self.files[name])}\n".encode())
        return whole.hexdigest()[:12]

    @property
    def name(self) -> str:
        return f"{safe_version(self.version)}-{'legacy-' if self.legacy else ''}{self.digest}"

    def manifest(self) -> bytes:
        document = {"schema": 1, "id": self.name, "version": self.version, "legacy": self.legacy,
                    "entries": sorted(self.entries), "files": {name: sha256(data) for name, data in self.files.items()}}
        return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()

    @classmethod
    def from_folder(cls, folder: Path, names: Iterable[str], entries: Iterable[str], version: str) -> "Release":
        """The release of the files ``names`` in a source folder (read as they are; a missing one raises)."""
        files = {name: (folder / name).read_bytes() for name in names}
        return cls(version, files, tuple(name for name in entries if name in files))


@dataclass(frozen=True)
class Manifest:
    """A version folder's receipt as read back."""

    name: str
    version: str
    entries: tuple[str, ...]
    files: dict[str, str]
    legacy: bool = False


def _manifest(raw: bytes, name: str) -> Manifest | None:
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    if not isinstance(document, dict) or document.get("schema") != 1 or document.get("id") != name:
        return None
    files, entries = document.get("files"), document.get("entries")
    if not (isinstance(files, dict) and all(isinstance(key, str) and isinstance(value, str) and "/" not in key
                                            for key, value in files.items())
            and isinstance(entries, list) and all(isinstance(entry, str) and entry in files for entry in entries)):
        return None
    return Manifest(name, str(document.get("version", "")), tuple(entries), dict(files), bool(document.get("legacy")))


# --------------------------------------------------------------------------- reading


def _text(seen) -> str | None:
    try:
        return seen.data.decode("utf-8") if seen.kind == "file" else None
    except UnicodeError:
        return None


def read_current(root: Path, chain: Path) -> tuple[str | None, Note | None]:
    """(the version CURRENT names, why it names none); (None, None) when there is no CURRENT."""
    pointer = chain / CURRENT
    seen = managed_paths.inspect(root, pointer, limit=200)
    if seen.kind == "absent":
        return None, None
    text = _text(seen)
    if text is None:
        if seen.kind == "file":
            return None, Note(pointer, "modified", "is not one line of text")
        return None, _kind_note(pointer, seen)
    name = text[:-1] if text.endswith("\n") else text
    return (name, None) if valid_name(name) else (None, Note(pointer, "modified", "does not name a version"))


def read_manifest(root: Path, chain: Path, name: str) -> Manifest | None:
    """The receipt of ``versions/<name>``; None when it is missing or unusable."""
    if not valid_name(name):
        return None
    seen = managed_paths.inspect(root, chain / VERSIONS / name / MANIFEST)
    return _manifest(seen.data, name) if seen.kind == "file" else None


def owner_record(root: Path, chain: Path) -> dict:
    """The chain's owner record (Claude Code main chains), read through a link if it is one; {} when unusable."""
    seen = managed_paths.inspect(root, chain / OWNER_FILE, limit=64 * 1024, follow=True)
    try:
        record = json.loads(seen.data.decode("utf-8")) if seen.kind in ("file", "linked") and seen.present else {}
    except (UnicodeError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def version_names(root: Path, chain: Path) -> list[str]:
    """The version folders under ``chain/versions`` (plain folders with a usable name), sorted."""
    folder = chain / VERSIONS
    if managed_paths.inspect(root, folder).kind != "other":
        return []
    try:
        names = sorted(entry.name for entry in folder.iterdir())
    except OSError:
        return []
    return [name for name in names if valid_name(name) and managed_paths.inspect(root, folder / name).kind == "other"]


def folder_problems(root: Path, chain: Path, manifest: Manifest) -> list[Note]:
    """What in ``versions/<name>`` differs from its manifest (missing, other bytes, a link); [] when whole."""
    problems = []
    for file, digest in sorted(manifest.files.items()):
        path = chain / VERSIONS / manifest.name / file
        seen = managed_paths.inspect(root, path)
        if seen.kind != "file":
            problems.append(_kind_note(path, seen))
        elif sha256(seen.data) != digest:
            problems.append(Note(path, "modified", "was modified"))
    return problems


def _version_problems(root: Path, chain: Path, name: str) -> tuple[Manifest | None, list[Note]]:
    """(the manifest of ``versions/<name>``, what keeps that folder from being whole).

    A folder or manifest that is not there is ``missing`` (an update writes it); a
    manifest that is there but unusable is ``modified`` (an update refuses the folder).
    """
    folder = chain / VERSIONS / name
    seen = managed_paths.inspect(root, folder)
    if seen.kind != "other":
        return None, [_kind_note(folder, seen, "is missing (CURRENT names it)")]
    manifest = read_manifest(root, chain, name)
    if manifest is None:
        seen = managed_paths.inspect(root, folder / MANIFEST)
        if seen.kind == "file":
            return None, [Note(folder / MANIFEST, "modified", "is not a usable manifest")]
        return None, [_kind_note(folder / MANIFEST, seen, "is missing (the folder has no manifest)")]
    return manifest, folder_problems(root, chain, manifest)


def _entry(root: Path, path: Path, recorded: set[str], stub: str = "") -> tuple[str, Note | None]:
    """What stands under one entry name at a chain's root: (state, why it is kept).

    "current": the stub whose digest is ``stub``; "stub": another stub the ledger lists
    (any release's: the contract never changes); "flat": a hook file a version folder
    records (a flat chain's entry, replaced by the stub after the switch); "kept": the
    user's link or file, or one that cannot be read: named, never written, and not the
    chain's problem. The one rule of ``plan`` (what to write) and ``current`` (what is wrong).
    """
    seen = managed_paths.inspect(root, path)
    if seen.kind == "absent":
        return "absent", None
    digest = sha256(seen.data) if seen.kind == "file" else ""
    if digest and digest == stub:
        return "current", None
    if digest in STUB_SHA256:
        return "stub", None
    if digest in recorded:
        return "flat", None
    if seen.kind == "linked":
        return "kept", Note(path, "linked", f"is your own link ({managed_paths.describe_link(seen.link)}); "
                                            "left as it is", seen.link)
    if seen.kind == "unknown":
        return "kept", Note(path, "unknown", "cannot be read; left as it is")
    return "kept", Note(path, "users", f"is not the OS's ({seen.kind}); left as it is, and it runs instead of the "
                                       "OS hook")


@dataclass
class Status:
    """What a managed hook folder runs now (``current``)."""

    layout: str                  # "versioned" | "flat" (files at the root, no CURRENT) | "absent" | "linked"
    name: str | None = None      # the version CURRENT names
    previous: str | None = None
    manifest: Manifest | None = None
    problems: list[Note] = field(default_factory=list)  # what keeps the chain from being whole
    kept: list[Note] = field(default_factory=list)      # the user's things under an entry name: named only
    link: Path | None = None

    @property
    def whole(self) -> bool:
        return self.layout == "versioned" and not self.problems


def current(root: Path, chain: Path, *, previous: str | None = None, known: Iterable[str] = ()) -> Status:
    """The version a hook folder runs, whether that folder is whole, and whether every entry has its stub.

    The one judge of "is this chain current" (E11, E13, the doctor, auto_install,
    the installers' checks): compare ``name`` with the release's name. ``known`` are
    the hook file names a flat folder may hold (to tell a flat chain from an empty one).
    Read only, and by the stub ledger alone (it runs from a version folder too). The
    user's link or file under an entry name is in ``kept``: named, not the chain's problem.
    """
    seen = managed_paths.inspect(root, chain)
    if seen.kind == "linked":
        return Status("linked", link=seen.link)
    if seen.kind == "absent":
        return Status("absent")
    previous = previous if previous is not None else owner_record(root, chain).get("previous") or None
    name, problem = read_current(root, chain)
    if name is None:
        if problem:
            return Status("versioned", previous=previous, problems=[problem])
        flat = any(managed_paths.inspect(root, chain / file).kind == "file" for file in known)
        return Status("flat" if flat else "absent", previous=previous)
    manifest, problems = _version_problems(root, chain, name)
    status = Status("versioned", name, previous, manifest, problems)
    recorded = _recorded(root, chain)
    for entry in manifest.entries if manifest else ():
        state, note = _entry(root, chain / entry, recorded.get(entry, set()))
        if state == "absent":
            status.problems.append(Note(chain / entry, "missing", "has no entry stub"))
        elif state == "flat":
            status.problems.append(Note(chain / entry, "stale",
                                        "is an older hook file (an update puts the stub there)"))
        elif note is not None:
            status.kept.append(note)
    return status


# --------------------------------------------------------------------------- planning


@dataclass
class Plan:
    """What ``apply`` would write for one release into one hook folder; read only."""

    root: Path
    chain: Path
    release: Release
    current: str | None
    previous: str | None
    refusal: str = ""
    legacy: Release | None = None
    writes: list[tuple[Path, bytes]] = field(default_factory=list)   # version folders, manifests first
    stubs: list[Path] = field(default_factory=list)                   # before the switch
    replace: list[Path] = field(default_factory=list)                 # flat entries, after the switch
    kept: list[Note] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.release.name

    @property
    def switch(self) -> bool:
        return self.current != self.name


def _recorded(root: Path, chain: Path, extra: Iterable[Release] = ()) -> dict[str, set[str]]:
    """{file name: every digest some version folder's manifest (or a release being written) records for it}."""
    found: dict[str, set[str]] = {}
    for name in version_names(root, chain):
        manifest = read_manifest(root, chain, name)
        for file, digest in (manifest.files.items() if manifest else ()):
            found.setdefault(file, set()).add(digest)
    for release in extra:
        for file, data in release.files.items():
            found.setdefault(file, set()).add(sha256(data))
    return found


def lacking(root: Path, chain: Path, release: Release) -> tuple[list[tuple[Path, bytes]], str]:
    """(what ``versions/<release>`` still lacks, manifest first; a refusal when it holds other bytes)."""
    folder = chain / VERSIONS / release.name
    seen = managed_paths.inspect(root, folder)
    if seen.kind not in ("absent", "other"):
        why = "is a file" if seen.kind == "file" else _kind_note(folder, seen).reason
        return [], f"{folder} {why}; move it away and run again"
    writes = []
    for file, data in [(MANIFEST, release.manifest()), *sorted(release.files.items())]:
        seen = managed_paths.inspect(root, folder / file)
        if seen.kind == "absent":
            writes.append((folder / file, data))
        elif seen.kind != "file" or seen.data != data:
            why = "was modified" if seen.kind == "file" else _kind_note(folder / file, seen).reason
            return [], (f"{folder}: {file} {why} (a version folder never changes once written); "
                        "move the folder away and run again")
    return writes, ""


def _chain_refusal(root: Path, chain: Path, installed_by: str, owner: str) -> str:
    """Why nothing may be written into ``chain`` at all; "" when it may.

    A plugin leaves chains owned by a source or package install alone. The
    owner record on disk decides; without a usable record, ``owner``, the caller's
    judgment (hook_core.main_chain_owner, the older data directory rule).
    """
    seen = managed_paths.inspect(root, chain)
    if seen.kind == "linked":
        return (f"{chain} is at or under your own link ({managed_paths.describe_link(seen.link)}); "
                "the hook chain is neither installed nor changed there")
    if seen.kind in ("file", "unknown"):
        return f"{chain} is not a folder the OS can use ({seen.kind}); nothing was written"
    if installed_by != "plugin":
        return ""
    recorded = owner_record(root, chain).get("installed_by")
    installed_owner = recorded if recorded in hook_core.CHAIN_OWNERS else owner
    if installed_owner == "source":
        return (f"{chain} belongs to a source install (its owner record says so); the plugin leaves it alone: "
                "update it with python3 install.py --update in that checkout")
    if installed_owner == "package":
        return f"{chain} belongs to a package install; manage it from the desktop application"
    return ""


def _flat_files(root: Path, chain: Path, known: set[str]) -> dict[str, bytes]:
    """{name: bytes} of the root files a flat chain left: known names, plain files, not stubs."""
    found = {}
    for file in sorted(known):
        seen = managed_paths.inspect(root, chain / file)
        if seen.kind == "file" and sha256(seen.data) not in STUB_SHA256:
            found[file] = seen.data
    return found


def plan(root: Path, chain: Path, release: Release, *, installed_by: str, owner: str = "",
         known: Iterable[str] = (), retired: Iterable[str] = ()) -> Plan:
    """Decide, without writing, how ``release`` lands in ``chain`` under ``root``.

    ``installed_by``: "source", "plugin", "package" or "codex"; ``owner``: who owns the chain as the
    caller judged it (hook_core.main_chain_owner), "" when unknown: the owner record on
    disk comes first. A plugin leaves chains owned by source and package installs alone.
    ``known``: the names a flat chain of this kind ever held (entries, support modules);
    ``retired``: the entries it no longer ships, which a registration may still name.
    Root files under those names that no version folder records yet are taken over by
    name (design D7, Claude Code chains only): kept as a legacy version folder, and the
    entries among them, retired ones included, become stubs right after the switch. A
    stub stays until the chain is removed, and runs nothing where the running version
    lacks its entry.
    """
    result = Plan(root, chain, release, None, None, refusal=_chain_refusal(root, chain, installed_by, owner))
    if result.refusal:
        return result
    name, problem = read_current(root, chain)
    result.current = name
    if problem:
        result.refusal = f"{problem}; nothing was written (move it away and run again)"
        return result
    entries = set(release.entries) | set(retired)
    flat, recorded = _flat_files(root, chain, set(known) | entries), _recorded(root, chain)
    if installed_by != "codex" and any(sha256(data) not in recorded.get(file, set()) for file, data in flat.items()):
        version = str(owner_record(root, chain).get("version") or "unknown")
        result.legacy = Release(version, flat, tuple(sorted(set(flat) & entries)), legacy=True)
    for candidate in filter(None, (result.legacy, release)):
        writes, result.refusal = lacking(root, chain, candidate)
        if result.refusal:
            return result
        result.writes += writes
    _plan_stubs(result, _recorded(root, chain, filter(None, (result.legacy,))))
    if result.legacy is not None:
        result.previous = result.legacy.name
    elif result.switch:
        result.previous = name
    else:
        result.previous = owner_record(root, chain).get("previous") or None
    return result


def _plan_stubs(result: Plan, recorded: dict[str, set[str]]) -> None:
    """Each entry: a stub to write before the switch, a flat file to replace after it, or the user's to keep.

    A retired entry of the legacy version only has its flat file replaced: its name is
    registered at most until the registration is rebuilt, and nothing new is written.
    """
    stub = sha256(stub_bytes())
    retired = sorted(set(result.legacy.entries) - set(result.release.entries)) if result.legacy else []
    for entry in [*result.release.entries, *retired]:
        target = result.chain / entry
        state, note = _entry(result.root, target, recorded.get(entry, set()), stub)
        if state == "flat":
            result.replace.append(target)
        elif entry in retired:
            continue
        elif state in ("absent", "stub"):
            result.stubs.append(target)
        elif note is not None:
            result.kept.append(note)
    result.replace.sort(key=lambda path: (path.name == _LAST, path.name))


# --------------------------------------------------------------------------- writing


@dataclass
class Applied:
    before: str | None
    after: str
    previous: str | None
    written: list[Path] = field(default_factory=list)
    kept: list[Note] = field(default_factory=list)
    legacy: str | None = None


def _write_json(root: Path, path: Path, document: object) -> None:
    managed_paths.write_bytes(root, path, (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode())


def write_owner(root: Path, chain: Path, record: dict) -> bool:
    """Write the chain's owner record when anything but its time changed; True when written."""
    existing = owner_record(root, chain)
    if {key: value for key, value in existing.items() if key != "installed_at"} == record:
        return False
    _write_json(root, chain / OWNER_FILE, {**record, "installed_at": hook_core._utc_stamp()})
    return True


def prepare(planned: Plan, *, owner: dict | None = None) -> Applied:
    """Steps 1 to 3 of §3.5: the version folder(s), the new stubs, the owner record.

    Nothing that runs changes yet: CURRENT still names the old version (``commit``
    switches it once the folder is whole). ``owner`` ({installed_by, baseline, version})
    is the owner record kept next to a Claude Code chain; ``previous`` is added to it
    here, before CURRENT moves. Raises OSError (managed_paths.LinkedPathError included)
    or RuntimeError; a refused plan raises RuntimeError with its reason.
    """
    if planned.refusal:
        raise RuntimeError(planned.refusal)
    root, chain = planned.root, planned.chain
    done = Applied(planned.current, planned.name, planned.previous, kept=list(planned.kept),
                   legacy=planned.legacy.name if planned.legacy else None)
    managed_paths.make_dir(root, chain)
    for path, data in planned.writes:
        managed_paths.write_bytes(root, path, data)
        done.written.append(path)
    stub = stub_bytes()
    for path in planned.stubs:
        managed_paths.write_bytes(root, path, stub)
        done.written.append(path)
    if owner is not None and write_owner(root, chain, {**owner, "previous": planned.previous}):
        done.written.append(chain / OWNER_FILE)
    return done


def commit(planned: Plan, done: Applied) -> Applied:
    """Step 4 of §3.5: ``switch`` CURRENT (one atomic replace), then turn a flat chain's entries into stubs."""
    if planned.switch:
        switch(planned.root, planned.chain, planned.name)
        done.written.append(planned.chain / CURRENT)
    stub = stub_bytes()
    for path in planned.replace:
        managed_paths.write_bytes(planned.root, path, stub)
        done.written.append(path)
    return done


def apply(planned: Plan, *, owner: dict | None = None) -> Applied:
    """``prepare`` then ``commit``: one chain, steps 1 to 4 of §3.5."""
    return commit(planned, prepare(planned, owner=owner))


def _whole(root: Path, chain: Path, name: str) -> None:
    """RuntimeError unless ``versions/<name>`` holds every file its manifest records, byte for byte."""
    problems = _version_problems(root, chain, name)[1]
    if problems:
        raise RuntimeError(f"{chain / VERSIONS / name} is not a whole version folder "
                           f"({'; '.join(map(str, problems))}); CURRENT was not switched")


def switch(root: Path, chain: Path, name: str) -> None:
    """Point CURRENT at ``versions/<name>`` once it is whole: the one switch of every writer (§3.5 step 4).

    RuntimeError when the folder is not whole.
    """
    _whole(root, chain, name)
    managed_paths.write_bytes(root, chain / CURRENT, f"{name}\n".encode())


def rollback(root: Path, chain: Path) -> tuple[str, str]:
    """Point CURRENT back at the owner record's ``previous`` (Claude Code chains); (from, to).

    Raises RuntimeError naming the versions there are when there is nothing to go back to.
    The record's ``previous`` becomes the version rolled back from, so a second rollback
    returns. Only the hook chain moves: skills, commands, templates and the package stay.
    The record names the target (``ROLLBACK_TO``) before the switch and drops it after:
    a rollback interrupted anywhere in between is finished by running it again.
    """
    record = owner_record(root, chain)
    if record.get("installed_by") == "plugin":
        raise RuntimeError(f"{chain} belongs to the plugin: its version follows the installed plugin (install "
                           "the older plugin to go back); --rollback only moves a source install's chain")
    name, problem = read_current(root, chain)
    resuming = record.get(ROLLBACK_TO) or ""
    source, target = (record.get("previous"), resuming) if resuming else (name, record.get("previous") or "")
    if problem or name is None or not source or not target or target not in version_names(root, chain) \
            or (target == name and not resuming):
        there = ", ".join(version_names(root, chain)) or "none"
        raise RuntimeError(f"{chain}: no previous version to go back to (current: {name or 'none'}; "
                           f"version folders: {there})")
    manifest = read_manifest(root, chain, target)
    for entry in manifest.entries if manifest else ():
        if managed_paths.inspect(root, chain / entry).kind == "absent":
            managed_paths.write_bytes(root, chain / entry, stub_bytes())
    kept = {key: value for key, value in record.items() if key not in (ROLLBACK_TO, "installed_at")}
    _write_json(root, chain / OWNER_FILE, {**kept, "previous": source, ROLLBACK_TO: target,
                                           "installed_at": hook_core._utc_stamp()})
    if name != target:
        switch(root, chain, target)
    _write_json(root, chain / OWNER_FILE, {**kept, "previous": source, "installed_at": hook_core._utc_stamp()})
    return source, target


# --------------------------------------------------------------------------- removing


@dataclass
class Removal:
    """What a removal deletes (plain files proven the OS's) and leaves (named); read only until ``carry_out``."""

    files: list[Path] = field(default_factory=list)
    folders: list[Path] = field(default_factory=list)   # removed when empty, deepest first
    kept: list[Note] = field(default_factory=list)
    versions: list[str] = field(default_factory=list)   # the version folders it removes

    def carry_out(self, root: Path) -> "Removal":
        """Delete what was planned."""
        for path in self.files:
            managed_paths.unlink(root, path, missing_ok=True)
        for folder in self.folders:
            managed_paths.remove_empty_dir(root, folder)
        return self

    def name_strays(self, root: Path, folder: Path) -> None:
        """Name what stays in ``folder`` (a plain folder this removal empties) besides what it removes."""
        if managed_paths.inspect(root, folder).kind != "other":
            return
        leaving = {*self.files, *self.folders}
        named = {note.path for note in self.kept}
        self.kept += [Note(path, "users", "is not the OS's; left as it is") for path in sorted(folder.iterdir())
                      if path not in leaving and path not in named]


def _age(folder: Path) -> float:
    """Seconds since anything was written into (or removed from) ``folder``: its own modification time."""
    try:
        return time.time() - folder.stat().st_mtime
    except OSError:
        return 0.0


def _bytecode(root: Path, folder: Path, stems: set[str]) -> list[Path]:
    """The compiled files of ``stems`` in ``folder/__pycache__`` (plain files only)."""
    cache = folder / "__pycache__"
    if managed_paths.inspect(root, cache).kind != "other":
        return []
    return [path for path in sorted(cache.iterdir()) if path.suffix == ".pyc"
            and path.name.split(".", 1)[0] in stems and managed_paths.inspect(root, path).kind == "file"]


def _plan_version_removal(root: Path, chain: Path, name: str, removal: Removal) -> Manifest | None:
    """Queue one version folder file by file per its manifest; kept whole and named when anything differs.

    What else is in the folder (the user's files) stays, is named, and keeps the folder.
    """
    folder = chain / VERSIONS / name
    manifest, problems = _version_problems(root, chain, name)
    if problems:
        listed = "; ".join(f"{note.path.relative_to(folder)} {note.reason}" for note in problems)
        removal.kept.append(Note(folder, "modified", f"differs from its manifest ({listed}); left as it is"))
        return None
    removal.files += [*_bytecode(root, folder, {Path(file).stem for file in manifest.files}),
                      *(folder / file for file in sorted(manifest.files)), folder / MANIFEST]
    removal.folders += [folder / "__pycache__", folder]
    removal.versions.append(name)
    removal.name_strays(root, folder / "__pycache__")
    removal.name_strays(root, folder)
    return manifest


def _plan_root_removal(root: Path, chain: Path, dropped: list[Manifest], kept: list[Manifest],
                       removal: Removal) -> None:
    """Root files only the dropped versions recorded: a flat chain's leftovers."""
    recorded = {(file, digest) for manifest in kept for file, digest in manifest.files.items()}
    for manifest in dropped:
        for file, digest in manifest.files.items():
            seen = managed_paths.inspect(root, chain / file)
            if seen.kind == "file" and sha256(seen.data) == digest and (file, digest) not in recorded:
                removal.files.append(chain / file)


def pruning(root: Path, chain: Path, *, previous: str | None = None, keep_seconds: float = KEEP_SECONDS) -> Removal:
    """Step 7 of §3.5, read only: the versions other than the current, the previous and the recent ones.

    The root files only the dropped versions recorded go with them. A version folder
    that differs from its manifest is kept and named. Stubs always stay (the lifetime
    rule, §3.5): a retired entry's stub runs nothing, and only ``remove`` deletes stubs.
    """
    removal = Removal()
    name, _problem = read_current(root, chain)
    if name is None:
        return removal
    previous = previous if previous is not None else owner_record(root, chain).get("previous")
    keep, dropped = {name, previous} - {None}, []
    for candidate in version_names(root, chain):
        if candidate in keep or _age(chain / VERSIONS / candidate) < keep_seconds:
            keep.add(candidate)
        elif (manifest := _plan_version_removal(root, chain, candidate, removal)) is None:
            keep.add(candidate)
        else:
            dropped.append(manifest)
    kept = [manifest for candidate in sorted(keep) if (manifest := read_manifest(root, chain, candidate))]
    _plan_root_removal(root, chain, dropped, kept, removal)
    return removal


def prune(root: Path, chain: Path, *, previous: str | None = None, keep_seconds: float = KEEP_SECONDS) -> Removal:
    """``pruning`` carried out: run after the registration was rebuilt (step 7)."""
    return pruning(root, chain, previous=previous, keep_seconds=keep_seconds).carry_out(root)


# --------------------------------------------------------------------------- the lifetime rule (§3.5)


@dataclass(frozen=True)
class Registration:
    """What one registration file (settings.json, a Codex hooks.json) runs from one chain folder, as read now."""

    path: Path
    names: frozenset[str] | None  # the scripts its commands run from the chain folder; None: cannot be read
    age: float                    # seconds since it last changed (0 when that cannot be told)

    @property
    def settled(self) -> bool:
        """No running session still holds an older copy of it (unchanged for ``settle_seconds()``)."""
        return self.age >= settle_seconds()


def settle_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("AITEAM_HOOK_SETTLE_SECONDS", SETTLE_SECONDS)))
    except ValueError:
        return SETTLE_SECONDS


def registration(root: Path, path: Path, chain: Path) -> Registration:
    """``path`` (read through a link) against ``chain``: the scripts it runs from there, and its age."""
    seen = managed_paths.inspect(root, path, follow=True)
    if not seen.present:
        return Registration(path, frozenset(), float("inf"))
    try:
        age = time.time() - os.stat(path).st_mtime
        document = json.loads(seen.data.decode("utf-8")) if seen.kind in ("file", "linked") else None
    except (OSError, UnicodeError, ValueError):
        return Registration(path, None, 0.0)
    hooks = document.get("hooks", {}) if isinstance(document, dict) else None
    if not isinstance(hooks, dict) or not all(isinstance(groups, list) for groups in hooks.values()):
        return Registration(path, None, age)
    commands = [hook.get("command") for groups in hooks.values() for group in groups if isinstance(group, dict)
                for hook in (group.get("hooks") if isinstance(group.get("hooks"), list) else [])
                if isinstance(hook, dict)]
    names = {chain_script(command, chain.name) for command in commands} - {None}
    return Registration(path, frozenset(names), age)


def removal(root: Path, chain: Path, *, known: Iterable[str] = (), extra: Iterable[str] = ()) -> Removal:
    """Uninstalling the chain once nothing registers it, read only: every version by its manifest, the stubs,
    CURRENT, the owner record (``remove`` checks the registration and waits; this is its plan and preview).

    ``known``: names a flat chain of this kind held, removed by name only while the
    chain is flat (no CURRENT: a chain never switched to versions has no other proof);
    once versioned, a root file is the OS's only as a stub or as bytes a version folder
    records. ``extra``: other root files the OS wrote (a receipt). Anything else stays
    and is named, in the removed version folders too; folders go when empty. Read only
    by the stub ledger: it runs from a version folder (the chain removal).
    """
    result = Removal()
    seen = managed_paths.inspect(root, chain)
    if seen.kind == "linked":
        result.kept.append(Note(chain, "linked", f"is your own link ({managed_paths.describe_link(seen.link)}); "
                                                  "nothing removed", seen.link))
        return result
    if seen.kind != "other":
        return result
    name, problem = read_current(root, chain)
    by_name = set(known) if name is None and problem is None else set()
    dropped = [manifest for version in version_names(root, chain)
               if (manifest := _plan_version_removal(root, chain, version, result))]
    _plan_root_removal(root, chain, dropped, [], result)
    result.files += [path for path in sorted(chain.iterdir())
                     if path.suffix == ".py" and path not in result.files and stub_at(root, path)]
    for file in sorted(by_name | {CURRENT, OWNER_FILE, *extra}):
        if managed_paths.inspect(root, chain / file).kind == "file" and chain / file not in result.files:
            result.files.append(chain / file)
    result.files += _bytecode(root, chain, {Path(file).stem for file in by_name} | {
        path.stem for path in result.files if path.parent == chain})
    result.folders += [chain / VERSIONS, chain / "__pycache__", chain]
    result.name_strays(root, chain / "__pycache__")
    named = {note.path for note in result.kept}
    if managed_paths.inspect(root, chain / VERSIONS).kind == "other":
        result.kept += [Note(path, "users", "is not a version folder the OS wrote; left as it is")
                        for path in sorted((chain / VERSIONS).iterdir())
                        if path.name not in result.versions and path not in named]
    result.name_strays(root, chain)
    return result


def remove(root: Path, chain: Path, *, registration_file: Path, known: Iterable[str] = (),
           extra: Iterable[str] = (), sleep: Callable[[float], None] = time.sleep) -> Removal:
    """``removal`` carried out once its registration is gone and settled (§3.5 lifetime rule; the uninstallers).

    First waits until ``registration_file`` (settings.json) has been unchanged for
    ``settle_seconds()``: a running session picks up a withdrawal within about a second
    and runs the old commands until then. Then reads it once, right before removing:
    while it runs any of the chain's root files, or cannot be read, nothing is removed
    and the chain is named.
    """
    found = registration(root, registration_file, chain)
    if not found.settled:  # never longer than the settle time itself (a clock that jumped, a file from the future)
        sleep(min(settle_seconds(), settle_seconds() - found.age))
        found = registration(root, registration_file, chain)
    planned = removal(root, chain, known=known, extra=extra)
    doomed = {path.name for path in planned.files if path.parent == chain}
    reachable = ["it cannot be read"] if found.names is None else sorted(found.names & doomed)
    if reachable:
        refused = Removal()
        refused.kept.append(Note(chain, "in_use", f"is still run by {registration_file} ({', '.join(reachable)}); "
                                                  "nothing removed: withdraw those entries, then run again"))
        return refused
    return planned.carry_out(root)


# --------------------------------------------------------------------------- registration


def command_line(args: list[str], *, windows: bool | None = None) -> str:
    """Encode an executable and literal arguments for the target platform."""
    if not args or not args[0] or any("\0" in arg for arg in args):
        raise ValueError("invalid hook arguments")
    if windows is None:
        windows = os.name == "nt"
    return subprocess.list2cmdline(args) if windows else shlex.join(args)


def cc_command_line(prefix: list[str], script: PurePath, args: list[str]) -> str:
    """Render a Claude Code Hook, resolving the profile in the POSIX host's shell."""
    if os.name == "nt":
        return command_line([*prefix, str(script), *args])
    if not valid_name(script.name) or any("\0" in arg for arg in args):
        raise ValueError("invalid hook arguments")
    # Quote literals independently. Only the profile expression should be expanded.
    entry = f'"{hook_core.cc_main_chain_command_dir()}/{script.name}"'
    return " ".join([command_line(prefix), entry, *(shlex.quote(arg) for arg in args)])


def _windows_args(command: str) -> list[str]:
    """Split a Windows command line using the backslash and double-quote rules of the CRT."""
    args = []
    pos = 0
    while pos < len(command):
        if command[pos] in " \t":
            pos += 1
            continue
        parts = []
        quoted = False
        while pos < len(command) and (quoted or command[pos] not in " \t"):
            if command[pos] not in '\\"':
                parts.append(command[pos])
                pos += 1
                continue
            start = pos
            while pos < len(command) and command[pos] == "\\":
                pos += 1
            slashes = pos - start
            if pos == len(command) or command[pos] != '"':
                parts.append("\\" * slashes)
                continue
            parts.append("\\" * (slashes // 2))
            pos += 1
            if slashes % 2:
                parts.append('"')
            elif quoted and command[pos:pos + 1] == '"':
                parts.append('"')
                pos += 1
            else:
                quoted = not quoted
        if quoted:
            raise ValueError("unclosed quote in hook command")
        args.append("".join(parts))
    return args


def command_args(command: str, *, windows: bool | None = None) -> list[str]:
    """Read a hook command as arguments without expanding it or invoking a shell."""
    if "\0" in command:
        raise ValueError("invalid hook command")
    if windows is None:
        windows = os.name == "nt"
    args = _windows_args(command) if windows else shlex.split(command)
    if not args or not args[0]:
        raise ValueError("hook command has no executable")
    return args


def chain_script(command: object, folder_name: str, *, windows: bool | None = None) -> str | None:
    """The script a hook command runs straight from a ``hooks/<folder_name>/`` folder, or None.

    Both spellings of the folder count (an absolute path, and ``${CLAUDE_CONFIG_DIR:-...}``).
    A user's own script in the folder is returned too; whether a command is an OS hook at
    all is ``hook_script``.
    """
    if not isinstance(command, str):
        return None
    if windows is None:
        windows = os.name == "nt"
    path_type = PureWindowsPath if windows else PurePosixPath
    try:
        args = command_args(command, windows=windows)
    except ValueError:
        args = []
    if args and path_type(args[0]).name.lower() in {"aiteam-host", "aiteam-host.exe"}:
        if not path_type(args[0]).is_absolute() or len(args) < 4 or args[1] != "hook" or args[2] not in {"cc", "codex"}:
            return None
        script = path_type(args[3])
        if script.parent.name != folder_name or script.parent.parent.name != "hooks":
            return None
        if script.is_absolute():
            return script.name
        if (not windows and os.name == "posix" and args[2] == "cc" and valid_name(script.name)
                and command == cc_command_line(args[:3], script, args[4:])):
            return script.name
        return None
    marker = f"/hooks/{folder_name}/"
    normalized = command.replace("\\", "/")
    if marker not in normalized:
        return None
    return normalized.split(marker, 1)[1].split('"')[0].split("'")[0].split(" ")[0].strip() or None


# The retired scripts/install.py's package module form (v1.2.0 to v1.10.2), anchored on the
# interpreter that starts the command: ``"<python>" -m aiteam.hooks.<name> [arg]``.
_MODULE_FORM = re.compile(r'\s*(?:"(?:[^"]*[/\\])?[Pp]ython[\w.]*"|(?:\S*[/\\])?[Pp]ython[\w.]*)'
                          r"\s+-m\s+aiteam\.hooks\.(\w+)(?:\s|$)")


def hook_script(command: str, folder_name: str, *, windows: bool | None = None) -> str | None:
    """The OS hook script a registered command runs, or None: the one test of "is this registration OS's".

    OS installers register a script of the ``hooks/<folder_name>/`` chain (directly or through the
    desktop launcher) or the module form above. Each caller checks the name against its own list.
    """
    script = chain_script(command, folder_name, windows=windows)
    module = None if script else _MODULE_FORM.match(command)
    return f"{module.group(1)}.py" if module else script


def command_handler(command: str, timeout: int | None) -> dict:
    """A process hook as settings.json holds it."""
    return {"type": "command", "command": command, **({} if timeout is None else {"timeout": timeout})}


def _owned(handler: object, owns: Callable[[str], bool]) -> str | None:
    """What an OS entry is named by in a report (its command, else its address); None for any other hook."""
    if not isinstance(handler, dict):
        return None
    command = handler.get("command")
    if isinstance(command, str) and owns(command):
        return command
    return command or handler["url"] if http_hooks.is_ours(handler) else None


def merge_registration(settings: dict, surface: list[tuple[str, str, list[dict]]],
                       owns: Callable[[str], bool]) -> tuple[dict, int, list[dict]]:
    """(settings with every OS hook dropped and ``surface`` added, how many added that were new, the dropped).

    OS hooks are the commands ``owns`` and the http entries of ``http_hooks``. The
    dropped are {event, matcher, command}, in settings order.

    ``surface``: (event, matcher, [handler]); matcher "" means no matcher key. Hooks not
    owned stay exactly where they were; a null ``hooks`` or event is taken as missing.
    """
    result = json.loads(json.dumps(settings))
    hooks = result["hooks"] = result.get("hooks") or {}
    previous, dropped = [], []
    for event in list(hooks):
        surviving = []
        for group in hooks.get(event) or []:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                surviving.append(group)
                continue
            kept = []
            for hook in group["hooks"]:
                if (name := _owned(hook, owns)) is None:
                    kept.append(hook)
                    continue
                previous.append((event, hook))
                dropped.append({"event": event, "matcher": group.get("matcher", ""), "command": name})
            if kept:
                surviving.append(group if len(kept) == len(group["hooks"]) else {**group, "hooks": kept})
        if surviving:
            hooks[event] = surviving
        else:
            del hooks[event]
    added = 0
    for event, matcher, handlers in surface:
        groups = hooks.setdefault(event, [])
        target = next((group for group in groups if isinstance(group, dict) and group.get("matcher", "") == matcher
                       and isinstance(group.get("hooks", []), list)), None)
        if target is None:
            target = {"matcher": matcher, "hooks": []} if matcher else {"hooks": []}
            groups.append(target)
        target.setdefault("hooks", []).extend(json.loads(json.dumps(handlers)))
        added += sum((event, handler) not in previous for handler in handlers)
    if not hooks:
        result.pop("hooks")
    return result, added, dropped


@dataclass
class Updated:
    """What ``update_json`` did with one registration file."""

    state: str          # "unchanged" | "written" (with ``preview``: would be) | "linked" | "unknown"
    path: Path
    reason: str = ""    # for "linked" and "unknown": why nothing was written
    manual: str = ""    # for "linked": the content to put in by hand
    backup: Path | None = None


def update_json(root: Path, path: Path, change: Callable[[dict], dict], *, key: str, backup: str = "",
                manual: Callable[[dict, dict], str] | None = None, create: bool = True,
                preview: bool = False) -> Updated:
    """Merge one change into a JSON registration file by §3.8 (settings.json, a global config, .mcp.json).

    Read through a link if it is one. Not a readable JSON object: "unknown", nothing
    written (never rewritten as an empty object). Unchanged: nothing written. At or
    under the user's link: "linked", nothing written, ``manual`` (old, new) says what to
    add by hand. Otherwise a backup with the suffix ``backup`` (when given and the file
    exists) and one atomic write. A missing file is created only with ``create``. The
    JSON keeps the installers' layout (two-space indent). ``preview``: the same answer
    with nothing written (a dry run). ``key``: the top-level key ``change`` merges into;
    when ``change`` cannot handle its shape (AttributeError, TypeError) the answer is
    "unknown" naming the file and that key, nothing written (design §8): one place maps
    it for every caller, none of them sees a traceback.
    """
    seen = managed_paths.inspect(root, path, follow=True)
    if seen.kind in ("unknown", "other"):
        return Updated("unknown", path, f"{path} cannot be read as a file; fix it, then run again")
    old: dict = {}
    if seen.present:
        try:
            old = json.loads(seen.data.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            return Updated("unknown", path, f"{path} is not valid JSON ({exc}); fix it, then run again")
        if not isinstance(old, dict):
            return Updated("unknown", path, f"{path} is not a JSON object; fix it, then run again")
    if not seen.present and not create:
        return Updated("unchanged", path)
    try:
        new = change(json.loads(json.dumps(old)))
    except (AttributeError, TypeError) as exc:
        return Updated("unknown", path, f'{path}: its "{key}" has a shape the OS cannot merge into ({exc}); '
                       "nothing was written: fix it, then run again")
    if new == old:
        return Updated("unchanged", path)
    if seen.link is not None:
        return Updated("linked", path, f"{path} is at or under your own link "
                       f"({managed_paths.describe_link(seen.link)}); nothing was written",
                       manual(old, new) if manual else json.dumps(new, indent=2, ensure_ascii=False))
    if preview:
        return Updated("written", path)
    copy = managed_paths.backup(root, path, backup) if backup and seen.present else None
    managed_paths.write_bytes(root, path, json.dumps(new, indent=2, ensure_ascii=False).encode("utf-8"))
    return Updated("written", path, backup=copy)


def backup_suffix() -> str:
    return time.strftime(".bak-aiteam-%Y%m%dT%H%M%SZ", time.gmtime())


# --------------------------------------------------------------------------- install registry


def append_install_record(data_dir: Path, record: dict) -> Path:
    """Installers only: add one record (stamped ``at``) to the data directory's registry, newest INSTALLS_KEPT kept."""
    path = data_dir / hook_core.INSTALLS_FILE
    records = hook_core._install_records(path)
    records.append({**record, "at": hook_core._utc_stamp()})
    _write_json(data_dir, path, records[-hook_core.INSTALLS_KEPT:])
    return path


# --------------------------------------------------------------------------- doctor


def status_document(root: Path, chain: Path) -> dict:
    """``current`` of one hook folder as JSON-ready data (the doctor's hook chain section)."""
    status = current(root, chain)

    def notes(found: list[Note]) -> list[dict]:
        return [{"path": str(note.path), "state": note.state, "reason": note.reason} for note in found]

    return {"chain": str(chain), "layout": status.layout, "current": status.name, "previous": status.previous,
            "whole": status.whole, "problems": notes(status.problems), "kept": notes(status.kept)}


def main() -> int:
    """``python3 -m aiteam.hooks.hook_versions``: what this session's main chain runs, read only, as JSON."""
    if hasattr(sys.stdout, "reconfigure"):  # the host reads UTF-8; Windows' default is the ANSI code page
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(json.dumps(status_document(hook_core.cc_config_dir(), hook_core.cc_main_chain_dir()),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
