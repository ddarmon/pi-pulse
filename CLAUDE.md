# pi-pulse

Personalized daily Pulse brief built on Pi + Ollama Cloud. Inspired by
OpenAI's Pulse; every piece is local and replaceable. The repo is
**public** at github.com/ddarmon/pi-pulse -- which is why the
no-personal-data convention below is a hard rule and not a preference:
anything committed here is world-readable, and a force-push does not
take it back (GitHub keeps PR-referenced commits fetchable by SHA).

## Pipeline

Source-first: six stages, `3 + N` pi calls where N is the number of
card slots that survive plan, plus one lede rewrite on days a planned
card drops. Plan picks from real evidence (scout's
discovered URLs), not imagined sources, so cards rarely drop in expand.

1.  **collect** -- `sources/collect_{obsidian,sesh,anki}.py` populate
    `.tmp/{chats,sesh,anki_signals}_recent.md`.
    `sources/build_recent_pulses.py` writes `.tmp/recent_pulses.md`
    (scout and plan both read it).
    Sessions are condensed by `sources/session_excerpt.py` (see "Session
    input" below).
2.  **distill** -- `pi -p prompts/distill_context.md --no-tools
    --no-context-files --no-extensions --no-skills` reads
    the three input bundles plus `memory/interests.md` and produces a
    five-section memo at `.tmp/interests_today.md` (Active threads, Open
    questions, Persistent interests, Study reinforcement, Avoid).
3.  **scout** -- `pi -p prompts/scout_signals.md` runs with no built-in
    tools and only the in-repo `search`/`fetch` broker extension. It probes
    Brave Search per interest cluster (redacted memo bullets +
    durable-profile candidates from `interests.md`) and writes a
    structured signal sheet at `.tmp/signals_raw.md`: one entry per
    fresh primary source with `url`, `published`, `source_class`,
    `gloss`, `memo_anchor`, and `relation`
    (`memo-anchored` / `profile-adjacent` / `study-bridge`). Bounded
    by `PI_PULSE_SCOUT_MAX_INTERESTS` (default 12) and
    `PI_PULSE_SCOUT_QUERIES_PER_INTEREST` (default 2). Aggregator
    results (HN, Reddit, Twitter, link blogs) are rejected.
    `sources/filter_signals.py` first rewrites a page that wraps one
    arXiv paper (`pith.science/paper/<id>`, `alphaxiv.org/abs/<id>`) to
    `arxiv.org/abs/<id>` (`REWROTE` on stderr): a pith.science fetch
    answered 202 with no text on 2026-10-27 and cost that run its bridge
    card. It then deterministically drops signals
    whose normalized URL is in `memory/seen_urls.jsonl` (already
    surfaced) or on cooldown in `memory/unfetchable_urls.jsonl`. It also
    deduplicates within the sheet. Only repeated recent denials on distinct
    targets across runs can block a host. See `sources/source_failures.py`
    for periods and legacy classification. Scout receives active exclusions,
    the scrubbed seen ledger and optionally one valued title. The latter is
    a 30-day pilot within the existing budgets. See README for controls.
4.  **plan** -- `pi -p prompts/compose_plan.md --no-tools
    --no-context-files --no-extensions --no-skills` ranks
    scout signals into slots by ID. This stage receives recent coverage
    and the rating digest. The full seen ledger stays out of planning.
    `PI_PULSE_CARDS_{TRACKED,ADJACENT,BRIDGE,FOLLOWUP}` are
    CAPS, not targets: on slow signal days the brief shrinks rather
    than padding. Default caps 5/2/1/1. The reader-feedback digest
    (`.tmp/feedback_recent.md`) is attached as a ranking prior:
    valued topics break ties, not-valued topics are down-ranked,
    avoid-candidates need a fresh dated signal -- always within the
    quotas, never to pad. A per-thread diversity cap (at most 2 cards
    per `memo_anchor`/thread) binds before feedback steering so
    "more like this" cannot concentrate the brief onto one thread.
5.  **expand** -- `sources/split_plan.py` writes one
    `.tmp/expand/NN/slot.md` per planned card, resolving its title and URL
    by unique signal ID. A missing or contradictory source never reaches the
    manifest and is reported as a split-stage drop in
    `logs/${RUN_ID}/dropped.md`. `sources/expand_slot.sh`
    is invoked once per slot via `xargs -P
    $PI_PULSE_EXPAND_PARALLEL` (default 4). Each per-slot
    guard fetches the manifest's committed Source URL before Pi starts
    (one bounded fetch; one bounded search fallback on failure). The
    resulting `page.md` is attached to a sealed no-tools expand call,
    which writes 250–400 words for a page or 80–140 for a snippet lead.
    `finalize_cards.py` checks the rendered link, sets the planned tag and
    labels the evidence in `.tmp/expand/NN/body.md`. Drops are reported
    on stderr (`DROPPED slot=NN reason=...`) and aggregated into
    `logs/${RUN_ID}/dropped.md` -- never into the delivered brief.
6.  **deliver** -- stitch `.tmp/expand/theme.md` (lifted from plan)
    with each non-empty per-slot body into `out/${RUN_ID}.md`
    (where `RUN_ID` is `YYYY-MM-DD-HHMM`). Plan writes that theme
    sentence before expand runs, so when any planned card dropped
    (split or expand) one sealed `pi -p prompts/compose_lede.md` call
    rewrites it from the delivered cards (`.tmp/expand/cards.md`); if
    that call fails or returns something that is not one sentence of
    prose, the brief ships with no lede rather than one naming a card
    it lacks. `PI_PULSE_LEDE_{MODEL,PROVIDER,THINKING}` default to the
    plan stage's values. Then append URLs to
    `memory/seen_urls.jsonl`; record fetch-failed slots' Source URLs
    in `memory/unfetchable_urls.jsonl` via
    `sources/append_unfetchable.py` (model-emitted drops plus every
    slot that shipped snippet-grounded, since its committed source
    refused us just as surely and that failure produces no drop;
    `pi-exit-nonzero` and malformed bodies are skipped, and the step
    is skipped entirely when every slot dropped, since that usually
    means a systemic failure rather than bad URLs). Each row carries
    the `host` the fetch died at, read from `logs/${RUN_ID}/egress.log`
    rather than parsed from the URL, so a committed doi.org alias
    records the publisher behind it; render
    `out/${RUN_ID}.html` from the
    markdown via `sources/render_html.py` (pandoc preferred, Python
    `markdown` fallback, output-tree allowlist sanitizer, pinned local
    MathJax loaded only when math is detected);
    write an editable feedback companion file at
    `out/${RUN_ID}.feedback.md` via
    `sources/build_feedback_template.py` (one numbered line per
    delivered card). Only brief Markdown, HTML and assets go to
    `$PI_PULSE_DELIVERY`. Web and terminal reviewers share locked,
    per-card edits. The ingest step reads the checkout's `out/` only.

## Cost and runtime awareness

A full `./pulse.sh` run takes roughly 8--12 min and makes `3 + N` pi
calls against `kimi-k3.1-pro:cloud`, where N is the planned card count
(default cap 8). Per-card expand calls run in parallel
(`PI_PULSE_EXPAND_PARALLEL`, default 4), so wall time scales with
`max(per-card)`, not the sum. The Ollama Cloud subscription is **not**
unlimited: it has a 5-hour session cap and a weekly cap, and Kimi K3.1
Pro draws roughly 3x the quota per token that glm-5.3 does. The call
count is still not budgeted in code; one nightly run is a small share
of the weekly cap, but a burst of manual reruns is not free.
**Do not run pulse.sh speculatively**
-- only when the user explicitly asks for a test run.

## Conventions

-   **Prompt placeholders use double-brace syntax**, not `$NAME` -- see
    `prompts/compose_plan.md` for the in-file convention. Substitute
    placeholders in pulse.sh with `sed`, not `envsubst`. The launchd
    template uses the same double-brace convention.
-   **No personal data in committed files.** The repo is public, and
    machine names, tailnet addresses, local directory taxonomies, and
    deployment particulars all count -- keep them in gitignored local
    files and commit only the `.example` template. Deployment state
    belongs in `DEPLOYMENT.local.md`, not in this file. `memory/interests.md`,
    `memory/seen_urls.jsonl`, `memory/unfetchable_urls.jsonl`,
    `memory/feedback.jsonl`, `memory/private_terms.txt`, `out/`, `logs/`, `.pulse-sessions/`,
    `.env`, and `memory/interests.md.local` are all gitignored. The
    `.example` and `.template` counterparts are committed.
-   **Pi-call count is variable.** `pulse.sh` invokes `pi` for distill,
    scout, plan, and once per planned card slot in parallel expand
    (capped by `PI_PULSE_EXPAND_PARALLEL`). This is the source-first
    pipeline; there is no hard call budget in `pulse.sh`, so the
    subscription's session and weekly caps are the only limit (see Cost
    and runtime awareness).
-   **Per-stage model selection.** Each stage (distill, scout, plan,
    expand) takes independent `PI_PULSE_<STAGE>_{MODEL,PROVIDER,THINKING}`
    overrides, each falling back to the global `PI_MODEL`/`PI_PROVIDER`.
    As of 2026-11-09 the local `.env` runs **all four stages on
    `kimi-k3.1-pro:cloud`** with explicit thinking levels: scout/expand
    `low`, distill/plan `high`. A blind replay comparison against
    glm-5.3 in 2026-11 (Opus judges, both A/B orders, two replicates)
    favored Kimi on expand 64-4 and distill 15-0, mostly on faithfulness:
    glm-5.3 invented facts about the reader and the source. Plan split
    6-6, so scout and plan moved too only to keep one model across the
    pipeline. Set the thinking levels explicitly -- pi hardcodes
    `DEFAULT_THINKING_LEVEL = medium`
    whenever `--provider/--model` are passed without `--thinking`, so an
    unset stage is not an unset level. (Earlier: all four on
    `glm-5.3:cloud` from 2026-08-30; all four on
    `glm-5.2:cloud` from ~2026-06-18; before that distill+plan on
    `minimax-m3:cloud` and scout+expand on `kimi-k2.6:cloud` because kimi
    saturated the harder synthesis prompts. All four remain in the
    catalog as alternatives, so reverting is one `.env` line per stage.)
-   **GLM-5.3 cannot stop thinking, and asking it to corrupts the stage.**
    `reasoning_effort` accepts only `low|high|max` (default `max`); Z.ai's
    API answers 400 (code 1210) on anything else. Ollama does *not* reject
    `none` -- it stops opening the reasoning channel and the model's
    monologue is emitted as ordinary **answer text**. Measured 2026-08-30:
    scout with `--thinking off` (mapped to `none`) wrote **45,149 bytes of
    chain-of-thought** to stdout where a 2.4 KB signal sheet belongs; the
    same call at `low` produced a clean sheet in 10.3s with thinking
    properly separated. The corrupt output is *non-empty*, so
    `run_pi_retry`'s 0-byte guard passes it straight through to the ledger
    filter. Mitigations:
    1.  The catalog maps `off` and `minimal` to **null** on the
        `glm-5.3:cloud` entry, so `check_models.py` aborts before the first
        pi call naming the stage that asked. Never map `off` to `none` for
        this model.
    2.  `medium` is mapped to `high` rather than left out: an unmapped
        level is sent verbatim and glm-5.3's chat template falls back to
        `max`. On one 167.8k-token distill input, low 24.7s / high 48.4s /
        max 143.7s.
    3.  distill/scout/plan stay wrapped by `run_pi_retry` in `pulse.sh`,
        which retries failed, timed-out or empty calls up to `PI_PULSE_SYNTH_RETRIES`
        (default 3). glm-5.3 showed no empty completion in ~50 calls, but
        the guard costs nothing and still covers a model swap back.
-   **Why glm-5.2 was replaced (2026-08-30).** glm-5.2 is a reasoning model
    that *intermittently* (~20%, measured 2026-06-27/28) ends a heavy
    synthesis turn inside its `thinking` channel and emits **no answer
    text** -- `stopReason=stop`, `usage.output=0` -- so the stage writes 0
    bytes and the run aborts. Two of the twelve runs before the swap died
    that way (`2026-08-21`, `2026-08-30`), each burning three ~61-minute
    attempts. On glm-5.2 the fix was `PI_PULSE_SCOUT_THINKING=off`, which
    made scout stall-proof by construction and is verifiable in the run
    record: scout sessions on 08-27/28/29 carry **zero** thinking blocks.
    That property does not survive the move to glm-5.3 -- see above. The
    `glm-5.2:cloud` entry (with its working `off -> none` map) stays in the
    catalog, so reverting is one `.env` line per stage.
-   **The Pi model catalog is repo-owned.** `pulse.sh` and
    `scripts/suggest-profile.sh` render `pi-agent/models.json.template`
    (double-brace `{{OLLAMA_BASE_URL}}`, from `PI_PULSE_OLLAMA_BASE_URL`)
    into the gitignored `.pi-agent/` and export
    `PI_CODING_AGENT_DIR` so pi reads that catalog instead of
    `~/.pi/agent/models.json`. `auth.json`, `trust.json`, and
    `settings.json` are symlinked back to the real agent dir --
    **trust.json is load-bearing**: an untrusted repo makes pi prompt on
    the first tool call, which once stalled scout ~10h.
    Why: the machine-global file is rewritten by `ollama launch pi` and
    `pi update` (twice on 2026-08-26 alone), and a launcher-written entry
    carries **no `thinkingLevelMap` and no `contextWindow`**. From
    2026-08-15 to 2026-08-26 there was no `glm-5.2:cloud` entry at all:
    pi warned `Using custom model id`, passed the id through to Ollama --
    so runs *worked* -- while `PI_PULSE_SCOUT_THINKING=off` silently did
    nothing and pi assumed its 128k default against a 1M-token model.
    `sources/check_models.py` runs before the first pi call (step 0a2)
    and fails the run if any stage's model is absent, lacks a
    `contextWindow`, or asks for a thinking level the catalog would drop;
    stderr lands in `logs/${RUN_ID}/check-models.err`. `contextWindow`
    values come from Ollama itself
    (`curl -s $OLLAMA/api/show -d '{"model":"<id>"}'` ->
    `model_info.*.context_length`); glm-5.2 is 1048576, not the 262144
    that a stale entry may claim. To try a new model, add it to the
    template -- editing `~/.pi/agent/models.json` no longer affects a run.
-   **pi -> Ollama thinking plumbing (gotchas).** pi has no native Ollama
    provider; `ollama` in `models.json` is a user-defined OpenAI-compat
    provider, so pi sends the thinking level as `reasoning_effort` over
    `/v1/chat/completions` (NOT Ollama's native `/api/chat` `think`). Ollama
    maps `reasoning_effort` -> internal `Think`; valid values are
    **`high|medium|low|max|none`** (`none` => thinking off). pi's own labels
    are `off|minimal|low|medium|high|xhigh`; by default `off` is omitted (not
    sent as `none`), `xhigh` clamps to `high` (never reaches `max`), and
    **`minimal` is sent verbatim and 400s the request** -- so a `thinkingLevelMap`
    is the only way to reach `none`/`max`, and **`*_THINKING=minimal` must
    never be set** (the 400 -> 0 bytes -> aborts the run).
-   **Card quotas are caps, not targets** (except the bridge
    minimum). Plan emits fewer cards when scout returns fewer grounded
    signals. A short, fully grounded brief is the goal -- never
    invent a topic to fill a slot. The bridge slot has a minimum of
    1 to protect foundational/theoretical content from being crowded
    out by news-shaped signals on infrastructure-heavy days.
-   **One RUN_ID per invocation.** Every `pulse.sh` run owns a
    `RUN_ID` of the form `YYYY-MM-DD-HHMM` (set from the wall clock,
    or overridden via `PI_PULSE_RUN_ID` for backfill or retry).
    Output, logs, and session archives are all keyed on `RUN_ID`,
    so multiple pulses can land on the same day without clobbering
    each other. `.tmp/` is shared scratch; the lockfile
    `.tmp/.pulse.lock` rejects concurrent runs. Legacy briefs named
    `YYYY-MM-DD.md` (pre-RUN_ID) are still picked up by
    `build_recent_pulses.py`.
-   **Drop info lives in logs only.** `logs/${RUN_ID}/dropped.md`
    captures per-slot drops; the delivered brief in `out/` never
    contains a `## Dropped from this run` section.
-   **Commit messages.** Imperative subject, body explains motivation
    and surfaces what evidence drove the change. No `Co-Authored-By`
    lines (per global CLAUDE.md). No emoji.

## Session input

`collect_sesh.py` sends distill the reader's own turns plus the last
answer of each session, not a cut of the transcript. Until 2026-12-27 it
kept the first and last 2,000 characters. As sessions grew longer and
more autonomous, that kept the final answer but only about 30% of the
reader's turns, and 14% in sessions with eight or more. The bundle also
had no total limit: it reached 990 KB, and distill died on a proxy's 1
MiB request limit.

-   **The bundle has a budget** (`PI_PULSE_SESH_MAX_BYTES`, about 500 KB).
    Every session starts at full detail. Over budget, old sessions shrink
    before recent ones (`LEVELS`) and are omitted only as a last resort.
    Do not shorten by age alone: a replay that gave only the last day full
    detail lost the week's main research thread on two of four days while
    half the budget sat unused. Sessions active in the last 24 hours are
    marked for distill. With every session at full detail, blind Opus judges
    preferred the new memos to the old ones on five of six replayed days
    (10-2 over both A/B orders, one memo per arm and day). `collect-sesh.err` counts sessions at each level.
-   **Sessions in temporary folders are skipped** as tests.
-   **Antigravity (`agy`) sessions are read like the others.** Ones run by
    sesh-panel fall under the panel rule below. If a panel's file is gone,
    one participant's session is kept, and it can be the agy one. A
    conversation missing from agy's index has no known folder, so it is
    skipped with a warning.
-   **A sesh-panel question counts once.** The turns come from the
    conversation it was asked in. The answer is drawn from the peers that
    answered the last round, with equal probability, because the lead may
    be the weakest model. The draw hashes the panel and round IDs, so
    reruns and later days repeat it. `collect-sesh.err` logs each draw and
    its probability.
-   **Prompts one agent sent to another are labeled.** A session records a
    prompt typed into its terminal by another agent as if the reader wrote
    it, and no provider's metadata tells them apart. `sources/turn_origin.py`
    looks for the sending call in another session: a shell command that
    sends to an agent (`rex send`, `tmux send-keys`, `claude -p` and the
    like) up to 10 minutes before, or a call that schedules a prompt, over
    twice the window. Matching words alone are not enough. Agents save,
    quote and search for text the reader types or goes on to paste, and
    labeling the reader's own words is the costly mistake. So a heredoc
    saved to a file is ignored, a turn under ten words must be a whole
    quoted argument, and paths and URLs do not count as matching words. A
    scheduling call must hold the prompt's opening words; the rest can come
    from its session's earlier shell calls if it loads stored text. Labeled turns are kept to 160 characters and
    give way to the reader's own in long sessions. Sessions with only such
    turns are the first shortened or left out when over budget. Known gaps:
    prompts under four words, read from a file or composed by a script,
    delivered more than 10 minutes late, sent by a tool the patterns do not
    know, saved and run in one command, or whose sender is not in the
    archive yet. The reader's own turn is labeled if a sending command up
    to 10 minutes earlier, or a scheduled prompt, holds the same words.
    CLI mode skips the check. `collect-sesh.err` lists each labeled turn
    with its sender.
-   **Provider errors come from the session file.** `pi -p` can exit 0
    with empty stdout and stderr after a rejected request.
    `sources/session_error.py` recovers the message for `run_pi_retry`,
    which does not retry a 413.

## Feedback loop

Each run emits `out/${RUN_ID}.feedback.md`: one numbered line per
delivered card (card N is the Nth `## ` heading in the brief), each
prefixed with an editable mark. The reader edits the marks
(best-to-worst `[++]`/`[+]`/`[=]`/`[-]`/`[--]`, plus `[ ]`; optional
indented `note:` line) by hand
or via the interactive reviewer `scripts/review-feedback.sh` (a
zero-dependency single-keypress TUI, `sources/review_feedback.py`, that
shows each card's prose from the brief and writes marks back to the
`.feedback.md`; default queue is every unrated card across all briefs,
oldest first; pass a `RUN_ID` for one brief or `--include-rated` to
revisit). Either way, **`pulse.sh` auto-ingests on the next run** (step
1c calls
`scripts/ingest-feedback.sh --all`, sweeping every `out/*.feedback.md`),
so manual ingest is normally unnecessary. Run
`scripts/ingest-feedback.sh [RUN_ID]` by hand only to pick edits up
immediately. Ingest re-joins each rated card against the brief to
recover its title, normalized primary URL, and tag, then writes rows to
`memory/feedback.jsonl` (gitignored). Ingest is **idempotent** -- it
drops a run's existing rows before re-adding, so sweeping all files
every run is safe (unedited files contribute zero rows; already-ingested
rows are replaced, not duplicated). It then rebuilds
`.tmp/feedback_recent.md` (last 14 days, grouped valued / neutral /
not-valued / avoid-candidates) via `build_feedback_digest.py`. The
14-day window keys on each card's **delivery date** (the leading
`YYYY-MM-DD` of its `run_id`), not the rating date, so a bulk rating
session that rates months of old cards in one day does not make them
look current; the fallback is the `date` field only when `run_id` is
missing/unparseable. Digest lines with title `Dropped from this run`
(ratings against legacy briefs' dropped sections) are filtered out.
`[=]`
neutral is a distinct *rated* state (rating 0: reviewed, no strong
opinion) and produces a ledger row; `[ ]` unrated means not yet
reviewed and is skipped. The whole path makes
**zero model calls**. Note a run cannot ingest its *own* feedback file
(written at deliver, all-unrated at that point) -- today's edits are
swept up by tomorrow's run.
The digest is consumed daily by the plan stage (attached to the
compose_plan pi call as a ranking prior, with a `## Tendencies`
per-tag summary up top; pulse.sh logs a one-line census of it before
plan and guarantees a stub exists so the attachment never dangles) and
weekly by the profile-update step (below). For the daily plan path
the digest is capped at `PI_PULSE_FEEDBACK_DIGEST_MAX` rows per section
(default 20; `--max-per-section`, 0 = unlimited) -- an uncapped ~184-row
digest tripled the plan call's output and latency; `## Tendencies` is
still computed over every in-window row, not the capped subset. The
weekly profile-update path passes no cap (full digest). Unrated
(`[ ]`) cards are skipped; `[--]` does not auto-suppress a topic (the URL
is already in `seen_urls.jsonl`), it only flags an avoid-candidate --
plan may still cover such a topic when today's memo names a fresh,
dated signal, and must say so in the slot's rationale.

A third rating path is the **feedback web server**
(`scripts/feedback-server.sh` -> `sources/feedback_server.py`, stdlib
only, zero dependencies): it serves an index of briefs and each
`out/${RUN_ID}.html` with a rating bar injected under every card
(marks + one-line note), and writes edits into the same
`out/${RUN_ID}.feedback.md` grammar via `POST /api/rate` (locked,
atomic rewrite through `review_feedback.parse_feedback_file`/
`serialize_feedback` -- never a second grammar). Intended deployment is
the user's Tailscale network: set `PI_PULSE_FEEDBACK_HOST=tailscale` in
`.env` (autodetects the tailnet IPv4; default bind is `127.0.0.1`;
`PI_PULSE_FEEDBACK_PORT` default 8377) and load
`launchd/com.user.pi-pulse-feedback.plist.template` (KeepAlive) to run
it persistently. Security model: the tailnet is the auth boundary;
defense-in-depth is a client-IP allowlist (loopback + `100.64.0.0/10`
+ Tailscale IPv6 ULA -- everything else 403s even if misbound),
strict `RUN_ID` regex on every path construction, a 16 KB POST cap,
an exact same-origin check plus JSON content-type gate on rating POSTs,
and a nonce-based CSP on brief pages (nonce plus `'strict-dynamic'`,
which MathJax's lazy extension loader requires -- see Known
constraints). Only pinned local MathJax assets are served from a
fixed asset route. The server only ever writes
`out/*.feedback.md`; ingest sweeps them on the next run as usual.

**Deploying it.** The server runs under launchd as
`com.user.pi-pulse-feedback` (plist in `~/Library/LaunchAgents/`),
bound to the Tailscale IP via `PI_PULSE_FEEDBACK_HOST=tailscale` in
`.env`. Run it on the same machine as the scheduled pulse: ingest only
sweeps `out/*.feedback.md` in the checkout that generated the brief, so
ratings written anywhere else never reach the ledger. `scripts/install-feedback-server.sh` installs a stable native
wrapper at `~/Applications/Pi Pulse Feedback.app`; that app has the
Documents-folder consent needed to reach this checkout after a cold
launch. The LaunchAgent must point at the native wrapper and keep its
logs under `~/Library/Logs/pi-pulse/` -- pointing launchd directly at
the repo's bash/Python files reintroduces the post-reboot TCC failure.
KeepAlive restarts it on crash and at login -- but NOT on code change:
after editing `sources/feedback_server.py` (or `.env`), run
`launchctl kickstart -k gui/$UID/com.user.pi-pulse-feedback` or the old
code keeps serving. Never start a second instance manually while the
launchd job holds the port (EADDRINUSE crash-loop). Logs:
`~/Library/Logs/pi-pulse/feedback-server.{out,err}.log`. User-facing
setup steps live in README.md ("Rate cards from your phone").

**Scheduling it.** The daily run is installed via
`scripts/install-pulse-agent.sh` as
`com.user.pi-pulse`, pointing at the native wrapper
`~/Applications/Pi Pulse.app` (same TCC pattern as the feedback
server). The wrapper is required: pointing launchd directly at
bash/pulse.sh leaves node without Documents consent on a cold start, so
every expand guard fetch dies with EPERM and the egress audit aborts
the run. Job stdout/stderr: `~/Library/Logs/pi-pulse/pulse.{out,err}.log`
(per-run logs stay in `logs/<RUN_ID>/`). The LaunchAgent bakes in the
installing shell's PATH -- re-run the installer after node/uv/pi path
changes. `--rebuild-app` recompiles the wrapper, which changes its code
identity and re-prompts for Documents consent. Install from an
interactive login shell, never `ssh <host> './scripts/install-pulse-agent.sh'`:
a non-interactive login shell skips `.zshrc`, so a PATH entry added
there (a uv tool dir, say) is missing from the baked PATH and the job
dies at step 0a2 on `uv run check_models.py`.

**Running on a different machine than you code on.** The pipeline is
happiest on an always-on host, but the sessions worth briefing on are
made wherever you actually work. Point `PI_PULSE_SESH_ARCHIVE_ROOT` (or
`PI_PULSE_SESH_AGGREGATION_ROOT`) at a shared session tree so the
scheduled run reads those machines rather than only its own -- see
`.env.example`. Two host-level preconditions are easy to miss and fail
quietly:

-   `~/.pi/agent/trust.json` must list the checkout path. An untrusted
    repo makes pi prompt on its first tool call, which stalls the run
    with no error.
-   Anki must be synced before collect. On a host where the reviews do
    not happen, an unsynced collection reports no study activity at
    all, and the bridge slot -- which has a minimum rather than a cap --
    starves. `pulse.sh` step 0b2 syncs first, best-effort.

Which machine currently runs what is deployment state, not repo
knowledge: record it in `DEPLOYMENT.local.md` (gitignored, see
`DEPLOYMENT.example.md`).

## Profile update (weekly, automatic)

A weekly step keeps the durable profile (`memory/interests.md`) in step
with what the user has actually been doing. It was human-gated until
2026-11-08 and never ran: the profile sat unedited from 2026-07-05 while
67 memos accrued, so it now applies its own proposals.

**Where and when.** `pulse.sh` step 8b, after deliver, inline and
non-fatal: it cannot delay or sink a brief, and the next day's run reads
the updated profile. It is due on `PI_PULSE_PROFILE_UPDATE_WEEKDAY` (ISO
1-7, default 7 = Sunday) or whenever the newest `out/profile/*.json` is
more than 7 days old, which also makes the first run after install fire.
A failed attempt writes no report, so the catch-up rule retries the next
day. `PI_PULSE_PROFILE_UPDATE=0` disables it. It runs inline rather than
via `scripts/suggest-profile.sh` because of the launchd uv quirk noted at
step 1c.

**What it does.** Builds the full (uncapped) feedback digest into
`.tmp/feedback_suggest.md`, bundles the last `PI_PULSE_SUGGEST_DAYS`
(default 7) days of archived memos with it via
`sources/build_suggest_input.py` (each memo already covers 30 days of
chats), and runs one sealed no-tools `pi` call on
`prompts/suggest_profile.md` for 0--6 `ADD`/`EDIT`/`DEMOTE` proposals.
`sources/apply_updates.py --auto --evidence-input .tmp/suggest_input.md`
holds demotions, changes to `## Avoid` and unsupported proposals for review.
ADD requires citations on two dates and EDIT needs dated activity.
`sources/profile_review.py` generates `out/profile/aging.md` for `/aging`.
Targets are
matched whitespace-normalized (wrapped bullets match); a missing or
ambiguous target is reported, never guessed. The profile is snapshotted
to `memory/interests-history/` before any write, so a bad week reverts by
copying one file back.

**Edits must not narrow a bullet.** Scout uses the profile only for
interests that are *not* in today's memo, and the memo already carries
the current project state, so a profile bullet rewritten into this
week's specifics duplicates the memo and loses the breadth the profile
exists to hold. The first applied run (2026-11-15) did exactly that:
three of its four EDITs replaced a field-level interest with the design
details of a current project, one of them deleting the bullet's stated
reason for the interest. The old prompt asked for it ("sharpen an
existing bullet"). `prompts/suggest_profile.md` now requires an EDIT to
keep the target's durable scope and sends a new concrete focus to an ADD
or to an existing `Current focus:` sub-bullet. The applier treats a
nested sub-bullet as its own block, so an EDIT of a parent leaves its
sub-bullets in place and an EDIT of a sub-bullet keeps its indent. This
is a prompt rule, not a code gate: nothing rejects a narrowing EDIT, so
check the weekly diff.

**How the reader hears about it.** `out/profile/<RUN_ID>.json` records
what applied, what was left for the reader, what did not match, and the
diff. The feedback server lists every report with a change as a violet
"Profile updated" entry on its index, above that day's brief, linking to
`/profile/<RUN_ID>`. Weeks with no proposals write a report (so the
cadence counts them) but are not listed. Step 8b's one-line result is
also in the run's stdout log, and the full output in
`logs/${RUN_ID}/profile-update.log`.

**Model: `kimi-k3.1-pro:cloud` at `high`** (`PI_SUGGEST_{MODEL,PROVIDER,THINKING}`,
shared with the manual script; an explicitly empty `PI_SUGGEST_THINKING`
passes no flag). Until 2026-11-08 this stage ran `gemma4:31b-cloud`,
because kimi-k2.6 emitted ~72k chars of inline chain-of-thought on this
task and saturated pi's 16,384-token output cap. kimi-k3.1-pro does not.
Measured 2026-11-08 on one 7-day input (8 memos, 88 KB): gemma4 5s, kimi
low 29s, kimi high 45s, five clean proposals each, all of which applied.
The deciding difference is evidence: gemma4 cited every memo date for
every proposal (a thread on two days claimed seven), which no longer gets
caught once no one reads proposals before they land; Kimi's citations
tracked the memos, with one off-by-one-day overclaim. Kimi at high also
edited existing bullets where the others added near-duplicates. The
model check for this stage runs inside step 8b, so a catalog problem
skips the update rather than aborting the brief.

**Manual path.** `scripts/suggest-profile.sh [DAYS]` writes proposals to
`.tmp/profile_updates.md`; `scripts/apply-updates.sh` walks them
interactively (`y`/`n`/`q`), with `--dry-run`, `--accept-all`, or
`--auto`. Run either with stdin closed or from a terminal: `pi -p` waits
for stdin EOF, so an ssh session that leaves stdin open hangs the call
(seen 2026-11-08; launchd supplies `/dev/null`).

## Debugging a run

-   `logs/${RUN_ID}/summary.md` -- per-stage wall time, tokens, tool
    calls, web-search queries, deduped URL list. Always read this first.
-   `logs/${RUN_ID}/{distill,scout,plan,expand}.log.md` -- per-stage
    detail. `expand.log.md` concatenates per-slot session digests.
-   `logs/${RUN_ID}/dropped.md` -- which expand slots dropped and why
    (empty `(none)` on a clean run).
-   `logs/${RUN_ID}/lede.log.md` and the `- lede:` line in `summary.md`
    -- whether the brief's opening sentence is plan's (`plan`, no drops),
    was rewritten from the delivered cards (`rewritten`), or was left out
    because the rewrite failed (`omitted`).
-   `logs/${RUN_ID}/grounding.md` -- how many delivered cards came from the
    committed primary source vs the search-snippet fallback, naming each
    snippet-grounded slot. Each delivered card also carries a label.
-   `logs/${RUN_ID}/egress.log` -- append-only JSONL of every guarded
    outbound attempt; `egress.md` is the post-run invariant/provenance audit.
-   `logs/${RUN_ID}/capabilities.jsonl` -- prompt-free evidence of provider,
    model, thinking level, and security flags extracted from each exact Pi
    invocation.
-   `logs/${RUN_ID}/profile-update.log` and `out/profile/${RUN_ID}.json`
    -- the weekly profile update's full output and its report (only on
    days it was due).
-   `logs/${RUN_ID}/check-models.err` -- the preflight catalog verdict. A
    failure here aborts the run before the first pi call and names exactly
    which stage/model/thinking level the catalog cannot support.
-   `logs/${RUN_ID}/*.err` -- raw stderr from each subprocess.
-   `.pulse-sessions/${RUN_ID}/{distill,scout,plan,expand}/` -- full
    pi session JSONLs. Parse with `sources/inspect_session.py`. Expand
    has one subdirectory per slot (`expand/01/`, `expand/02/`, ...).
-   `.tmp/signals_raw.md` -- scout's structured signal sheet as the
    model emitted it; `.tmp/signals.md` -- the post-ledger-filter pool
    plan picks from. `logs/${RUN_ID}/filter-signals.err` lists each
    `FILTERED signal=... reason=...` line plus kept/total counts.
-   `.tmp/expand/NN/{slot.md,body.md,err.log}` -- per-slot plan
    fragment, card body, and stderr (including any `DROPPED` line).
-   A failed, empty or timed-out synthesis attempt gets a separate stderr
    log. Defaults are three tries with a 360-second deadline per attempt.
    A failed or timed-out expansion drops its slot after one try (240 seconds).
    The runner refuses delivery on a failed required stage, empty sheet,
    failed audit or zero valid cards.
-   `logs/<RUN_ID>/scout-feedback.json` and `delivered.json` link pilot
    assignments and signal IDs to review numbers. `delivery-seconds.txt`
    excludes weekly maintenance. The index probe is best effort.

## Known constraints

-   `kimi-k2.6:cloud` context is 262k tokens. The built-in `web_search`
    tool once returned 1.1M chars, and the former external `content.js`
    downloaded full responses before parsing. Neither is used now: the
    in-repo broker caps queries and streams response bytes under a hard
    limit before content enters model context. A **page** that exceeds
    the 2 MB cap is now truncated at it rather than refused: throwing
    cost two live runs their primary source on ordinary articles that
    were merely fat, and only `MAX_PAGE_CHARS` of extracted text ever
    reaches a model. The socket is still destroyed at exactly the cap,
    and the **search** JSON still fails hard, since a truncated payload
    would not parse.
-   **PDF sources are extracted, not fetched as text.** The broker's
    content-type allowlist admits `application/pdf` and
    `sources/brave-guard/pdf.js` recovers the text with Node's builtin
    `zlib` (no dependency): an academic PDF's prose lives in
    FlateDecode-compressed content streams, so the response bytes carry
    none of it and there is nothing a model could summarize from them.
    Inflates are capped per stream and per document (decompression
    bombs), the scanner is a single linear pass (an early regex version
    hung on binary input), and streams whose text is not mostly printable
    ASCII are dropped so images/fonts cannot leak noise into context.
    Scanned image-only PDFs are refused as having no text layer and the
    slot drops, which is correct. CID/Type0 fonts and math glyphs garble.
    Between 2026-08-08 (`519301b`) and this change the allowlist rejected
    PDFs outright, so every PDF source silently degraded to a Brave
    snippet -- the population most affected is foundational/theory
    material, historically the best-rated cards.
-   **Snippet-grounded cards are reported, not silent.** When a slot's
    primary fetch fails, `expand_slot.sh` still writes a card from the
    search-snippet fallback and records `search-fallback` in
    `.tmp/expand/NN/grounding`. That is a real quality degradation which
    produces no drop, so `pulse.sh` writes a census to
    `logs/${RUN_ID}/grounding.md`, adds a `- grounding:` line to
    `summary.md`, and logs a WARN naming each snippet-grounded slot.
    Such a slot is also written to the unfetchable ledger at deliver,
    so the refusal steers later runs instead of only being reported.
-   **One unvendored TeX macro silences a whole brief's math.**
    `vendor/mathjax/es5/tex-mml-chtml.js` ships only MathJax's default TeX
    package set. Anything outside it -- `\boldsymbol` most often, also
    `\bm`, `\cancel`, `\enclose`, `\href` -- is fetched at typeset time
    from `[tex]/extensions/<name>.js`, and a failed fetch **rejects the
    typeset promise**, so every expression on the page stays raw TeX rather
    than just the offending one. Two independent gates must both hold:
    `vendor/mathjax/es5/input/tex/extensions/` has to be vendored (it is,
    35 files, manifested in `SHA256SUMS` -- `verify_mathjax_vendor()` fails
    closed on an unmanifested *or* missing file, so tree and manifest move
    in the same commit), and the feedback server's brief CSP has to carry
    `'strict-dynamic'`, because MathJax 3.2.2 cannot stamp a nonce on the
    `<script>` it injects. Before 2026-09-01 neither held and 7 of the 20
    math-bearing briefs served math-free with no error anywhere in
    `logs/` -- the failure is browser-console-only. Regression tests:
    `test_lazy_tex_extension_is_vendored_and_served`,
    `test_brief_csp_allows_mathjax_to_inject_its_extension_loader`,
    `test_math_render_copies_lazy_tex_extensions`.
-   **Single-label hostnames are refused** by `sources/url_policy.py`
    and the broker alike. A doubled scheme
    (`https://https://arxiv.org/...`) parses as the legal host `https`;
    one reached a live manifest, DNS-failed at fetch, and silently cost
    that slot its primary source. Keep the two gates in step: a URL
    that clears the Python filter but is refused by the broker logs no
    hop-0 attempt, and the egress audit then fails the whole run.
-   Full run history is preserved by default. `PI_PULSE_RETENTION_DAYS=0`
    disables pruning; setting a positive value opts into deletion of only
    date-shaped children under `logs/` and `.pulse-sessions/`.
-   Sessions come from `sesh sessions --ungrouped` and one
    `sesh export --batch`. Do not import sesh's Python code or read its cache:
    both change without notice, while the export's lines carry a `format`
    number that is raised only when a field changes meaning or goes away.
    `BATCH_FORMAT` is the one the collector knows. Any failure of sesh as a
    whole warns, which records a `sesh` gap, and the brief goes out without
    session history.
-   `pi --session-dir` routes session JSONLs off
    `~/.pi/agent/sessions/`, which is sesh's canonical discovery path.
    Without this, today's pulse run would feed tomorrow's distill via
    `collect_sesh.py`.
-   `pulse.sh` passes `--exclude-cwd "$PWD"` to `collect_sesh.py`, which
    drops sessions whose `project_path` is the repo root or a
    descendant. This stops meta-recursion: claude-code conversations,
    `scripts/interview.sh` runs, and ad-hoc debugging done while `cd`'d
    into the repo no longer feed tomorrow's distill as an "active
    thread." Trade-off: any unrelated session you run while `cd`'d into
    this repo is also excluded.

## Working on this repo

For the current state of remaining work, read `WHATS_NEXT.md`. Confirm
the user's intent before running `pulse.sh`. Prefer editing prompts and
pipeline scripts over adding new files. Don't add features the user
hasn't asked for.
