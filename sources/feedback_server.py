#!/usr/bin/env python3
"""Minimal stdlib web server for rating pulse briefs from any tailnet device.

Serves the already-rendered `out/*.html` briefs with an injected rating
widget and writes marks back into `out/{RUN_ID}.feedback.md` using the
exact grammar `review_feedback.py` / `ingest_feedback.py` already speak.
The markdown feedback files stay the single source of truth: the next
`pulse.sh` run sweeps them via `scripts/ingest-feedback.sh --all`
unchanged, so this server needs (and has) no ingest logic of its own.

Security posture
----------------
Transport security and authentication come from the Tailscale network
boundary: bind to the machine's tailnet IP (`--host tailscale`) and only
devices on your tailnet can reach the port at all, over WireGuard.
The server adds defense-in-depth on top:

* Per-request client-IP allowlist (`ip_allowed`): only loopback
  (127.0.0.0/8, ::1) and Tailscale addresses (CGNAT 100.64.0.0/10,
  IPv6 fd7a:115c:a1e0::/48) are served; anything else gets 403. This
  protects against an accidental `0.0.0.0` or LAN-interface binding.
* `RUN_ID` is validated against a strict regex and is the ONLY request
  data ever interpolated into a filesystem path -- paths are always
  constructed as `out_dir / f"{run_id}.html"` etc., never from raw
  request paths, and there is no generic static-file serving.
* Writes are confined to `out/*.feedback.md`, applied under a lock via
  parse -> mutate -> serialize -> atomic replace. POST bodies are
  capped at 16 KB.
* `Cache-Control: no-store` and `X-Content-Type-Options: nosniff` on
  every response; brief scripts receive a per-response nonce and run
  under a strict CSP.
* Rating writes require JSON and reject a foreign browser Origin before
  reading the request body.
* `/profile/<RUN_ID>` renders `out/profile/<RUN_ID>.json` (the weekly
  profile-update report) read-only; every model-written string in it is
  HTML-escaped and the page carries the script-free index CSP.
* No shell-outs except the optional `tailscale ip -4` lookup at startup.

Usage:
    feedback_server.py [--host HOST|tailscale] [--port PORT] [--out-dir DIR]

Env fallbacks: PI_PULSE_FEEDBACK_HOST (default 127.0.0.1),
PI_PULSE_FEEDBACK_PORT (default 8377). Makes zero model calls.
"""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
from datetime import date, datetime, timedelta
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from render_html import MATHJAX, MATHJAX_NONCE_TOKEN, MATHJAX_VENDOR_DIR, verify_mathjax_vendor
from ingest_feedback import REASONS
from review_feedback import VALID_MARKS, apply_rating, parse_feedback_file, set_mark

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = REPO_ROOT / "out"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8377

RUN_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(-\d{4})?$")
MAX_BODY_BYTES = 16 * 1024
MAX_NOTE_CHARS = 500

# Loopback plus the ranges Tailscale hands out (IPv4 CGNAT and its fixed
# IPv6 /48). A request from any other address -- e.g. after an accidental
# 0.0.0.0 binding exposes the port to the LAN -- is refused outright.
ALLOWED_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)

# --- pure helpers (unit-testable) --------------------------------------


def ip_allowed(addr: str) -> bool:
    """True iff addr is loopback or a Tailscale address."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])  # strip zone id
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 -> 127.0.0.1
    return any(ip in net for net in ALLOWED_NETS)


def valid_run_id(run_id: str) -> bool:
    return bool(RUN_ID_RE.match(run_id))


def clean_note(raw: str) -> str:
    """Collapse whitespace (killing newlines, which would break the
    one-line `note:` grammar) and strip."""
    return " ".join(raw.split())


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def allowed_origin_hosts(bind_host: str, extra_hosts: str | None = None) -> frozenset[str]:
    """Hostnames that count as this server's own origin.

    The bind address itself, loopback aliases when bound to loopback, and
    any comma-separated extras (e.g. a MagicDNS name) the operator opted
    into via PI_PULSE_FEEDBACK_ALLOWED_HOSTS.
    """
    hosts = {bind_host.rstrip(".").lower()}
    if hosts & LOOPBACK_HOSTS:
        hosts |= LOOPBACK_HOSTS
    for name in (extra_hosts or "").split(","):
        name = name.strip().rstrip(".").lower()
        if name:
            hosts.add(name)
    return frozenset(hosts)


def origin_allowed(origin: str | None, allowed_hosts: frozenset[str], port: int) -> bool:
    """True for no Origin (non-browser clients) or an Origin naming this
    server's own configured identity.

    The Origin is compared against the *configured bind host*, never the
    client-supplied Host header: trusting Host lets a DNS-rebinding page
    (an attacker name resolving to this server's IP) present a matching
    Origin/Host pair and drive the API cross-origin.
    """
    if origin is None:
        return True
    if origin == "null":
        return False
    try:
        parsed_origin = urlsplit(origin)
        origin_port = parsed_origin.port or (443 if parsed_origin.scheme == "https" else 80)
    except ValueError:
        return False
    if parsed_origin.scheme not in {"http", "https"}:
        return False
    if parsed_origin.username or parsed_origin.password:
        return False
    if parsed_origin.path not in {"", "/"} or parsed_origin.query or parsed_origin.fragment:
        return False
    hostname = (parsed_origin.hostname or "").rstrip(".").lower()
    return hostname in allowed_hosts and origin_port == port


def input_warnings(log_dir: Path) -> list[str]:
    """Display fixed labels only. Old runs may have only Anki stderr."""
    try:
        missing = set((log_dir / "missing-inputs.txt").read_text().split())
    except OSError:
        missing = set()
    labels = {"anki": "Anki", "sesh": "sessions", "obsidian": "notes"}
    warnings = [f"Missing {name}" for key, name in labels.items() if key in missing]
    if "anki-sync" in missing:
        warnings.append("Anki sync failed")
    if (log_dir / "feedback-check.failed").exists():
        warnings.append("Index unavailable at delivery")
    if "anki" not in missing:
        try:
            err = (log_dir / "collect-anki.err").read_text(errors="replace").lower()
        except OSError:
            err = ""
        if "no anki signal succeeded" in err or "anki_search.py not found" in err:
            warnings.append("Missing Anki")
        elif "warn" in err or "error" in err or "failed" in err:
            warnings.append("Check Anki")
    return warnings


def discover_runs(out_dir: Path) -> list[dict]:
    """Return run counts, queue entries and input warnings, newest first."""
    runs: list[dict] = []
    for fb in sorted(out_dir.glob("*.feedback.md"), reverse=True):
        if "_backup" in fb.name:
            continue
        run_id = fb.name[: -len(".feedback.md")]
        if not valid_run_id(run_id):
            continue
        _, entries = parse_feedback_file(fb.read_text(errors="replace"))
        available = (out_dir / f"{run_id}.html").is_file()
        warnings = input_warnings(out_dir.parent / "logs" / run_id)
        if not available:
            warnings.append("Missing HTML")
        runs.append(
            {
                "run_id": run_id,
                "total": len(entries),
                "available": available,
                "warnings": warnings,
                "pending": [e["num"] for e in entries if not e["mark"] and available],
                "saved": [e for e in entries if e.get("saved")],
                "rated": sum(1 for e in entries if e["mark"]),
            }
        )
    return runs


PROFILE_DIRNAME = "profile"


def load_profile_report(out_dir: Path, run_id: str) -> dict | None:
    """The weekly profile-update report for run_id, or None.

    Callers validate run_id first; that regex is what keeps the path
    below inside out/profile/.
    """
    path = out_dir / PROFILE_DIRNAME / f"{run_id}.json"
    try:
        report = json.loads(path.read_text(errors="replace"))
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def discover_profile_updates(out_dir: Path) -> list[dict]:
    """[{run_id, applied, left, unmatched}] newest-first, changes only.

    A week with no proposals writes a report (so the weekly cadence
    counts it) but has nothing to tell the reader, so it is not listed.
    """
    updates: list[dict] = []
    for f in sorted((out_dir / PROFILE_DIRNAME).glob("*.json"), reverse=True):
        run_id = f.name[: -len(".json")]
        if not valid_run_id(run_id):
            continue
        report = load_profile_report(out_dir, run_id)
        if report is None:
            continue
        counts = {
            "applied": len(report.get("applied") or []),
            "left": len(report.get("left_for_reader") or []),
            "unmatched": len(report.get("unmatched") or []),
        }
        if any(counts.values()):
            updates.append({"run_id": run_id, **counts})
    return updates


def resolve_tailscale_ip() -> str:
    """Autodetect this machine's Tailscale IPv4 (for --host tailscale)."""
    candidates = (
        ["tailscale", "ip", "-4"],
        ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4"],
    )
    for cmd in candidates:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        ip = proc.stdout.strip().splitlines()[0].strip() if proc.stdout.strip() else ""
        if proc.returncode == 0 and ip:
            return ip
    raise SystemExit(
        "ERROR: could not autodetect a Tailscale IPv4 address. Tried "
        "`tailscale ip -4` on PATH and the Tailscale.app CLI. Is "
        "Tailscale installed and connected? (Or pass an explicit --host.)"
    )


def resolve_tailscale_dns_name() -> str | None:
    """This machine's own MagicDNS name, if available.

    Browsers reaching the server via http://<machine-tailnet-name>:PORT/
    send that name in the Origin header, so it must count as the server's
    own identity for the rating API's origin check. Returns the fully
    qualified MagicDNS name; see magicdns_aliases() for the bare-label
    form a browser sends when the tailnet is in the DNS search path.
    """
    candidates = (
        ["tailscale", "status", "--json"],
        ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "status", "--json"],
    )
    for cmd in candidates:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            name = json.loads(proc.stdout).get("Self", {}).get("DNSName", "")
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, AttributeError):
            continue
        if proc.returncode == 0 and isinstance(name, str) and name.strip():
            return name.strip().rstrip(".")
    return None


def magicdns_aliases(dns_name: str) -> list[str]:
    """Every hostname a browser may put in Origin for this MagicDNS name.

    The tailnet is in the DNS search path, so the bare machine label
    (`myhost`) resolves to the same host as the fully
    qualified name and is what a browser sends in Origin when the URL was
    typed short. Both name the server itself, so both must count as its
    own identity -- otherwise the page loads and only the rating POST
    403s ("bad origin").
    """
    name = dns_name.strip().rstrip(".").lower()
    if not name:
        return []
    label = name.split(".", 1)[0]
    return [name] if label == name else [name, label]


# --- HTML generation ----------------------------------------------------

INDEX_CSS = """
pre.aging { white-space:pre-wrap; overflow-wrap:anywhere; }
:root { --fg:#1a1a1a; --bg:#fafaf7; --muted:#555; --link:#0a58ca;
        --card:#ffffff; --rule:#d8d4cc; --hot:#b45309;
        --prof:#6d28d9; --prof-bg:#f3eefe; }
@media (prefers-color-scheme: dark) {
  :root { --fg:#e7e3da; --bg:#1c1b18; --muted:#a8a39a; --link:#7fb3ff;
          --card:#26241f; --rule:#3a3733; --hot:#f0a350;
          --prof:#b9a2ff; --prof-bg:#2a2438; }
}
* { box-sizing: border-box; }
body { margin:0; padding:1.5rem 1rem 4rem; color:var(--fg); background:var(--bg);
  font:17px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width:38rem; margin:0 auto; }
h1 { font-size:1.4rem; margin:0 0 1rem; }
a.run { display:flex; justify-content:space-between; align-items:baseline; gap:1rem;
  padding:0.9rem 1rem; margin:0.5rem 0; border:1px solid var(--rule); border-radius:10px;
  background:var(--card); color:var(--link); text-decoration:none; font-size:1.05rem; }
a.run .counts { color:var(--muted); font-size:0.9rem; white-space:nowrap; }
a.run.unrated { border-color:var(--hot); }
a.run.unrated .counts { color:var(--hot); font-weight:600; }
a.profile { display:block; padding:0.9rem 1rem; margin:0.5rem 0;
  border:2px solid var(--prof); border-left-width:8px; border-radius:10px;
  background:var(--prof-bg); color:var(--fg); text-decoration:none; }
a.profile .tag { display:block; color:var(--prof); font-weight:700; font-size:0.8rem;
  letter-spacing:0.06em; text-transform:uppercase; }
a.profile .what { display:flex; justify-content:space-between; gap:1rem; align-items:baseline;
  font-size:1.05rem; }
a.profile .counts { color:var(--fg); font-size:0.9rem; white-space:nowrap; }
a.profile .counts b { color:var(--prof); }
pre { white-space:pre-wrap; overflow-wrap:anywhere; }
small, [role=alert] { color:var(--hot); }
p.empty { color:var(--muted); }
""".strip()

PROFILE_CSS = """
main { max-width:44rem; }
nav a { color:var(--link); text-decoration:none; }
h2 { font-size:1.1rem; margin:1.6rem 0 0.5rem; }
p.meta { color:var(--muted); margin:0 0 1rem; font-size:0.9rem; }
div.item { border:1px solid var(--rule); border-radius:10px; background:var(--card);
  padding:0.8rem 1rem; margin:0.5rem 0; }
div.item.left { border-color:var(--prof); border-width:2px; }
div.item .kind { font-weight:700; color:var(--prof); font-size:0.85rem; }
div.item .sec { color:var(--muted); font-size:0.85rem; }
div.item p { margin:0.4rem 0; }
div.item .was { color:var(--muted); text-decoration:line-through; }
div.item .why, div.item .ev { color:var(--muted); font-size:0.9rem; }
pre.diff { overflow-x:auto; padding:0.8rem; border:1px solid var(--rule); border-radius:10px;
  background:var(--card); font-size:0.8rem; line-height:1.4; white-space:pre; }
pre.diff .add { color:#15803d; } pre.diff .del { color:#b91c1c; }
@media (prefers-color-scheme: dark) {
  pre.diff .add { color:#6ee7a0; } pre.diff .del { color:#fca5a5; }
}
""".strip()


def _profile_counts(u: dict) -> str:
    parts = [f"<b>{u['applied']}</b> applied"] if u["applied"] else []
    if u["left"]:
        parts.append(f"<b>{u['left']}</b> need you")
    if u["unmatched"]:
        parts.append(f"{u['unmatched']} unmatched")
    return " &middot; ".join(parts)


def review_queue(runs: list[dict], older: bool = False) -> list[dict]:
    """Keep an old, unfinished backlog out of the current review queue."""
    dated = []
    for run in runs:
        try:
            dated.append((date.fromisoformat(run["run_id"][:10]), run))
        except ValueError:
            continue
    if not dated:
        return []
    cutoff = max(day for day, _ in dated) - timedelta(days=29)
    return [run for day, run in dated if (day < cutoff) == older]


def next_card(runs: list[dict], older: bool = False) -> str | None:
    for run in reversed(review_queue(runs, older)):
        if run["pending"]:
            url = f'/brief/{run["run_id"]}?card={run["pending"][0]}'
            return url + ("&older=1" if older else "")
    return None


def list_page(title: str, content: str) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>{INDEX_CSS}</style></head>
<body><main><a class="run" href="/">All briefs</a>
<h1>{title}</h1>{content}</main></body></html>"""


def saved_page(runs: list[dict]) -> str:
    links = []
    for run in runs:
        for entry in run["saved"]:
            rid = run["run_id"]
            title = html.escape(entry["title"])
            links.append(f'<a class="run" href="/brief/{rid}?card={entry["num"]}">'
                         f'<span>{title}<br><small>{rid}</small></span></a>')
    return list_page("Saved for later", "".join(links) or "<p>No saved cards.</p>")


def index_html(runs: list[dict], profile_updates: list[dict] | None = None,
               *, aging=False, now=None) -> str:
    now = now or datetime.now()
    links = []
    if now.hour >= 6 and not any(
        r["run_id"][:10] == now.date().isoformat() and r.get("available") for r in runs
    ):
        links.append('<p role="alert">Missing today’s brief. Expected by 06:00 local time.</p>')
    pending = sum(len(r.get("pending", [])) for r in review_queue(runs))
    backlog = sum(len(r.get("pending", [])) for r in review_queue(runs, older=True))
    saved = sum(len(r.get("saved", [])) for r in runs)
    if pending:
        links.append(f'<a class="run unrated" href="/next">Resume review ({pending} unrated)</a>')
    if backlog:
        links.append(f'<a class="run" href="/next?older=1">Older cards ({backlog} unrated)</a>')
    links.append(f'<a class="run" href="/saved">Saved for later ({saved})</a>')
    if aging:
        links.append('<a class="run" href="/aging">Review aging interests</a>')
    # (run_id, rank, html): a profile update is written after its run's
    # brief is delivered, so for the same RUN_ID it sorts above the brief.
    rows: list[tuple[str, int, str]] = []
    for r in runs:
        rid = html.escape(r["run_id"])
        unrated = r["total"] - r["rated"]
        cls = "run unrated" if unrated else "run"
        counts = f"{unrated} unrated" if unrated else "all rated"
        warnings = "".join(f'<br><small>{html.escape(msg)}</small>' for msg in r.get("warnings", []))
        rows.append(
            (
                r["run_id"],
                0,
                f'<a class="{cls}" href="/brief/{rid}"><span>{rid}{warnings}</span>'
                f'<span class="counts">{r["total"]} cards &middot; {counts}</span></a>',
            )
        )
    for u in profile_updates or []:
        rid = html.escape(u["run_id"])
        rows.append(
            (
                u["run_id"],
                1,
                f'<a class="profile" href="/profile/{rid}"><span class="tag">Profile updated</span>'
                f'<span class="what"><span>{rid}</span>'
                f'<span class="counts">{_profile_counts(u)}</span></span></a>',
            )
        )
    rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
    items = [row[2] for row in rows]
    body = "\n".join(items) if items else '<p class="empty">No feedback files found.</p>'
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>pi-pulse feedback</title>
<style>
{INDEX_CSS}
</style>
</head>
<body>
<main>
<h1>pi-pulse feedback</h1>
{"".join(links)}
{body}
</main>
</body>
</html>
"""


def _item_html(p: dict, cls: str, note: str = "") -> str:
    def esc(key: str) -> str:
        return html.escape(str(p.get(key) or ""))

    kind = esc("type") or "?"
    parts = [f'<div class="{cls}">', f'<span class="kind">{kind}</span> <span class="sec">{esc("section")}</span>']
    if p.get("target") and kind in ("EDIT", "DEMOTE"):
        parts.append(f'<p class="was">{esc("target")}</p>')
    if p.get("text") and kind != "DEMOTE":
        parts.append(f"<p>{esc('text')}</p>")
    if p.get("rationale"):
        parts.append(f'<p class="why">{esc("rationale")}</p>')
    if p.get("evidence"):
        parts.append(f'<p class="ev">Evidence: {esc("evidence")}</p>')
    if note:
        parts.append(f'<p class="why">{html.escape(note)}</p>')
    parts.append("</div>")
    return "\n".join(parts)


def _diff_html(diff: str) -> str:
    out = []
    for line in diff.splitlines():
        esc = html.escape(line)
        if line.startswith("+") and not line.startswith("+++"):
            out.append(f'<span class="add">{esc}</span>')
        elif line.startswith("-") and not line.startswith("---"):
            out.append(f'<span class="del">{esc}</span>')
        else:
            out.append(esc)
    return "\n".join(out)


def profile_html(run_id: str, report: dict) -> str:
    rid = html.escape(run_id)
    applied = report.get("applied") or []
    left = report.get("left_for_reader") or []
    unmatched = report.get("unmatched") or []
    sections: list[str] = []
    if left:
        sections.append("<h2>Needs you</h2>")
        sections.append(
            "<p>These proposals require review. Demotions and edits to <code>## Avoid</code> always require a manual change. "
            "To accept one, edit <code>memory/interests.md</code> yourself.</p>"
        )
        sections.extend(_item_html(p, "item left", str(p.get("reason") or "")) for p in left)
    if applied:
        sections.append(f"<h2>Applied ({len(applied)})</h2>")
        sections.extend(_item_html(p, "item") for p in applied)
    if unmatched:
        sections.append(f"<h2>Not applied ({len(unmatched)})</h2>")
        sections.extend(_item_html(p, "item", str(p.get("reason") or "")) for p in unmatched)
    if not sections:
        sections.append('<p class="empty">No proposals this week: the profile is current.</p>')
    diff = str(report.get("diff") or "")
    if diff:
        sections.append("<h2>Diff</h2>")
        sections.append(f'<pre class="diff">{_diff_html(diff)}</pre>')
    snapshot = str(report.get("snapshot") or "")
    if snapshot:
        sections.append(
            f'<p class="meta">Previous version saved as <code>{html.escape(snapshot)}</code>; '
            "copy it back over <code>memory/interests.md</code> to undo this week.</p>"
        )
    model = html.escape(str(report.get("model") or "unknown model"))
    body = "\n".join(sections)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Profile update {rid}</title>
<style>
{INDEX_CSS}
{PROFILE_CSS}
</style>
</head>
<body>
<main>
<nav><a href="/">&larr; all briefs</a></nav>
<h1>Profile update {rid}</h1>
<p class="meta">Weekly automatic update of <code>memory/interests.md</code>, proposed by {model}.</p>
{body}
</main>
</body>
</html>
"""


WIDGET_CSS = """
h2 { scroll-margin-top:4rem; }
.pulse-rate [hidden], .pulse-note[hidden] { display:none; }
.pulse-rate select { max-width:100%; min-height:2.6rem; font-size:1rem; }
body { padding-top: 3.2rem !important; }
#pulse-topbar { position:fixed; top:0; left:0; right:0; z-index:1000;
  display:flex; justify-content:space-between; align-items:center;
  padding:0.5rem 0.6rem; gap:0.3rem; font-size:clamp(0.78rem, 3.9vw, 0.95rem);
  background:#eee8db; color:#1a1a1a; border-bottom:1px solid #d8d4cc; }
#pulse-topbar a { color:#0a58ca; text-decoration:none; padding:0.3rem 0; }
@media (prefers-color-scheme: dark) {
  #pulse-topbar { background:#2a2723; color:#e7e3da; border-color:#3a3733; }
  #pulse-topbar a { color:#7fb3ff; }
}
.pulse-rate { display:flex; flex-wrap:wrap; gap:0.4rem; align-items:center;
  margin:0.5rem 0 0.8rem; }
.pulse-rate button { min-width:2.8rem; min-height:2.6rem; padding:0.3rem 0.6rem;
  font-size:1rem; border:1px solid #8888; border-radius:8px;
  background:transparent; color:inherit; cursor:pointer; }
.pulse-rate button.on { background:#0a58ca; border-color:#0a58ca; color:#fff; }
.pulse-status { font-size:0.85rem; opacity:0.8; }
.pulse-note { display:flex; gap:0.4rem; margin:0 0 0.8rem; }
.pulse-note input { flex:1; min-height:2.4rem; padding:0.3rem 0.6rem;
  font-size:1rem; border:1px solid #8888; border-radius:8px;
  background:transparent; color:inherit; }
.pulse-note button { min-height:2.4rem; padding:0.3rem 0.8rem; font-size:1rem;
  border:1px solid #8888; border-radius:8px; background:transparent;
  color:inherit; cursor:pointer; }
""".strip()

WIDGET_JS = """
(function () {
  var state = window.__pulseState || { run_id: "", entries: [] };

  function post(body, ok, fail) {
    fetch("/api/rate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(ok).catch(fail);
  }

  var MARKS = [["++","++"],["+","+"],["=","="],["-","\\u2212"],["--","\\u2212\\u2212"],["","clear"]];
  var h2s = document.querySelectorAll("h2");
  var n = Math.min(h2s.length, state.entries.length);

  var pending = 0;
  var advance = false;
  // The top and bottom controls share one in-flight edit per card.
  function cardFactory(entry) {
    var instances = [];
    function update(fields, flash) {
      function busy(value) {
        pending += value ? 1 : -1;
        instances.forEach(function (inst) {
          inst.controls.forEach(function (c) { c.disabled = value; });
        });
      }
      busy(true);
      post(Object.assign({run_id: state.run_id, card: entry.num}, fields), function (res) {
        busy(false);
        Object.assign(entry, res);
        instances.forEach(function (inst) { inst.render("note" in fields); });
        flash("saved");
        if (advance && !pending) location.assign(next.href);
      }, function (e) {
        busy(false);
        instances.forEach(function (inst) { inst.render(false); });
        advance = false;
        next.textContent = "Next unrated";
        flash("error: " + e.message, true);
      });
    }

    function bar() {
      var barEl = document.createElement("div");
      barEl.className = "pulse-rate";
      var btns = [];
      function setOn(mark) {
        btns.forEach(function (p) { p[1].className = p[0] === mark ? "on" : ""; });
      }
      var status = document.createElement("span");
      status.className = "pulse-status";
      status.setAttribute("role", "status");
      var timer;
      function flash(msg, isErr) {
        status.textContent = msg;
        status.style.color = isErr ? "#e05252" : "";
        clearTimeout(timer);
        if (!isErr) timer = setTimeout(function () { status.textContent = ""; }, 1500);
      }
      MARKS.forEach(function (mk) {
        var b = document.createElement("button");
        b.type = "button";
        b.textContent = mk[1];
        b.addEventListener("click", function () {
          update({mark: mk[0]}, flash);
        });
        btns.push([mk[0], b]);
        barEl.appendChild(b);
      });

      var noteRow = document.createElement("div");
      noteRow.className = "pulse-note";
      noteRow.hidden = true;
      var input = document.createElement("input");
      input.type = "text";
      input.maxLength = 500;
      input.placeholder = "note";
      var save = document.createElement("button");
      save.type = "button";
      save.textContent = "save";
      save.addEventListener("click", function () {
        update({note: input.value}, flash);
      });
      noteRow.appendChild(input);
      noteRow.appendChild(save);

      var toggle = document.createElement("button");
      toggle.type = "button";
      toggle.addEventListener("click", function () {
        noteRow.hidden = !noteRow.hidden;
        if (!noteRow.hidden) input.focus();
      });
      var later = document.createElement("button");
      later.type = "button";
      later.addEventListener("click", function () {
        update({saved: !entry.saved}, flash);
      });
      var reason = document.createElement("select");
      reason.setAttribute("aria-label", "Neutral reason (optional)");
      reason.add(new Option("Neutral reason (optional)", ""));
      state.reasons.forEach(function (r) { reason.add(new Option(r, r)); });
      reason.addEventListener("change", function () {
        update({reason: reason.value}, flash);
      });
      function render(refreshNote) {
        setOn(entry.mark);
        toggle.textContent = entry.note ? "note \\u2022" : "note";
        if (refreshNote) input.value = entry.note || "";
        later.textContent = entry.saved ? "Remove from saved" : "Save for later";
        reason.hidden = entry.mark !== "=";
        reason.value = entry.reason || "";
      }
      barEl.appendChild(toggle);
      barEl.appendChild(later);
      barEl.appendChild(reason);
      barEl.appendChild(status);
      var controls = btns.map(function (p) { return p[1]; }).concat([later, reason, save, input]);
      instances.push({controls: controls, render: render});
      render(true);
      return { bar: barEl, noteRow: noteRow };
    }

    return bar;
  }

  for (var i = 0; i < n; i++) {
    var h2 = h2s[i];
    var makeBar = cardFactory(state.entries[i]);
    // Top bar: immediately after the heading.
    var topW = makeBar();
    h2.insertAdjacentElement("afterend", topW.noteRow);
    h2.insertAdjacentElement("afterend", topW.bar);
    // Bottom bar: at the end of this card's content, i.e. just before
    // the next card's <h2>. The last card has no following <h2>, so its
    // content ends at the close of the h2's parent container (the
    // <main> render_html.py emits, in both the pandoc and markdown-
    // fallback shapes) -- append there, ahead of nothing.
    var botW = makeBar();
    var nextH2 = h2s[i + 1];
    if (nextH2) {
      nextH2.insertAdjacentElement("beforebegin", botW.bar);
      nextH2.insertAdjacentElement("beforebegin", botW.noteRow);
    } else {
      var parent = h2.parentNode;
      parent.appendChild(botW.bar);
      parent.appendChild(botW.noteRow);
    }
  }

  var top = document.createElement("div");
  top.id = "pulse-topbar";
  var back = document.createElement("a");
  back.href = "/";
  back.textContent = "\\u2190 all briefs";
  var label = document.createElement("span");
  label.textContent = state.run_id;
  top.appendChild(back);
  var next = document.createElement("a");
  next.href = new URLSearchParams(location.search).get("older") === "1" ? "/next?older=1" : "/next";
  next.textContent = "Next unrated";
  next.addEventListener("click", function (event) {
    if (pending) {
      event.preventDefault();
      advance = true;
      next.textContent = "Saving...";
    }
  });
  top.appendChild(next);
  top.appendChild(label);
  document.body.insertBefore(top, document.body.firstChild);
  var number = Number(new URLSearchParams(location.search).get("card"));
  var target = state.entries.findIndex(function (entry) { return entry.num === number; });
  if (target >= 0 && target < n) {
    h2s[target].tabIndex = -1;
    h2s[target].focus({preventScroll:true});
    h2s[target].scrollIntoView();
  }
})();
""".strip()


MATHJAX_SRC_RE = re.compile(
    r"<script\b(?=[^>]*\bsrc\s*=\s*(['\"])[^'\"]*"
    r"tex-mml-chtml\.js[^'\"]*\1)[^>]*>\s*</script\s*>",
    re.IGNORECASE,
)


def activate_mathjax(brief_html: str, nonce: str) -> str:
    """Nonce only the fixed renderer-owned MathJax program.

    Never replace the nonce marker globally: a historical or hostile script
    could otherwise copy that marker and inherit the response nonce. Old CDN
    loader tags are removed and upgraded to the same fixed local build, which
    keeps historical math working when served under the new CSP.
    """
    has_current_block = MATHJAX in brief_html
    has_mathjax_loader = bool(MATHJAX_SRC_RE.search(brief_html))
    if not has_current_block and not has_mathjax_loader:
        return brief_html

    brief_html = brief_html.replace(MATHJAX, "")
    brief_html = MATHJAX_SRC_RE.sub("", brief_html)
    trusted_block = MATHJAX.replace(MATHJAX_NONCE_TOKEN, html.escape(nonce, quote=True))
    head_end = re.search(r"</head\s*>", brief_html, re.IGNORECASE)
    if head_end:
        return brief_html[: head_end.start()] + trusted_block + "\n" + brief_html[head_end.start() :]
    return trusted_block + "\n" + brief_html


def inject_widget(brief_html: str, run_id: str, entries: list[dict], nonce: str) -> str:
    """Insert the rating state + widget before </body> (or append)."""
    state = json.dumps({"run_id": run_id, "entries": entries, "reasons": REASONS})
    # "</" inside the JSON (e.g. a title containing "</script>") would
    # terminate the script element early; escape it per the HTML spec.
    state = state.replace("</", "<\\/")
    safe_nonce = html.escape(nonce, quote=True)
    brief_html = activate_mathjax(brief_html, nonce)
    block = (
        f'\n<script nonce="{safe_nonce}">window.__pulseState = {state};</script>\n'
        f"<style>\n{WIDGET_CSS}\n</style>\n"
        f'<script nonce="{safe_nonce}">\n{WIDGET_JS}\n</script>\n'
    )
    m = re.search(r"</body\s*>", brief_html, re.IGNORECASE)
    if m:
        return brief_html[: m.start()] + block + brief_html[m.start() :]
    return brief_html + block


def missing_html_page(run_id: str) -> str:
    rid = html.escape(run_id)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{rid} - no HTML render</title>
<style>{INDEX_CSS}</style>
</head>
<body>
<main>
<h1>{rid}</h1>
<p class="empty">The markdown brief exists but its HTML render
(out/{rid}.html) is missing, so there is nothing to rate here.
Re-run the deliver step to regenerate it.</p>
<p><a href="/">&larr; all briefs</a></p>
</main>
</body>
</html>
"""


# --- HTTP handler -------------------------------------------------------

# CSP for pages this module generates itself: no scripts on the index,
# inline styles only. Brief pages get only nonce-bearing renderer/widget
# scripts; model-authored and historical raw script tags stay inert.
#
# `'strict-dynamic'` is required, not decorative: MathJax 3.2.2 loads any
# TeX macro outside the bundled default package set (`\boldsymbol`, `\bm`,
# `\cancel`, ...) by injecting a <script> at typeset time, and 3.2.2 has no
# way to stamp a nonce on it. Without `'strict-dynamic'` that injection is
# refused, the typeset promise REJECTS, and every expression on the page
# silently stays raw TeX. It does not widen the injection boundary: body
# script tags carry no nonce and remain blocked either way -- the propagated
# trust reaches only scripts already-trusted code pulls in, and MathJax pulls
# only same-origin paths off the integrity-checked vendor route.
INDEX_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'none'"
)


def brief_csp(nonce: str) -> str:
    return (
        f"default-src 'none'; script-src 'nonce-{nonce}' 'strict-dynamic'; "
        "style-src 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
        "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'none'"
    )


@lru_cache(maxsize=1)
def verified_mathjax_vendor() -> bool:
    """Verify the pinned executable assets once per server process."""
    verify_mathjax_vendor()
    return True


class FeedbackHandler(BaseHTTPRequestHandler):
    server_version = "pi-pulse-feedback"

    @property
    def out_dir(self) -> Path:
        return self.server.out_dir  # type: ignore[attr-defined]

    # -- response helpers --

    def _send(self, status: int, body: bytes, ctype: str, csp: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if csp:
            self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, text: str, csp: str | None = None) -> None:
        self._send(status, text.encode("utf-8"), "text/html; charset=utf-8", csp)

    def _send_json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json")

    def _not_found(self) -> None:
        self._send(404, b"not found\n", "text/plain; charset=utf-8")

    def _client_ok(self) -> bool:
        if ip_allowed(self.client_address[0]):
            return True
        self._send(403, b"forbidden\n", "text/plain; charset=utf-8")
        # The request body (if any) is never read on this path; keeping the
        # connection alive would let its bytes corrupt the next request.
        self.close_connection = True
        return False

    # -- routes --

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        if not self._client_ok():
            return
        path = urlsplit(self.path).path
        aging = self.out_dir / PROFILE_DIRNAME / "aging.md"
        if path == "/aging" and aging.is_file():
            content = html.escape(aging.read_text(errors="replace"))
            self._send_html(200, list_page("Review aging interests", f'<pre class="aging">{content}</pre>'), INDEX_CSP)
        elif path == "/saved":
            self._send_html(200, saved_page(discover_runs(self.out_dir)), INDEX_CSP)
        elif path == "/next":
            older = parse_qs(urlsplit(self.path).query).get("older") == ["1"]
            target = next_card(discover_runs(self.out_dir), older)
            if target:
                self.send_response(303)
                self.send_header("Location", target)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                detail = "Older cards" if older else "Last 30 days of briefs"
                self._send_html(200, list_page("No unrated cards available", f"<p>{detail}</p>"), INDEX_CSP)
        elif path == "/":
            self._send_html(
                200,
                index_html(discover_runs(self.out_dir), discover_profile_updates(self.out_dir), aging=aging.is_file()),
                csp=INDEX_CSP,
            )
        elif path.startswith("/profile/"):
            self._serve_profile(path[len("/profile/") :])
        elif path.startswith("/brief/assets/mathjax/"):
            self._serve_mathjax_asset(path[len("/brief/assets/mathjax/") :])
        elif path.startswith("/assets/mathjax/"):
            self._serve_mathjax_asset(path[len("/assets/mathjax/") :])
        elif path.startswith("/brief/"):
            self._serve_brief(path[len("/brief/") :])
        else:
            self._not_found()

    def _serve_mathjax_asset(self, relative: str) -> None:
        """Serve only integrity-checked assets from the pinned vendor tree."""
        if not relative or not re.fullmatch(r"[A-Za-z0-9_./-]+", relative):
            self._not_found()
            return
        try:
            verified_mathjax_vendor()
        except (OSError, RuntimeError):
            self._not_found()
            return
        root = MATHJAX_VENDOR_DIR.resolve()
        target = (root / relative).resolve()
        if root not in target.parents or not target.is_file():
            self._not_found()
            return
        if target.suffix == ".js":
            ctype = "text/javascript; charset=utf-8"
        elif target.suffix == ".woff":
            ctype = "font/woff"
        else:
            self._not_found()
            return
        self._send(200, target.read_bytes(), ctype)

    def _serve_profile(self, run_id: str) -> None:
        if not valid_run_id(run_id):
            self._not_found()
            return
        report = load_profile_report(self.out_dir, run_id)
        if report is None:
            self._not_found()
            return
        self._send_html(200, profile_html(run_id, report), csp=INDEX_CSP)

    def _serve_brief(self, run_id: str) -> None:
        # The regex gate is what makes the path constructions below safe:
        # a valid RUN_ID cannot contain a separator or dot-dot segment.
        if not valid_run_id(run_id):
            self._not_found()
            return
        html_path = self.out_dir / f"{run_id}.html"
        md_path = self.out_dir / f"{run_id}.md"
        fb_path = self.out_dir / f"{run_id}.feedback.md"
        if not html_path.exists():
            if md_path.exists():
                self._send_html(200, missing_html_page(run_id), csp=INDEX_CSP)
            else:
                self._not_found()
            return
        entries: list[dict] = []
        if fb_path.exists():
            _, entries = parse_feedback_file(fb_path.read_text(errors="replace"))
        nonce = secrets.token_urlsafe(18)
        page = inject_widget(html_path.read_text(errors="replace"), run_id, entries, nonce)
        self._send_html(200, page, csp=brief_csp(nonce))

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        if not self._client_ok():
            return
        if urlsplit(self.path).path != "/api/rate":
            self._not_found()
            return
        origin = self.headers.get("Origin")
        allowed_hosts = self.server.allowed_hosts  # type: ignore[attr-defined]
        if not origin_allowed(origin, allowed_hosts, self.server.server_address[1]):
            self._send_json(403, {"ok": False, "error": "bad origin"})
            self.close_connection = True
            return
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_json(415, {"ok": False, "error": "expected JSON"})
            self.close_connection = True
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "missing/invalid Content-Length"})
            return
        if length < 0:
            # A negative Content-Length would reach rfile.read(-1), which
            # reads until EOF -- unbounded memory and a worker thread that
            # blocks until the client closes. Reject before reading.
            self._send_json(400, {"ok": False, "error": "missing/invalid Content-Length"})
            self.close_connection = True
            return
        if length > MAX_BODY_BYTES:
            # Refuse without reading the oversized body.
            self.send_response(413)
            body = json.dumps({"ok": False, "error": "body too large"}).encode("utf-8")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "invalid JSON body"})
            return
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "body must be a JSON object"})
            return

        run_id = data.get("run_id")
        if not isinstance(run_id, str) or not valid_run_id(run_id):
            self._not_found()
            return
        fb_path = self.out_dir / f"{run_id}.feedback.md"
        if not fb_path.exists():
            self._not_found()
            return

        mark = data.get("mark")
        if not {"mark", "note", "saved", "reason"}.intersection(data):
            self._send_json(400, {"ok": False, "error": "missing update"})
            return
        if "saved" in data and not isinstance(data["saved"], bool):
            self._send_json(400, {"ok": False, "error": "saved must be boolean"})
            return
        if "reason" in data and not isinstance(data["reason"], str):
            self._send_json(400, {"ok": False, "error": "reason must be a string"})
            return
        if "mark" in data and (not isinstance(mark, str) or (mark != "" and mark not in VALID_MARKS)):
            self._send_json(400, {"ok": False, "error": f"invalid mark: {mark!r}"})
            return
        card = data.get("card")
        if isinstance(card, bool) or not isinstance(card, int):
            self._send_json(400, {"ok": False, "error": "card must be an integer"})
            return

        note: str | None = None
        if "note" in data:
            raw_note = data["note"]
            if not isinstance(raw_note, str):
                self._send_json(400, {"ok": False, "error": "note must be a string"})
                return
            note = clean_note(raw_note)
            if len(note) > MAX_NOTE_CHARS:
                self._send_json(400, {"ok": False, "error": f"note exceeds {MAX_NOTE_CHARS} chars"})
                return

        try:
            entry = set_mark(fb_path, card, mark, note,
                             reason=data.get("reason"), saved=data.get("saved"))
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "run_id": run_id,
                "card": entry["num"],
                "mark": entry["mark"],
                "note": entry["note"],
                "reason": entry.get("reason", ""),
                "saved": entry.get("saved", False),
            },
        )


# --- server plumbing ----------------------------------------------------


def make_server(
    host: str, port: int, out_dir: Path, extra_hosts: str | None = None
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), FeedbackHandler)
    server.out_dir = out_dir  # type: ignore[attr-defined]
    if extra_hosts is None:
        extra_hosts = os.environ.get("PI_PULSE_FEEDBACK_ALLOWED_HOSTS")
    server.allowed_hosts = allowed_origin_hosts(host, extra_hosts)  # type: ignore[attr-defined]
    return server


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--host",
        default=os.environ.get("PI_PULSE_FEEDBACK_HOST", DEFAULT_HOST),
        help="bind address, or the keyword 'tailscale' to autodetect the tailnet IPv4",
    )
    ap.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PI_PULSE_FEEDBACK_PORT", DEFAULT_PORT)),
    )
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = ap.parse_args()

    host = args.host
    extra_hosts = os.environ.get("PI_PULSE_FEEDBACK_ALLOWED_HOSTS", "")
    if host == "tailscale":
        host = resolve_tailscale_ip()
        dns_name = resolve_tailscale_dns_name()
        if dns_name:
            names = ",".join(magicdns_aliases(dns_name))
            extra_hosts = f"{extra_hosts},{names}" if extra_hosts else names
    out_dir = args.out_dir.resolve()
    if not out_dir.is_dir():
        print(f"ERROR: out dir does not exist: {out_dir}", file=sys.stderr)
        return 1

    server = make_server(host, args.port, out_dir, extra_hosts=extra_hosts or None)
    print(
        f"pi-pulse feedback server: http://{host}:{args.port}/ (out dir: {out_dir})",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
