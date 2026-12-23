# Contributing

Thanks for your interest. This project is heavily dogfooded and moves fast; small, focused PRs work best.

## Dev setup

```bash
git clone https://github.com/CronusL-1141/AI-company.git
cd AI-company
python3 install.py   # editable source install: MCP + hooks + API auto-configured
```

To work on the code without changing your Claude Code or Codex configuration, skip `install.py` and install the dependencies only: `python3 -m pip install -e ".[dev]"` and `npm --prefix dashboard ci`.

Python >= 3.11 (3.12 recommended). The Dashboard needs Node >= 20: `cd dashboard && npm install && npm run dev`.

## Running checks

```bash
python3 -m pytest tests/              # full unit/integration suite
python3 -m pytest tests/ -n auto --dist loadfile   # the same suite in parallel, workers sized to the machine
bash scripts/check_invariants.sh      # machine-checked release invariants
bash scripts/preflight.sh             # lint, frontend regression tests, unit tests and invariants in one go
(cd dashboard && npx --no-install tsc -b --noEmit)   # TypeScript check; CI runs it, preflight does not
cd dashboard && npx eslint src        # frontend lint
```

A hung test does not hold the run: past the hard timeout (minutes, setup and teardown included) it is failed where it waits, with the stack of every thread and the tasks of every open event loop printed to stderr first; one that does not wake for that ends its process. The limit is the ini option `hard_timeout`, default in `tests/hard_timeout.py` (`-o hard_timeout=0` turns it off; it is off under `--pdb`).

CI runs all three. Tests marked `load_sensitive` run in a CI job of their own whose failure shows but does not fail the run; local runs keep them in the suite. Each has failed on a CI runner only because the hook client got no response within its 1.5-second timeout (`timeout_after_send`); a loaded runner is the likely cause, not yet measured. `check_invariants.sh` is the gate that surprises people - it verifies things like version lockstep and doc numbers against measured reality, so a failing invariant usually means a missed sync step, not a broken build.

## Two rules that are deliberate (please do not "fix" them)

- **Hook files exist in twin copies**: `src/aiteam/hooks/` and `plugin/hooks/` must stay byte-identical (invariant I1). Edit one, copy to the other in the same commit. This is not accidental duplication.
- **No virtualenv**: four kinds of processes share one interpreter by design. Use system Python + `sys.executable`; do not introduce venv isolation.

More context on these and other deliberate decisions lives in `CLAUDE.md` and `docs/architecture.md`.

## Pull requests

- Target `master`, keep the diff focused on one concern.
- Add or update tests for behavior changes; the hook suite (`tests/test_workflow_reminder.py`) uses real temporary git repos rather than mocks - follow that pattern.
- Preflight skips a check whose lint or frontend dependencies are missing, so read its output; a successful exit alone does not prove that every check ran.
- Keep the README short: the first screen, the install steps and links. Details go into the guides in `docs/`. English is the original; each guide and the README have a Chinese mirror to update in the same change.
- Numbers in the README and the guides (tool counts, page counts) are machine-checked against measurements. Update them only with a fresh measurement, never from memory.
- Clear commit messages in English or Chinese are both fine.
