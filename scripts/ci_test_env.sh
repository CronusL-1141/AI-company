#!/usr/bin/env bash
# The dependencies and environment a CI unit test job runs with, by Python version.
#
# ci-full.yml's test, python-matrix and load-sensitive jobs and serial-diagnosis.yml all
# install through this file, so a serial run on a version differs from the parallel jobs
# on that version only in how pytest runs: -n, and the parallel jobs' split of the
# load_sensitive tests into a job of their own. Usage (in a job, after actions/setup-python):
#   bash scripts/ci_test_env.sh <python-version as the job gave it>
set -euo pipefail

version="${1:?usage: ci_test_env.sh <python-version>}"
pip install -e ".[dev]"
# 3.12 is the main test job's version. It adds the optional LangGraph dependencies (best
# effort) and makes the sdist build tests fail, not skip, without hatchling (which
# comes with the dev extra); the other versions run the dev extra alone.
if [ "$version" = "3.12" ]; then
  pip install langgraph langchain-anthropic langchain-core || true
  echo "AITEAM_REQUIRE_HATCHLING=1" >> "${GITHUB_ENV:?run inside GitHub Actions}"
fi
