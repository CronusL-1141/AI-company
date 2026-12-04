#!/usr/bin/env bash
# The dependencies and environment a CI unit test job runs with, by Python version.
#
# ci-full.yml's test and python-matrix jobs and serial-diagnosis.yml all install through
# this file, so a serial run on a version differs from the parallel job on that version
# only in pytest's -n. Usage (in a job, after actions/setup-python):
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
