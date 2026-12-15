"""The stable host never starts an API or mixes two releases while running a Hook."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from aiteam.hooks import hook_versions

REPO = Path(__file__).resolve().parents[3]
ENTRY = b"""import json, os, sys, sibling
print(json.dumps({"value": sibling.VALUE, "profile": os.environ.get(sys.argv[1]),
                  "args": sys.argv[2:], "input": sys.stdin.read(), "data": os.environ['AITEAM_DB_PATH'],
                  "loaded": sorted({'pydantic', 'aiteam.runtime', 'aiteam.desktop.connection'} & set(sys.modules))}))
sys.exit(7)
"""


def _register(profile, chain, value):
    files = {"event.py": ENTRY, "sibling.py": f"VALUE={value!r}".encode()}
    release = hook_versions.Release(value, files, ("event.py",))
    plan = hook_versions.plan(profile, chain, release, installed_by="package")
    hook_versions.apply(plan, owner={"installed_by": "package", "version": value})
    return release.name


def _dispatch(host, script, *args):
    launch = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
              "from aiteam.desktop.host import main; raise SystemExit(main())")
    return subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", launch, str(REPO / "src"),
                           "hook", host, str(script), *args],
                          text=True, encoding="utf-8", input="input\n", capture_output=True, timeout=15)


@pytest.mark.parametrize(("host", "folder", "variable"), [
    ("cc", "ai-team-os", "CLAUDE_CONFIG_DIR"), ("codex", "ai-team-os-observer", "CODEX_HOME"),
])
def test_hook_uses_program_snapshot_and_registered_profile_without_loading_the_service(
    package, sandbox, monkeypatch, host, folder, variable,
):
    profile = (sandbox / "账户 甲").resolve()
    profile.mkdir()
    chain = profile / "hooks" / folder
    pinned = _register(profile, chain, "chosen")
    _register(profile, chain, "next")
    manifest = package / "build.json"
    document = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**document, "hook_releases": {host: pinned}}))
    program = package.parents[1]
    database = sandbox / "保留.db"
    database.touch()
    (program / "installation.json").write_text(json.dumps({
        "schema": 1, "initialized": True, "database": str(database), "data_dir": str(sandbox),
        "executable": str(sandbox / "desktop"),
    }))
    (program / "CURRENT").write_text("unrelated\n")
    monkeypatch.setenv("AITEAM_DB_PATH", str(sandbox / "other.db"))
    result = _dispatch(host, chain / "event.py", variable, "--", "", "中文 参数")
    assert result.returncode == 7, result.stderr
    assert json.loads(result.stdout) == {
        "value": "chosen", "profile": str(profile), "args": ["--", "", "中文 参数"],
        "input": "input\n", "data": str(database), "loaded": [],
    }
    assert not result.stderr
    assert not (sandbox / "other.db").exists()
    assert not list(profile.rglob("__pycache__"))


@pytest.mark.parametrize("releases", [None, {}, {"cc": []}, {"cc": "../other"}], ids=["old", "empty", "type", "path"])
def test_hook_refuses_unidentified_releases_without_writing_protocol_output(package, sandbox, releases):
    chain = sandbox / "hooks/ai-team-os"
    _register(sandbox, chain, "selected")
    manifest = package / "build.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "hook_releases": releases}))
    result = _dispatch("cc", chain / "event.py")
    assert result.returncode == 1 and "Hook" in result.stderr
    assert result.stdout == "" and "Traceback" not in result.stderr


def test_build_names_both_releases_using_the_installers_in_the_distribution(sandbox):
    import runpy

    from aiteam.assets.os_manifest import installer
    from desktop.build import hook_releases

    releases = hook_releases(REPO, Path(sys.executable))
    codex = runpy.run_path(str(REPO / "scripts/codex_adapter.py"), run_name="_aiteam_desktop_codex_policy")
    assert releases == {"cc": installer(REPO).hook_release(REPO).name, "codex": codex["hook_release"](REPO).name}
    assert releases["cc"] != releases["codex"]
    assert not list(sandbox.iterdir())
