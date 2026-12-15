"""CPython payload for the console launcher tests."""

import json
import os
import signal
import subprocess
import sys

OBSERVE_PYTHON = """
import fractions
import json
import os
import site
import sys
print(json.dumps({
    "executable": sys.executable,
    "fractions": fractions.__file__,
    "cwd": os.getcwd(),
    "user_site_enabled": site.ENABLE_USER_SITE,
    "safe_path": sys.flags.safe_path,
    "dont_write_bytecode": sys.dont_write_bytecode,
    "utf8_mode": sys.flags.utf8_mode,
    "python_environment": {name: value for name, value in os.environ.items() if name.startswith("PYTHON")},
}))
"""


def observe_child():
    # Execute the same probe in the current interpreter and a normal child.
    # The child receives the launcher's environment but no isolation flags.
    from contextlib import redirect_stdout
    from io import StringIO

    parent = StringIO()
    with redirect_stdout(parent):
        exec(OBSERVE_PYTHON)
    child = subprocess.check_output([sys.executable, "-c", OBSERVE_PYTHON], timeout=10)
    return {"python": json.loads(parent.getvalue()), "child": json.loads(child)}


def main():
    if sys.argv[3:] == ["terminate"]:
        os.kill(os.getpid(), signal.SIGTERM)
    result = {
        "argv": sys.argv[1:],
        "stdin": sys.stdin.buffer.read().hex(),
        "cwd": os.getcwd(),
        "interpreter": os.environ["LAUNCHER_TEST_EXECUTABLE"],
        "root": os.environ.get("AITEAM_DESKTOP_ROOT"),
        "version": os.environ.get("AITEAM_DESKTOP_VERSION_DIR"),
        "build": os.environ.get("AITEAM_BUILD_ID"),
        "context": {
            name: os.environ[name]
            for name in (
                "AITEAM_DATA_DIR",
                "AITEAM_DB_PATH",
                "CLAUDE_CONFIG_DIR",
                "CODEX_HOME",
                "CLAUDE_SESSION_ID",
                "CODEX_THREAD_ID",
            )
        },
    }
    if sys.argv[3:] == ["observe-child"]:
        result.update(observe_child())
        result["isolated"] = sys.flags.isolated
        result["python_overrides"] = sorted(
            set(os.environ)
            & {
                "PYTHONHOME", "PYTHONPATH", "PYTHONIOENCODING", "PYTHONUSERBASE",
                "_PYTHON_SYSCONFIGDATA_NAME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
            }
        )
    print(json.dumps(result))
    sys.stderr.buffer.write("标准错误\n".encode())
    raise SystemExit(23)


if __name__ == "__main__":
    main()
