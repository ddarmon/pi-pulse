#!/usr/bin/env bash
# Ingest edited feedback companion files into memory/feedback.jsonl, then
# rebuild the recent-feedback digest (.tmp/feedback_recent.md).
#
# Usage:
#   scripts/ingest-feedback.sh           # all out/*.feedback.md (default)
#   scripts/ingest-feedback.sh --all     # explicit: all feedback files
#   scripts/ingest-feedback.sh RUN_ID    # just one run
#
# Ingest is idempotent (a run's rows are replaced, not duplicated) and
# unedited files contribute zero rows, so sweeping all files is safe.
#
# NOTE: pulse.sh does NOT call this script -- it ingests inline. Under
# launchd, uv aborts "Current directory does not exist" when invoked from
# this child script (a uv-specific quirk of the grandchild-of-launchd
# process lineage; getcwd works fine for every other tool and the cwd is
# healthy), but works when called directly from pulse.sh. This script
# remains for MANUAL/interactive use, where it works fine, to pick up edits
# immediately instead of waiting for the next run.
#
# Only out/ is authoritative. Never replace local ratings from a delivery mirror.
# This makes zero model calls -- it is pure local bookkeeping.

set -euo pipefail
umask 077
cd "$(dirname "$0")/.."

if [[ -f .env ]]; then
  # shellcheck disable=SC1091
  source .env
fi

# Cap each digest section for the daily plan-stage prior (0 = unlimited).
# An uncapped digest ballooned the plan-stage pi call (see CLAUDE.md).
FEEDBACK_DIGEST_MAX="${PI_PULSE_FEEDBACK_DIGEST_MAX:-20}"

MODE="${1:-}"

if [[ -z "$MODE" || "$MODE" == "--all" ]]; then
  shopt -s nullglob
  files=(out/*.feedback.md)
  shopt -u nullglob
  if [[ ${#files[@]} -eq 0 ]]; then
    # Nothing edited yet -- still refresh the digest so its window stays
    # current as old ratings roll off, then exit cleanly.
    uv run sources/build_feedback_digest.py --max-per-section "$FEEDBACK_DIGEST_MAX"
    echo "[ingest] no feedback files; digest refreshed."
    exit 0
  fi
  uv run sources/ingest_feedback.py --all
else
  if [[ ! -f "out/${MODE}.feedback.md" ]]; then
    echo "ERROR: out/${MODE}.feedback.md not found." >&2
    exit 1
  fi
  uv run sources/ingest_feedback.py "$MODE"
fi

uv run sources/build_feedback_digest.py --max-per-section "$FEEDBACK_DIGEST_MAX"
echo "[ingest] ledger: memory/feedback.jsonl"
echo "[ingest] digest: .tmp/feedback_recent.md"
