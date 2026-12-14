_autostart.py.txt is src/aiteam/mcp/_autostart.py exactly as release v1.18.2 shipped it
(git show v1.18.2:src/aiteam/mcp/_autostart.py; sha256 pinned in
tests/unit/test_autostart_unanswered_port.py). It is the code every MCP session of
v1.18.2 and earlier runs at startup, and that release can no longer be changed.

The tests load it by path next to the current tree's modules (paths, port file,
listener lookup, diagnostics): the start decisions all live in this one file. They run
the same injected scenario against it and against the current module, so a scenario
that stops reproducing the old behavior fails (strict xfail) instead of passing quietly.

Do not edit.
