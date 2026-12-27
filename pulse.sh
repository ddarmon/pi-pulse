#!/usr/bin/env bash
# pi-pulse entrypoint. Runs the source-first pipeline:
#   1. Collect inputs (notes / sesh / Anki) into .tmp/
#   2. Distill via Pi headless (no tools): five-section memo
#   3. Scout via Pi headless (only guarded search/fetch tools): probe
#      Brave Search per interest cluster, emit a structured signal sheet so
#      the plan stage picks from real evidence, not imagined sources.
#      sources/filter_signals.py then drops signals whose normalized
#      URL is in memory/seen_urls.jsonl or memory/unfetchable_urls.jsonl
#      (deterministic; the prompt-level ledger check is advisory only)
#   4. Plan via Pi headless (no tools): rank scout signals into
#      TRACKED / ADJACENT / BRIDGE / FOLLOWUP card slots, each with a
#      committed Source URL drawn verbatim from signals.md. The reader-
#      feedback digest (.tmp/feedback_recent.md) is attached as a
#      ranking prior; a per-thread diversity cap in the prompt keeps
#      it from concentrating the brief onto one thread.
#   5. Expand deterministically fetches each committed Source URL, then
#      invokes a no-tools Pi call PER CARD in parallel (capped by
#      PI_PULSE_EXPAND_PARALLEL) to write 250-400 words of prose.
#   6. Stitch theme + per-slot bodies into out/YYYY-MM-DD-HHMM.md, aggregate
#      drops to logs/YYYY-MM-DD-HHMM/dropped.md, append URLs to seen ledger,
#      render HTML, copy to delivery dir. If any planned card dropped, one
#      sealed Pi call first rewrites the theme sentence from the delivered
#      cards, since plan wrote it before expand ran.
#
# Card quotas are CAPS, not targets: on slow signal days the brief
# shrinks rather than padding. ChatGPT Pulse parity.
#
# Each invocation owns a RUN_ID of the form YYYY-MM-DD-HHMM. Output,
# logs, and session archives are keyed on RUN_ID so multiple pulses can
# run on the same day without clobbering each other. The shared scratch
# dir .tmp/ is guarded by a lockfile (.tmp/.pulse.lock) so concurrent
# runs fail fast.
#
# Sessions for every pi call are routed to .pulse-sessions/${RUN_ID}/
# (gitignored) so they do NOT pollute ~/.pi/agent/sessions/ and never
# feed tomorrow's distill via sesh discovery.
#
# Per-run logs land in logs/${RUN_ID}/:
#   distill.log.md  scout.log.md  plan.log.md  expand.log.md
#   egress.log  egress.md  capabilities.jsonl  dropped.md  summary.md  *.err
#   ollama.log  Endpoint readiness attempts, when a stage uses Ollama
#
# Configuration (env vars; see .env.example):
#   PI_PULSE_NOTES_DIR        Directory tree of YYYY/MM/DD/*.md notes
#   PI_PULSE_DELIVERY         Directory to copy the daily brief into
#   PI_PULSE_ANKI_SEARCH      Path to anki_search.py (optional)
#   BRAVE_API_KEY             Brave Search key read by the guarded broker from
#                             .env or the macOS Keychain (never exported to Pi)
#   PI_PULSE_RUN_ID           Override the run identifier (default:
#                             current date-time as YYYY-MM-DD-HHMM)
#   PI_PROVIDER               Pi provider (default: ollama)
#   PI_MODEL                  Pi model    (default: glm-5.2:cloud)
#   PI_PULSE_<STAGE>_MODEL    Per-stage model override (fallback: PI_MODEL)
#   PI_PULSE_<STAGE>_PROVIDER Per-stage provider override (fallback: PI_PROVIDER)
#   PI_PULSE_<STAGE>_THINKING Per-stage --thinking level (default: unset)
#                             <STAGE> in DISTILL, SCOUT, PLAN, EXPAND, LEDE
#                             (LEDE falls back to the PLAN values)
#   PI_PULSE_NOTES_SINCE      Days of notes history (default: 30)
#   PI_PULSE_SESH_SINCE       Days of sesh history  (default: 7)
#   PI_PULSE_SESH_AGGREGATION_ROOT  Directory of per-host mirrored homes to
#                             read sessions from (default: unset, i.e. this
#                             machine's own sessions)
#   PI_PULSE_SESH_ARCHIVE_ROOT  Same, for an agent archive whose layout needs
#                             a shim (mutually exclusive with the above)
#   PI_PULSE_SESH_HOSTS       Comma-separated hosts to include
#                             (default: every host available)
#   PI_PULSE_SESH_MAX_BYTES   Budget for the session bundle; the oldest
#                             sessions are shortened first (default: 500000)
#   PI_PULSE_PANEL_DIR        sesh-panel conversations; each panel counts once
#                             (default: its standard folder; empty disables)
#   PI_PULSE_PANEL_PEERS      Panel participants to draw an answer from
#                             (default: claude,codex,agy)
#   PI_PULSE_HISTORY_DAYS     Days of prior briefs for dedup (default: 7)
#   PI_PULSE_CARDS_TRACKED    Tracked card cap     (default: 5)
#   PI_PULSE_CARDS_ADJACENT   Adjacent card cap    (default: 2)
#   PI_PULSE_CARDS_BRIDGE     Bridge card cap      (default: 1)
#   PI_PULSE_CARDS_FOLLOWUP   Follow-up card cap   (default: 1; 0 disables;
#                             consumes one tracked slot)
#   PI_PULSE_SCOUT_MAX_INTERESTS        Scout breadth cap         (default: 12)
#   PI_PULSE_SCOUT_QUERIES_PER_INTEREST Scout queries per interest (default: 2)
#   PI_PULSE_EXPAND_PARALLEL  Per-slot expand concurrency (default: 4)
#   PI_PULSE_RETENTION_DAYS   Private history retention; 0 preserves all
#                             history (default: 0; positive days opt in)

set -euo pipefail
umask 077
cd "$(dirname "$0")"

# Tighten pre-existing sensitive files as well as newly created artifacts.
# (umask affects creation only.) Missing files are normal on a fresh clone.
for sensitive_file in .env memory/interests.md memory/feedback.jsonl memory/private_terms.txt; do
  [[ -e "$sensitive_file" ]] && chmod 600 "$sensitive_file"
done

# Auto-load .env if present (local-only config). Do not blanket-export it:
# model subprocesses must not inherit the Brave key or unrelated secrets.
if [[ -f .env ]]; then
  # shellcheck disable=SC1091
  source .env
fi
# These two values are consumed by deterministic collectors, not model tools.
export PI_PULSE_NOTES_DIR PI_PULSE_ANKI_SEARCH

DATE=$(date +%F)
TIME=$(date +%H%M)
RUN_ID="${PI_PULSE_RUN_ID:-${DATE}-${TIME}}"
OUT="out/${RUN_ID}.md"
SESSION_DIR=".pulse-sessions/${RUN_ID}"
LOG_DIR="logs/${RUN_ID}"
PENDING_OUT="$LOG_DIR/brief.pending.md"
export RUN_ID
PI_PROVIDER="${PI_PROVIDER:-ollama}"
PI_MODEL="${PI_MODEL:-kimi-k3.1-pro:cloud}"

# Per-stage model/provider/thinking overrides. Each falls back to the
# global PI_PROVIDER/PI_MODEL, so with nothing set the four stages all run
# on the global default (today's behavior). The recommended setup is a
# single model across all stages (e.g. glm-5.2:cloud); the override knobs
# exist so any stage can be pointed at a different model without touching
# the others. *_THINKING is empty by default (no --thinking flag passed).
# A level only reaches the provider when the repo-owned catalog below maps
# it for that model; check_models.py fails the run if a stage asks for a
# level the catalog would silently drop.
DISTILL_PROVIDER="${PI_PULSE_DISTILL_PROVIDER:-$PI_PROVIDER}"
DISTILL_MODEL="${PI_PULSE_DISTILL_MODEL:-$PI_MODEL}"
DISTILL_THINKING="${PI_PULSE_DISTILL_THINKING:-}"
SCOUT_PROVIDER="${PI_PULSE_SCOUT_PROVIDER:-$PI_PROVIDER}"
SCOUT_MODEL="${PI_PULSE_SCOUT_MODEL:-$PI_MODEL}"
SCOUT_THINKING="${PI_PULSE_SCOUT_THINKING:-}"
PLAN_PROVIDER="${PI_PULSE_PLAN_PROVIDER:-$PI_PROVIDER}"
PLAN_MODEL="${PI_PULSE_PLAN_MODEL:-$PI_MODEL}"
PLAN_THINKING="${PI_PULSE_PLAN_THINKING:-}"
EXPAND_PROVIDER="${PI_PULSE_EXPAND_PROVIDER:-$PI_PROVIDER}"
EXPAND_MODEL="${PI_PULSE_EXPAND_MODEL:-$PI_MODEL}"
EXPAND_THINKING="${PI_PULSE_EXPAND_THINKING:-}"
# The lede rewrite (step 5c2) replaces a sentence plan wrote, so it
# defaults to plan's model and level rather than the global ones.
LEDE_PROVIDER="${PI_PULSE_LEDE_PROVIDER:-$PLAN_PROVIDER}"
LEDE_MODEL="${PI_PULSE_LEDE_MODEL:-$PLAN_MODEL}"
LEDE_THINKING="${PI_PULSE_LEDE_THINKING:-$PLAN_THINKING}"
# Weekly automatic profile update (step 8b). Runs on PROFILE_UPDATE_WEEKDAY
# (ISO 1=Mon..7=Sun) or whenever the newest report is more than 7 days old.
# PI_SUGGEST_* are shared with the manual scripts/suggest-profile.sh.
PROFILE_UPDATE="${PI_PULSE_PROFILE_UPDATE:-1}"
PROFILE_UPDATE_WEEKDAY="${PI_PULSE_PROFILE_UPDATE_WEEKDAY:-7}"
SUGGEST_DAYS="${PI_PULSE_SUGGEST_DAYS:-7}"
SUGGEST_PROVIDER="${PI_SUGGEST_PROVIDER:-$PI_PROVIDER}"
SUGGEST_MODEL="${PI_SUGGEST_MODEL:-kimi-k3.1-pro:cloud}"
SUGGEST_THINKING="${PI_SUGGEST_THINKING-high}"

# Optional --thinking flags, present only when the stage's level is set.
distill_think=(); [[ -n "$DISTILL_THINKING" ]] && distill_think=(--thinking "$DISTILL_THINKING")
scout_think=();   [[ -n "$SCOUT_THINKING"   ]] && scout_think=(--thinking "$SCOUT_THINKING")
plan_think=();    [[ -n "$PLAN_THINKING"    ]] && plan_think=(--thinking "$PLAN_THINKING")
lede_think=();    [[ -n "$LEDE_THINKING"    ]] && lede_think=(--thinking "$LEDE_THINKING")
suggest_think=(); [[ -n "$SUGGEST_THINKING" ]] && suggest_think=(--thinking "$SUGGEST_THINKING")

# Repo-owned Pi model catalog. ~/.pi/agent/models.json is machine-global
# and rewritten by `ollama launch pi` / `pi update`; a launcher-written
# entry carries no thinkingLevelMap and no contextWindow, which silently
# disabled SCOUT_THINKING=off for twelve days and left Pi assuming a 128k
# window against a 1M model. Pointing PI_CODING_AGENT_DIR at a directory
# this repo renders makes the pipeline immune to that file changing.
# auth.json/trust.json/settings.json are symlinked to the real agent dir,
# so credentials, project trust (an untrusted repo prompts on the first
# tool call and stalls the run), and settings behave exactly as before.
OLLAMA_BASE_URL="${PI_PULSE_OLLAMA_BASE_URL:-http://localhost:11434/v1}"
PI_AGENT_DIR="$PWD/.pi-agent"
mkdir -p "$PI_AGENT_DIR"
sed "s|{{OLLAMA_BASE_URL}}|${OLLAMA_BASE_URL}|g" \
  pi-agent/models.json.template > "$PI_AGENT_DIR/models.json"
for shared in auth.json trust.json settings.json; do
  real="$HOME/.pi/agent/$shared"
  [[ -e "$real" ]] || continue
  [[ -L "$PI_AGENT_DIR/$shared" ]] && rm -f "$PI_AGENT_DIR/$shared"
  ln -sf "$real" "$PI_AGENT_DIR/$shared"
done
export PI_CODING_AGENT_DIR="$PI_AGENT_DIR"

# Wall-clock limit per attempt. Keep failed partial text out of later stages.
SYNTH_RETRIES="${PI_PULSE_SYNTH_RETRIES:-3}"
STAGE_TIMEOUT="${PI_PULSE_STAGE_TIMEOUT:-360}"
export PI_PULSE_EXPAND_TIMEOUT="${PI_PULSE_EXPAND_TIMEOUT:-240}"
export PI_PULSE_SCOUT_FEEDBACK="${PI_PULSE_SCOUT_FEEDBACK:-pilot}"
for limit in "$SYNTH_RETRIES" "$STAGE_TIMEOUT" "$PI_PULSE_EXPAND_TIMEOUT"; do
  if ! [[ "$limit" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: retries and timeouts must be positive integers" >&2
    exit 1
  fi
done

NOTES_SINCE="${PI_PULSE_NOTES_SINCE:-30}"
SESH_SINCE="${PI_PULSE_SESH_SINCE:-7}"
# Cross-machine session input. Both unset reproduces the single-machine
# behaviour: collect_sesh.py reads this host's own ~/.claude, ~/.codex,
# ~/.pi and so on. Point either at per-host session trees and an always-on
# box can brief on work done from a laptop that is frequently offline.
SESH_AGGREGATION_ROOT="${PI_PULSE_SESH_AGGREGATION_ROOT:-}"
SESH_ARCHIVE_ROOT="${PI_PULSE_SESH_ARCHIVE_ROOT:-}"
SESH_HOSTS="${PI_PULSE_SESH_HOSTS:-}"
if [[ -n "$SESH_AGGREGATION_ROOT" && -n "$SESH_ARCHIVE_ROOT" ]]; then
  echo "ERROR: set PI_PULSE_SESH_AGGREGATION_ROOT or PI_PULSE_SESH_ARCHIVE_ROOT, not both." >&2
  exit 1
fi
SESH_MULTI_HOST="${SESH_AGGREGATION_ROOT:-$SESH_ARCHIVE_ROOT}"
sesh_args=(--since "$SESH_SINCE" --exclude-cwd "$PWD" --max-bytes "${PI_PULSE_SESH_MAX_BYTES:-500000}")
PANEL_DIR="${PI_PULSE_PANEL_DIR-$HOME/.local/share/sesh-panel/conversations}"
if [[ -n "$PANEL_DIR" && -d "$PANEL_DIR" ]]; then
  sesh_args+=(--panel-dir "$PANEL_DIR" --panel-peers "${PI_PULSE_PANEL_PEERS:-claude,codex,agy}")
fi
if [[ -n "$SESH_MULTI_HOST" ]]; then
  if [[ -n "$SESH_AGGREGATION_ROOT" ]]; then
    sesh_args+=(--aggregation-root "$SESH_AGGREGATION_ROOT")
  else
    sesh_args+=(--archive-root "$SESH_ARCHIVE_ROOT")
  fi
  # Comma-separated in .env for symmetry with the other list knobs; the
  # collector takes one repeatable --host so an empty entry cannot become
  # a host named "".
  IFS=',' read -r -a _sesh_hosts <<< "$SESH_HOSTS"
  for _host in "${_sesh_hosts[@]}"; do
    _host="${_host// /}"
    [[ -n "$_host" ]] && sesh_args+=(--host "$_host")
  done
fi
HISTORY_DAYS="${PI_PULSE_HISTORY_DAYS:-7}"
TRACKED="${PI_PULSE_CARDS_TRACKED:-5}"
ADJACENT="${PI_PULSE_CARDS_ADJACENT:-2}"
BRIDGE="${PI_PULSE_CARDS_BRIDGE:-1}"
FOLLOWUP="${PI_PULSE_CARDS_FOLLOWUP:-1}"
SCOUT_MAX_INTERESTS="${PI_PULSE_SCOUT_MAX_INTERESTS:-12}"
SCOUT_QUERIES_PER_INTEREST="${PI_PULSE_SCOUT_QUERIES_PER_INTEREST:-2}"
EXPAND_PARALLEL="${PI_PULSE_EXPAND_PARALLEL:-4}"
RETENTION_DAYS="${PI_PULSE_RETENTION_DAYS:-0}"
BRAVE_GUARD="$PWD/sources/brave-guard"
SCOUT_EXTENSION="$BRAVE_GUARD/scout.ts"
export TRACKED ADJACENT BRIDGE FOLLOWUP
export SCOUT_MAX_INTERESTS SCOUT_QUERIES_PER_INTEREST EXPAND_PARALLEL

mkdir -p .tmp .tmp/expand out "$LOG_DIR" \
  "$SESSION_DIR/distill" "$SESSION_DIR/scout" \
  "$SESSION_DIR/plan" "$SESSION_DIR/expand"
export PI_PULSE_CAPABILITY_LOG="$PWD/$LOG_DIR/capabilities.jsonl"
if [[ -n "${PI_PULSE_DELIVERY:-}" ]]; then
  mkdir -p "$PI_PULSE_DELIVERY"
fi

log() { echo "[$(date +%H:%M:%S)] $*"; }

# Retry empty responses, nonzero exits and timeouts, retaining diagnostics.
run_pi_retry() {
  local out=$1 err=$2 label=$3; shift 3
  [[ "$1" == "--" ]] && shift
  local n=1 i session_dir="" started detail
  for (( i = 1; i < $#; i++ )); do
    if [[ "${!i}" == "--session-dir" ]]; then i=$((i + 1)); session_dir="${!i}"; fi
  done
  while (( n <= SYNTH_RETRIES )); do
    if ! python3 sources/log_capability.py "$label" -- "$@"; then
      log "ERROR: could not record ${label} capability flags"
      return 1
    fi
    local rc=0 reason="empty output"
    started=$(date +%s)
    python3 sources/run_bounded.py "$STAGE_TIMEOUT" "$@" > "$out" 2>"$err" || rc=$?
    if [[ $rc == 0 ]] && LC_ALL=C grep -q '[^[:space:]]' "$out"; then
      (( n > 1 )) && log "  ${label}: recovered on attempt ${n}/${SYNTH_RETRIES}"
      return 0
    fi
    if [[ $rc == 124 ]]; then reason="deadline exceeded"
    elif grep -qi ECONNREFUSED "$err"; then reason="connection refused"
    elif [[ $rc != 0 ]]; then reason="exit $rc"
    fi
    # Pi can exit 0 in silence after a provider error and record it only in
    # the session file.
    detail=""
    if [[ $rc != 124 && -d "$session_dir" ]]; then
      detail=$(python3 sources/session_error.py "$session_dir" "$started" || true)
    fi
    if [[ -n "$detail" ]]; then
      reason="provider error (${detail:0:200})"
      printf '%s\n' "$detail" >> "$err"
    fi
    cp "$err" "$err.attempt-$n"
    : > "$out"
    if [[ "$detail" == 413* ]]; then
      log "  ${label}: $reason; not retrying, the same request would be refused again"
      return 1
    fi
    log "  ${label}: $reason on attempt ${n}/${SYNTH_RETRIES}, see $err.attempt-$n"
    (( n < SYNTH_RETRIES )) && sleep $((n * 2))
    n=$((n + 1))
  done
  return 1
}

# Lockfile: .tmp/ is shared scratch and would corrupt under concurrent
# runs. mkdir is atomic; if it fails, surface the holder's PID/RUN_ID
# and bail. The trap clears the lock on any exit (success, error, signal).
LOCK_DIR=".tmp/.pulse.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  held=""
  if [[ -f "$LOCK_DIR/info" ]]; then
    held=" (held by $(cat "$LOCK_DIR/info"))"
  fi
  echo "ERROR: another pulse.sh run is in progress${held}." >&2
  echo "       Remove $LOCK_DIR if you are sure no run is active." >&2
  exit 1
fi
trap 'rm -rf "$LOCK_DIR"' EXIT
echo "pid=$$ run_id=${RUN_ID} started=$(date -Iseconds)" > "$LOCK_DIR/info"
if [[ -e "${OUT%.md}.feedback.md" ]]; then
  log "ERROR: rating file already exists for $RUN_ID. Choose a different run ID to preserve reviews."
  exit 1
fi
: > "$PI_PULSE_CAPABILITY_LOG"
: > "$LOG_DIR/missing-inputs.txt"
record_gap() {
  echo "$1" >> "$LOG_DIR/missing-inputs.txt"
  log "WARN: $1 signals may be incomplete"
}

# Find the newest .jsonl under a directory (recursive).
newest_session() {
  find "$1" -type f -name '*.jsonl' -print0 2>/dev/null \
    | xargs -0 ls -t 2>/dev/null \
    | head -n 1
}

run_start=$SECONDS
# 0. Sanity: make sure ollama is up. Cloud-routed models still need the
# configured gateway. Its service manager owns startup and recovery.
check_ollama() {
  local stage=$1 provider
  shift
  for provider in "$@"; do
    [[ "$provider" == ollama ]] || continue
    if python3 sources/check_ollama.py "$PI_AGENT_DIR/models.json" "$stage" \
         >>"$LOG_DIR/ollama.log" 2>&1; then
      log "Ollama ready for $stage"
      return 0
    fi
    log "Ollama unavailable for $stage. See $LOG_DIR/ollama.log"
    return 1
  done
  return 0
}

# 0a2. The catalog must actually describe every model this run uses. An
# unknown id still runs (Pi passes it through as a custom id) but loses
# its thinkingLevelMap and contextWindow, so a stage asking for
# --thinking off silently reasons anyway. Fail before the first Pi call.
if ! uv run sources/check_models.py "$PI_AGENT_DIR/models.json" \
     --require distill "$DISTILL_PROVIDER" "$DISTILL_MODEL" "$DISTILL_THINKING" \
     --require scout "$SCOUT_PROVIDER" "$SCOUT_MODEL" "$SCOUT_THINKING" \
     --require plan "$PLAN_PROVIDER" "$PLAN_MODEL" "$PLAN_THINKING" \
     --require expand "$EXPAND_PROVIDER" "$EXPAND_MODEL" "$EXPAND_THINKING" \
     --require lede "$LEDE_PROVIDER" "$LEDE_MODEL" "$LEDE_THINKING" \
     2>"$LOG_DIR/check-models.err"; then
  cat "$LOG_DIR/check-models.err" >&2
  log "ERROR: model catalog check failed; see $LOG_DIR/check-models.err"
  exit 1
fi
log "model catalog: $(basename "$PI_AGENT_DIR")/models.json verified for 5 stages"
if ! check_ollama brief "$DISTILL_PROVIDER" "$SCOUT_PROVIDER" "$PLAN_PROVIDER" "$EXPAND_PROVIDER"; then
  log "ERROR: aborting before collection because the configured Ollama endpoint is unavailable"
  exit 1
fi

# 0b. Ensure Anki is running so AnkiConnect can serve collect_anki.py.
if ! curl -sf --max-time 2 http://127.0.0.1:8765 -d '{"action":"version","version":6}' >/dev/null 2>&1; then
  log "AnkiConnect not reachable; launching Anki"
  open -g -a Anki || log "WARN: Anki launch failed"
  for _i in $(seq 1 15); do
    sleep 2
    curl -sf --max-time 2 http://127.0.0.1:8765 -d '{"action":"version","version":6}' >/dev/null 2>&1 && break
  done
  if ! curl -sf --max-time 2 http://127.0.0.1:8765 -d '{"action":"version","version":6}' >/dev/null 2>&1; then
    log "WARN: Anki did not respond after 30s"
  fi
fi

# 0b2. Pull the collection from AnkiWeb before reading it. collect_anki.py
# asks for rated:7 / added:7 / tag:leech, so on a machine that is not where
# the reviews happen a stale collection silently reports no study activity
# at all -- and the bridge slot, which has a minimum rather than a cap, is
# the one that starves. Best-effort: a sync failure is not worth an abort,
# and the collector already degrades to an empty bundle.
if curl -sf --max-time 2 http://127.0.0.1:8765 -d '{"action":"version","version":6}' >/dev/null 2>&1; then
  if curl -sf --max-time 60 http://127.0.0.1:8765 \
       -d '{"action":"sync","version":6}' 2>/dev/null \
       | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["error"] is not None)' 2>"$LOG_DIR/anki-sync.err"; then
    log "anki: synced with AnkiWeb"
  else
    log "WARN: anki sync failed, study signals may be stale"
    record_gap anki-sync
  fi
else
  record_gap anki-sync
fi

# Read promptly while AnkiConnect is available.
log "collecting anki signals"
if ! uv run sources/collect_anki.py > .tmp/anki_signals.md 2>"$LOG_DIR/collect-anki.err" \
   || [[ ! -s .tmp/anki_signals.md ]] || grep -Eq 'no Anki signal succeeded|anki_search.py not found' "$LOG_DIR/collect-anki.err"; then
  record_gap anki
fi

# 0c. The in-repo broker is the only network surface exposed to scout.
if [[ ! -x "$BRAVE_GUARD/search.js" || ! -x "$BRAVE_GUARD/content.js" \
      || ! -f "$SCOUT_EXTENSION" ]]; then
  log "ERROR: guarded search broker is incomplete at $BRAVE_GUARD"
  exit 1
fi

# 1. Collect
log "collecting notes (${NOTES_SINCE}d)"
if ! uv run sources/collect_obsidian.py --since "$NOTES_SINCE" > .tmp/chats_recent.md 2>"$LOG_DIR/collect-obsidian.err"; then
  record_gap obsidian
  log "ERROR: obsidian collector failed"
  exit 1
elif [[ ! -s .tmp/chats_recent.md ]] || grep -Eq 'WARN|ERROR|directory not found' "$LOG_DIR/collect-obsidian.err"; then
  record_gap obsidian
fi
if [[ -n "$SESH_MULTI_HOST" ]]; then
  log "collecting sesh sessions (${SESH_SINCE}d, hosts: ${SESH_HOSTS:-all available})"
else
  log "collecting sesh sessions (${SESH_SINCE}d, this machine)"
fi
sesh_start=$SECONDS
if ! uv run sources/collect_sesh.py "${sesh_args[@]}" > .tmp/sesh_recent.md 2>"$LOG_DIR/collect-sesh.err"; then
  record_gap sesh
  log "ERROR: sesh collector failed"
  exit 1
elif [[ ! -s .tmp/sesh_recent.md ]] || grep -Eq 'WARN|ERROR|directory not found' "$LOG_DIR/collect-sesh.err"; then
  record_gap sesh
fi
log "session collection finished in $((SECONDS - sesh_start))s"

# 1b. Build recent-pulses bundle (scout and plan both consume this).
# --exclude-stem skips this run's own brief if one already exists from a
# retry with the same PI_PULSE_RUN_ID, so we never self-cite.
log "building recent-pulses bundle (${HISTORY_DAYS}d, today included)"
uv run sources/build_recent_pulses.py --days "$HISTORY_DAYS" \
   --exclude-stem "$RUN_ID" \
   > .tmp/recent_pulses.md \
   2>"$LOG_DIR/build-recent.err"

# 1c. Sweep any feedback the reader has edited since prior runs into
# memory/feedback.jsonl and refresh .tmp/feedback_recent.md. Idempotent
# and zero model calls, so it is safe to run every pulse; unedited files
# contribute nothing. This run's own feedback file does not exist yet
# (it is written at deliver), so today's edits are picked up tomorrow.
# Non-fatal: feedback bookkeeping must never sink a brief.
#
# Run INLINE here rather than via scripts/ingest-feedback.sh. Under launchd,
# uv aborts "Current directory does not exist" only when invoked from that
# child script -- a uv-specific quirk of the grandchild-of-launchd process
# lineage (getcwd works fine for /bin/pwd, python3 and perl in the same
# process; the cwd is healthy). The identical uv calls work when run
# directly from pulse.sh, as the collect calls above already prove. The
# child script stays for manual/interactive use, where it works.
log "sweeping card feedback"
# A failed sweep must not silently reuse a stale digest.
printf '# Recent feedback (last 14 days)\n\n(no feedback in window)\n' > .tmp/feedback_recent.md
{
  # The web editor and the local Markdown files share one source of truth.
  shopt -s nullglob; fbfiles=(out/*.feedback.md); shopt -u nullglob
  # Cap each digest section so the plan-stage prior stays small
  # (an uncapped digest ballooned the plan pi call; see CLAUDE.md).
  if (( ${#fbfiles[@]} )); then
    uv run sources/ingest_feedback.py --all \
      && uv run sources/build_feedback_digest.py \
           --max-per-section "${PI_PULSE_FEEDBACK_DIGEST_MAX:-20}"
  else
    uv run sources/build_feedback_digest.py \
      --max-per-section "${PI_PULSE_FEEDBACK_DIGEST_MAX:-20}"
  fi
} >"$LOG_DIR/ingest-feedback.log" 2>&1 \
  || log "WARN: feedback ingest failed; see $LOG_DIR/ingest-feedback.log"

# 2. Distill (no tools)
log "distill stage: ${DISTILL_PROVIDER}/${DISTILL_MODEL}${DISTILL_THINKING:+ thinking=$DISTILL_THINKING}"
distill_start=$SECONDS
if ! run_pi_retry .tmp/interests_today.md "$LOG_DIR/distill.err" distill -- \
   env -u BRAVE_API_KEY pi -p "$(cat prompts/distill_context.md)" \
      --provider "$DISTILL_PROVIDER" --model "$DISTILL_MODEL" \
      ${distill_think[@]+"${distill_think[@]}"} \
      --no-tools --no-context-files --no-extensions --no-skills \
      --session-dir "$SESSION_DIR/distill" \
      @.tmp/chats_recent.md @.tmp/sesh_recent.md \
      @.tmp/anki_signals.md @memory/interests.md ; then
  log "ERROR: distill stage failed. See $LOG_DIR/distill.err"
  exit 1
fi
log "distill finished in $((SECONDS - distill_start))s"
distill_session=$(newest_session "$SESSION_DIR/distill")
if [[ -n "$distill_session" ]]; then
  uv run sources/inspect_session.py "$distill_session" --label "distill" \
    > "$LOG_DIR/distill.log.md"
fi

# 2b. Archive this run's memo so the weekly profile update (step 8b) has a
# per-run history to read (logs/ is gitignored and keyed on RUN_ID).
cp .tmp/interests_today.md "$LOG_DIR/memo.md"

# Web-facing stages receive only deterministic redacted copies. Keep the raw
# memo/profile for sealed local synthesis, but remove emails, absolute home
# paths, and key-shaped values from every attachment scout can inspect.
log "scrubbing private markers from web-facing context"
uv run sources/scrub_memo.py .tmp/interests_today.md \
  > .tmp/interests_web.md 2> "$LOG_DIR/scrub-memo.err"
uv run sources/scrub_memo.py memory/interests.md \
  > .tmp/interests_profile_web.md 2> "$LOG_DIR/scrub-profile.err"
uv run sources/scrub_memo.py .tmp/recent_pulses.md \
  > .tmp/recent_pulses_web.md 2> "$LOG_DIR/scrub-recent-pulses.err"
: >> memory/seen_urls.jsonl
uv run sources/scrub_memo.py memory/seen_urls.jsonl \
  > .tmp/seen_urls_web.jsonl 2> "$LOG_DIR/scrub-seen-urls.err"

python3 sources/filter_signals.py --recent-unavailable > .tmp/unavailable_raw.md
uv run sources/scrub_memo.py .tmp/unavailable_raw.md \
  > .tmp/unavailable.md 2> "$LOG_DIR/scrub-unavailable.err"
uv run sources/scout_feedback.py seed "$RUN_ID" "$LOG_DIR/scout-feedback.json" \
  > .tmp/scout_feedback.md

# 3. Scout (web search/fetch enabled): discover fresh primary sources
# per interest cluster, emit structured signals.md.
log "scout stage: ${SCOUT_PROVIDER}/${SCOUT_MODEL}${SCOUT_THINKING:+ thinking=$SCOUT_THINKING} (interests<=${SCOUT_MAX_INTERESTS} queries<=${SCOUT_QUERIES_PER_INTEREST})"
scout_start=$SECONDS
SCOUT_PROMPT=$(sed -e "s|{{SCOUT_MAX_INTERESTS}}|${SCOUT_MAX_INTERESTS}|g" \
                   -e "s|{{SCOUT_QUERIES_PER_INTEREST}}|${SCOUT_QUERIES_PER_INTEREST}|g" \
                   prompts/scout_signals.md)
if ! run_pi_retry .tmp/signals_raw.md "$LOG_DIR/scout.err" scout -- \
   env -u BRAVE_API_KEY \
      PI_PULSE_EGRESS_STAGE=scout \
      PI_PULSE_EGRESS_LOG="$PWD/$LOG_DIR/egress.log" \
      pi -p "$SCOUT_PROMPT" \
      --provider "$SCOUT_PROVIDER" --model "$SCOUT_MODEL" \
      ${scout_think[@]+"${scout_think[@]}"} \
      --no-builtin-tools --tools search,fetch \
      --extension "$SCOUT_EXTENSION" \
      --no-context-files --no-extensions --no-skills \
      --session-dir "$SESSION_DIR/scout" \
      @.tmp/interests_web.md @.tmp/interests_profile_web.md \
      @.tmp/seen_urls_web.jsonl @.tmp/recent_pulses_web.md \
      @.tmp/unavailable.md @.tmp/scout_feedback.md ; then
  log "ERROR: scout stage failed. See $LOG_DIR/scout.err"
  exit 1
fi
log "scout finished in $((SECONDS - scout_start))s"
scout_session=$(newest_session "$SESSION_DIR/scout")
if [[ -n "$scout_session" ]]; then
  uv run sources/inspect_session.py "$scout_session" --label "scout" \
    > "$LOG_DIR/scout.log.md"
fi

# 3b. Deterministic ledger filter: drop signals whose normalized URL is
# already in seen_urls.jsonl (surfaced before) or unfetchable_urls.jsonl
# (committed before but the expand fetch failed). The scout prompt asks
# the model to respect the seen ledger, but set membership over
# normalized URLs belongs in code, not in the model's head.
log "filtering signals against URL ledgers"
if ! uv run sources/filter_signals.py .tmp/signals_raw.md \
       > .tmp/signals.md 2>"$LOG_DIR/filter-signals.err"; then
  log "ERROR: filter_signals failed. See $LOG_DIR/filter-signals.err"
  exit 1
fi
uv run sources/scout_feedback.py report "$LOG_DIR/scout-feedback.json" \
  .tmp/signals_raw.md .tmp/signals.md || log "WARN: scout pilot report unavailable"
if [[ ! -s .tmp/signals.md ]]; then
  log "ERROR: every scout signal was filtered out (seen or unfetchable)."
  log "       See $LOG_DIR/filter-signals.err"
  exit 1
fi
signals_raw=$(grep -c '^## Signal ' .tmp/signals_raw.md || true)
signals_kept=$(grep -c '^## Signal ' .tmp/signals.md || true)
log "signals: ${signals_kept}/${signals_raw} kept after ledger filter"

# 4. Plan (no tools): rank scout signals into card slots with committed URLs.
# Plan also receives the reader-feedback digest (.tmp/feedback_recent.md,
# refreshed in step 1c) as a ranking prior. Log a one-line census of it so
# a run's steering input is visible in the run log and summary.
fb_census=$(python3 sources/build_feedback_digest.py --census .tmp/feedback_recent.md)
log "feedback digest: ${fb_census}"
log "plan stage: ${PLAN_PROVIDER}/${PLAN_MODEL}${PLAN_THINKING:+ thinking=$PLAN_THINKING} (caps T=${TRACKED} A=${ADJACENT} B=${BRIDGE} F=${FOLLOWUP})"
plan_start=$SECONDS
PLAN_PROMPT=$(sed -e "s|{{TRACKED}}|${TRACKED}|g" \
                  -e "s|{{ADJACENT}}|${ADJACENT}|g" \
                  -e "s|{{BRIDGE}}|${BRIDGE}|g" \
                  -e "s|{{FOLLOWUP}}|${FOLLOWUP}|g" \
                  prompts/compose_plan.md)
if ! run_pi_retry .tmp/plan.md "$LOG_DIR/plan.err" plan -- \
   env -u BRAVE_API_KEY pi -p "$PLAN_PROMPT" \
      --provider "$PLAN_PROVIDER" --model "$PLAN_MODEL" \
      ${plan_think[@]+"${plan_think[@]}"} \
      --no-tools --no-context-files --no-extensions --no-skills \
      --session-dir "$SESSION_DIR/plan" \
      @.tmp/signals.md @.tmp/interests_today.md \
      @.tmp/recent_pulses.md @.tmp/feedback_recent.md ; then
  log "ERROR: plan stage failed. See $LOG_DIR/plan.err"
  exit 1
fi
log "plan finished in $((SECONDS - plan_start))s"
plan_session=$(newest_session "$SESSION_DIR/plan")
if [[ -n "$plan_session" ]]; then
  uv run sources/inspect_session.py "$plan_session" --label "plan" \
    > "$LOG_DIR/plan.log.md"
fi

# 5. Expand (per-card parallel; deterministic broker fetch, sealed Pi).
log "splitting plan into per-slot files"
rm -rf .tmp/expand
mkdir -p .tmp/expand
MANIFEST_FILE=".tmp/expand/manifest.tsv"
if ! uv run sources/split_plan.py .tmp/plan.md .tmp/expand \
       --signals .tmp/signals.md \
       > "$MANIFEST_FILE" 2>"$LOG_DIR/split-plan.err"; then
  log "ERROR: split_plan failed. See $LOG_DIR/split-plan.err"
  exit 1
fi
SLOT_COUNT=$(wc -l < "$MANIFEST_FILE" | tr -d ' ')
if [[ "$SLOT_COUNT" -eq 0 ]]; then
  log "ERROR: split_plan produced no slots. See $LOG_DIR/split-plan.err"
  exit 1
fi

log "expand stage: ${EXPAND_PROVIDER}/${EXPAND_MODEL}${EXPAND_THINKING:+ thinking=$EXPAND_THINKING} (slots=${SLOT_COUNT} parallel=${EXPAND_PARALLEL})"
expand_start=$SECONDS
export REPO_ROOT="$PWD"
export EXPAND_DIR="$PWD/.tmp/expand"
export SESSION_DIR EXPAND_PROVIDER EXPAND_MODEL EXPAND_THINKING
export PI_PULSE_EGRESS_LOG="$PWD/$LOG_DIR/egress.log"
awk '{print $1}' "$MANIFEST_FILE" \
  | xargs -n1 -P "$EXPAND_PARALLEL" "$PWD/sources/expand_slot.sh"
cp "$MANIFEST_FILE" "$LOG_DIR/manifest.tsv"
uv run sources/finalize_cards.py .tmp/expand 2> "$LOG_DIR/finalize-cards.err"
log "expand finished in $((SECONDS - expand_start))s"

# Per-slot session logs (best effort).
: > "$LOG_DIR/expand.log.md"
while IFS=$'\t' read -r slot_id _slot_tag _slot_url; do
  sess=$(newest_session "$SESSION_DIR/expand/$slot_id")
  if [[ -n "$sess" ]]; then
    uv run sources/inspect_session.py "$sess" --label "expand[$slot_id]" \
      >> "$LOG_DIR/expand.log.md" 2>/dev/null || true
  fi
done < "$MANIFEST_FILE"

# 5b. Stitch the delivered per-slot bodies. The theme is prepended in 5c3,
# once 5c2 has had the chance to rewrite it for any dropped cards.
CARDS_FILE=".tmp/expand/cards.md"
{
  while IFS=$'\t' read -r slot_id _slot_tag _slot_url; do
    body=".tmp/expand/$slot_id/body.md"
    # A valid card body always starts with a `## ` heading. Anything
    # else -- empty, a DROPPED marker, or stray model narration like
    # "(Empty response -- slot dropped ...)" -- is a malformed/drop
    # output and must never reach the delivered brief.
    if [[ -s "$body" ]] && [[ "$(head -c 3 "$body")" == "## " ]] \
       && ! grep -q 'DROPPED slot=' "$body"; then
      cat "$body"
      echo
    fi
  done < "$MANIFEST_FILE"
} > "$CARDS_FILE"

# 5c. Aggregate dropped slots into logs (never into the delivered brief).
# Split-stage drops (plan slot whose Source URL failed verification
# against the signal sheet) come first; they never reached the manifest.
dropped_count=0
split_dropped=$(grep -c '^DROPPED ' "$LOG_DIR/split-plan.err" || true)
{
  echo "# Dropped slots ${RUN_ID}"
  echo
  if [[ "${split_dropped:-0}" -gt 0 ]]; then
    grep '^DROPPED ' "$LOG_DIR/split-plan.err" | sed 's/^DROPPED /- /'
  fi
  while IFS=$'\t' read -r slot_id slot_tag _slot_url; do
    body=".tmp/expand/$slot_id/body.md"
    err=".tmp/expand/$slot_id/err.log"
    if [[ ! -s "$body" ]] || [[ "$(head -c 3 "$body" 2>/dev/null)" != "## " ]] \
       || grep -q 'DROPPED slot=' "$body"; then
      reason=""
      if grep -qE 'DROPPED slot=' "$body" 2>/dev/null; then
        reason=$(grep -oE 'DROPPED slot=[^ ]+ reason=.*' "$body" | head -1 | sed 's/^DROPPED //')
      elif grep -qE '^DROPPED ' "$err" 2>/dev/null; then
        reason=$(grep -E '^DROPPED ' "$err" | head -1 | sed 's/^DROPPED //')
      elif [[ -s "$body" ]]; then
        reason="reason=malformed expand output (no '## ' heading); see $body"
      fi
      if [[ -z "$reason" ]]; then
        reason="unknown (no DROPPED line on stderr; see $err)"
      fi
      echo "- slot=$slot_id tag=${slot_tag} ${reason#slot=* }"
      dropped_count=$((dropped_count + 1))
    fi
  done < "$MANIFEST_FILE"
  if [[ "$dropped_count" -eq 0 && "${split_dropped:-0}" -eq 0 ]]; then
    echo "(none)"
  fi
} > "$LOG_DIR/dropped.md"
log "expand drops: ${dropped_count}/${SLOT_COUNT} (split-stage drops: ${split_dropped:-0})"

# 5c2. Re-lede a brief that lost cards. Plan wrote the theme sentence
# before expand ran, so after any drop it can name a card the brief no
# longer contains: 2026-10-27 promised three threads and delivered two.
# One sealed Pi call rewrites it from the cards actually delivered.
# Non-fatal: if the call fails or its answer does not look like a single
# lede sentence, the brief ships with no lede rather than a wrong one.
# Skipped when every slot dropped, since step 7 refuses delivery anyway.
lede_status="plan"
lede_drops=$((dropped_count + ${split_dropped:-0}))
if [[ "$lede_drops" -gt 0 && "$dropped_count" -lt "$SLOT_COUNT" ]]; then
  log "lede stage: ${LEDE_PROVIDER}/${LEDE_MODEL}${LEDE_THINKING:+ thinking=$LEDE_THINKING} (${lede_drops} planned card(s) dropped)"
  lede_start=$SECONDS
  mkdir -p "$SESSION_DIR/lede"
  lede=""
  if check_ollama lede "$LEDE_PROVIDER" \
     && run_pi_retry .tmp/expand/lede.md "$LOG_DIR/lede.err" lede -- \
     env -u BRAVE_API_KEY pi -p "$(cat prompts/compose_lede.md)" \
        --provider "$LEDE_PROVIDER" --model "$LEDE_MODEL" \
        ${lede_think[@]+"${lede_think[@]}"} \
        --no-tools --no-context-files --no-extensions --no-skills \
        --session-dir "$SESSION_DIR/lede" \
        @"$CARDS_FILE" ; then
    lede=$(tr '\n' ' ' < .tmp/expand/lede.md | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//')
  fi
  # A lede is one sentence of prose: never a heading, never a drop marker,
  # and the plan-written ones run ~150-300 chars.
  if [[ -n "$lede" && "${#lede}" -le 600 && "$lede" != \#* \
        && "$lede" != *"DROPPED slot="* ]]; then
    lede_status="rewritten"
  else
    lede=""
    lede_status="omitted"
    log "WARN: lede rewrite failed or was malformed; delivering without a lede (see $LOG_DIR/lede.err)"
  fi
  log "lede finished in $((SECONDS - lede_start))s (${lede_status})"
  lede_session=$(newest_session "$SESSION_DIR/lede")
  if [[ -n "$lede_session" ]]; then
    uv run sources/inspect_session.py "$lede_session" --label "lede" \
      > "$LOG_DIR/lede.log.md" 2>/dev/null || true
  fi
  # theme.md is `# Pulse <label>`, a blank line, then the lede paragraph.
  pulse_heading=$(head -n 1 .tmp/expand/theme.md)
  if [[ -n "$lede" ]]; then
    printf '%s\n\n%s\n' "$pulse_heading" "$lede" > .tmp/expand/theme.md
  else
    printf '%s\n' "$pulse_heading" > .tmp/expand/theme.md
  fi
fi

# 5c3. Assemble the pending brief. theme.md ends with the lede paragraph +
# a single newline; without an extra blank line, markdown renderers merge
# the first `## ...` heading into the lede paragraph as plain text.
{
  cat .tmp/expand/theme.md
  echo
  cat "$CARDS_FILE"
} > "$PENDING_OUT"

# 5d. Grounding census. A slot whose primary fetch failed still produces a
# card from the search-snippet fallback: no drop, no error, but the prose
# rests on a few snippet lines instead of the committed source. Surface it,
# because "source-first" silently stops holding otherwise.
grounding_fetch=0
grounding_fallback=0
fallback_slots=""
while IFS=$'\t' read -r slot_id _slot_tag slot_url; do
  body=".tmp/expand/$slot_id/body.md"
  # Only delivered cards matter; dropped slots are already reported above.
  [[ -s "$body" ]] && [[ "$(head -c 3 "$body" 2>/dev/null)" == "## " ]] \
    && ! grep -q 'DROPPED slot=' "$body" || continue
  if [[ "$(cat ".tmp/expand/$slot_id/grounding" 2>/dev/null)" == "search-fallback" ]]; then
    grounding_fallback=$((grounding_fallback + 1))
    fallback_slots+="- slot=$slot_id url=${slot_url}"$'\n'
  else
    grounding_fetch=$((grounding_fetch + 1))
  fi
done < "$MANIFEST_FILE"
{
  echo "# Grounding ${RUN_ID}"
  echo
  echo "- delivered cards from the committed primary source: ${grounding_fetch}"
  echo "- delivered cards from the search-snippet fallback: ${grounding_fallback}"
  if [[ -n "$fallback_slots" ]]; then
    echo
    echo "## Snippet-grounded cards"
    echo
    printf '%s' "$fallback_slots"
  fi
} > "$LOG_DIR/grounding.md"
if [[ "$grounding_fallback" -gt 0 ]]; then
  log "WARN: ${grounding_fallback}/$((grounding_fetch + grounding_fallback)) delivered cards are snippet-grounded, not source-grounded"
  log "      See $LOG_DIR/grounding.md"
else
  log "grounding: all ${grounding_fetch} delivered cards from the committed primary source"
fi

# Reproduce the security audit mechanically on every run. The report records
# code/prompt versions, actual session tool calls, and every guarded outbound
# attempt. A violation fails closed before URL ledgers or delivery are changed,
# while preserving all diagnostic artifacts.
log "auditing stage capabilities and outbound arguments"
audit_status="pass"
if ! uv run sources/audit_egress.py "$RUN_ID" \
     --manifest "$MANIFEST_FILE" --log-dir "$LOG_DIR" --session-dir "$SESSION_DIR" \
     > "$LOG_DIR/egress.md" 2> "$LOG_DIR/audit-egress.err"; then
  audit_status="FAIL"
  log "ERROR: egress audit failed; see $LOG_DIR/egress.md"
fi

# 6. Aggregate summary
{
  echo "# pi-pulse run ${RUN_ID}"
  echo
  echo "- brief: \`${OUT}\`"
  if [[ -n "${PI_PULSE_DELIVERY:-}" ]]; then
    echo "- delivery: \`${PI_PULSE_DELIVERY}/${RUN_ID}.md\`"
  fi
  echo "- session archive: \`${SESSION_DIR}/\`"
  echo "- card caps: tracked=${TRACKED} adjacent=${ADJACENT} bridge=${BRIDGE} followup=${FOLLOWUP}"
  echo "- scout caps: interests=${SCOUT_MAX_INTERESTS} queries=${SCOUT_QUERIES_PER_INTEREST}"
  echo "- signals: raw=${signals_raw} kept=${signals_kept} (ledger filter)"
  echo "- feedback digest: ${fb_census}"
  echo "- expand: slots=${SLOT_COUNT} parallel=${EXPAND_PARALLEL} drops=${dropped_count}"
  echo "- grounding: ${grounding_fetch} from primary source, ${grounding_fallback} from search fallback (\`${LOG_DIR}/grounding.md\`)"
  echo "- lede: ${lede_status}"
  echo "- security audit: ${audit_status} (\`${LOG_DIR}/egress.md\`)"
  echo
  [[ -f "$LOG_DIR/distill.log.md" ]] && cat "$LOG_DIR/distill.log.md"
  [[ -f "$LOG_DIR/scout.log.md" ]]   && cat "$LOG_DIR/scout.log.md"
  [[ -f "$LOG_DIR/plan.log.md" ]]    && cat "$LOG_DIR/plan.log.md"
  [[ -f "$LOG_DIR/expand.log.md" ]]  && cat "$LOG_DIR/expand.log.md"
  [[ -f "$LOG_DIR/lede.log.md" ]]    && cat "$LOG_DIR/lede.log.md"
  [[ -f "$LOG_DIR/egress.md" ]]      && cat "$LOG_DIR/egress.md"
} > "$LOG_DIR/summary.md"

if [[ "$audit_status" != "pass" ]]; then
  log "ERROR: refusing delivery because a security invariant failed."
  exit 1
fi

# 7. Bail if no card body landed (all slots dropped).
if [[ ! -s "$PENDING_OUT" ]] || [[ "$dropped_count" -ge "$SLOT_COUNT" ]]; then
  log "ERROR: every expand slot dropped; brief is empty."
  log "       See $LOG_DIR/dropped.md and $LOG_DIR/summary.md."
  exit 1
fi

# 8. Dedup + deliver
mv "$PENDING_OUT" "$OUT"
log "appending seen URLs"
uv run sources/append_seen.py "$OUT" >> memory/seen_urls.jsonl

# Record Source URLs of fetch-failed slots so filter_signals excludes
# them from future runs. Slots that shipped snippet-grounded count as
# fetch failures here: the card survived, but the committed source
# still refused us, and that is invisible in the drop record. The
# egress log supplies the host each fetch actually died at, which is
# what blocks a publisher that keeps refusing new URLs. This runs only
# after the all-dropped bail above: if every slot dropped, the cause is
# usually systemic (e.g. a missing BRAVE_API_KEY), and recording those
# URLs would wrongly ban good sources.
log "recording unfetchable URLs"
uv run sources/append_unfetchable.py .tmp/expand \
  --egress-log "$LOG_DIR/egress.log" \
  2>"$LOG_DIR/append-unfetchable.err" \
  >> memory/unfetchable_urls.jsonl

OUT_HTML="${OUT%.md}.html"
log "rendering HTML"
if ! uv run sources/render_html.py "$OUT" "$OUT_HTML" 2>"$LOG_DIR/render_html.err"; then
  log "WARN: html render failed; see $LOG_DIR/render_html.err"
  OUT_HTML=""
fi

# Feedback companion file: numbered card list the reader edits with
# rating marks, then ingests via scripts/ingest-feedback.sh. Generation
# is non-fatal; a failure here must not sink a delivered brief.
FEEDBACK="${OUT%.md}.feedback.md"
log "writing feedback template"
if ! uv run sources/build_feedback_template.py "$OUT" "$FEEDBACK" \
     2>"$LOG_DIR/feedback-template.err"; then
  log "WARN: feedback template failed; see $LOG_DIR/feedback-template.err"
  FEEDBACK=""
fi

if [[ -n "${PI_PULSE_DELIVERY:-}" ]]; then
  log "copying brief to $PI_PULSE_DELIVERY"
  cp "$OUT" "$PI_PULSE_DELIVERY/${RUN_ID}.md"
  if [[ -n "$OUT_HTML" && -f "$OUT_HTML" ]]; then
    cp "$OUT_HTML" "$PI_PULSE_DELIVERY/${RUN_ID}.html"
    if [[ -d out/assets/mathjax ]]; then
      mkdir -p "$PI_PULSE_DELIVERY/assets"
      cp -R out/assets/mathjax "$PI_PULSE_DELIVERY/assets/"
    fi
  fi
fi

log "delivered in $((SECONDS - run_start))s"
printf '%s\n' "$((SECONDS - run_start))" > "$LOG_DIR/delivery-seconds.txt"

python3 sources/scout_feedback.py delivered .tmp/expand "$LOG_DIR/delivered.json" \
  || log "WARN: could not record delivered card IDs"
if [[ -n "${PI_PULSE_FEEDBACK_HOST:-}" ]]; then
  if ! python3 sources/run_bounded.py 15 python3 sources/check_feedback.py \
      "$PI_PULSE_FEEDBACK_HOST" "${PI_PULSE_FEEDBACK_PORT:-8377}" "$RUN_ID" \
      > "$LOG_DIR/feedback-check.log" 2>&1; then
    : > "$LOG_DIR/feedback-check.failed"
    log "WARN: feedback index did not return this brief, see $LOG_DIR/feedback-check.log"
  fi
fi

# 8b. Weekly automatic profile update. Proposes 0-6 evidence-grounded edits
# to memory/interests.md from the last SUGGEST_DAYS days of archived memos
# plus the full feedback digest. Hold demotions, Avoid and changes lacking
# distinct dated evidence for manual review. The profile
# is snapshotted to memory/interests-history/ before any write, and
# out/profile/<RUN_ID>.json records what applied, what was left for the
# reader, and the diff; the feedback server lists it on its index page.
# Runs after deliver so it can never delay or sink a brief, and inline
# rather than via scripts/suggest-profile.sh for the launchd uv quirk
# described at step 1c. Non-fatal throughout; a failed run writes no
# report, so the catch-up rule retries it the next day.
profile_update_due() {
  python3 - "$PROFILE_UPDATE_WEEKDAY" <<'PY'
import sys
from datetime import date, datetime
from pathlib import Path

weekday = int(sys.argv[1])
dates = []
for f in Path("out/profile").glob("*.json"):
    try:
        dates.append(datetime.strptime(f.name[:10], "%Y-%m-%d").date())
    except ValueError:
        pass
today = date.today()
last = max(dates, default=None)
due = last is None or (today - last).days > 7 or (today.isoweekday() == weekday and last != today)
sys.exit(0 if due else 1)
PY
}

if [[ "$PROFILE_UPDATE" == 0 ]]; then
  log "profile update: disabled (PI_PULSE_PROFILE_UPDATE=0)"
elif [[ ! -f memory/interests.md ]]; then
  log "profile update: skipped (no memory/interests.md)"
elif profile_update_due; then
  log "profile update: ${SUGGEST_PROVIDER}/${SUGGEST_MODEL}${SUGGEST_THINKING:+ thinking=$SUGGEST_THINKING} over ${SUGGEST_DAYS}d of memos"
  mkdir -p "$SESSION_DIR/suggest" out/profile
  {
    uv run sources/check_models.py "$PI_AGENT_DIR/models.json" \
      --require suggest "$SUGGEST_PROVIDER" "$SUGGEST_MODEL" "$SUGGEST_THINKING" \
    && check_ollama suggest "$SUGGEST_PROVIDER" \
    && uv run sources/build_feedback_digest.py --max-per-section 0 \
         --out .tmp/feedback_suggest.md \
    && uv run sources/build_suggest_input.py --days "$SUGGEST_DAYS" \
         --digest .tmp/feedback_suggest.md \
    && run_pi_retry .tmp/profile_updates.md "$LOG_DIR/suggest.err" suggest -- \
         env -u BRAVE_API_KEY pi -p "$(sed -e "s|{{DAYS}}|${SUGGEST_DAYS}|g" prompts/suggest_profile.md)" \
           --provider "$SUGGEST_PROVIDER" --model "$SUGGEST_MODEL" \
           ${suggest_think[@]+"${suggest_think[@]}"} \
           --no-tools --no-context-files --no-extensions --no-skills \
           --session-dir "$SESSION_DIR/suggest" \
           @memory/interests.md @.tmp/suggest_input.md \
    && uv run sources/apply_updates.py --auto --evidence-input .tmp/suggest_input.md \
         --proposals .tmp/profile_updates.md \
         --report "out/profile/${RUN_ID}.json" \
         --run-id "$RUN_ID" --model "$SUGGEST_MODEL"
  } > "$LOG_DIR/profile-update.log" 2>&1 </dev/null \
    && log "profile update: $(python3 -c 'import json,sys; r=json.load(open(sys.argv[1])); print(len(r["applied"]), "applied,", len(r["left_for_reader"]), "left for you,", len(r["unmatched"]), "unmatched")' "out/profile/${RUN_ID}.json" 2>/dev/null || echo "done") (see $LOG_DIR/profile-update.log)" \
    || log "WARN: profile update failed; see $LOG_DIR/profile-update.log"
  python3 sources/profile_review.py >> "$LOG_DIR/profile-update.log" 2>&1 \
    || log "WARN: profile review failed, see $LOG_DIR/profile-update.log"
else
  log "profile update: not due"
fi

# Private model transcripts and per-run memos/logs are useful for debugging,
# but should not accumulate forever. Pruning is constrained to date-shaped
# children under these two roots; delivered briefs remain untouched.
if [[ "$RETENTION_DAYS" == 0 ]]; then
  log "retention pruning disabled; preserving full run history"
elif [[ "$RETENTION_DAYS" =~ ^[1-9][0-9]*$ ]]; then
  log "pruning private run history older than ${RETENTION_DAYS}d"
  uv run sources/prune_history.py --days "$RETENTION_DAYS" --exclude "$RUN_ID" \
    > "$LOG_DIR/retention.log" 2>&1 \
    || log "WARN: retention prune failed; see $LOG_DIR/retention.log"
else
  log "WARN: invalid PI_PULSE_RETENTION_DAYS=$RETENTION_DAYS; preserving history"
fi

log "done: $OUT"
log "summary: $LOG_DIR/summary.md"
