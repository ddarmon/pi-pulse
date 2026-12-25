"""Verify that the configured private rating index serves this delivery."""

from __future__ import annotations

import http.client
import sys

from feedback_server import ip_allowed, resolve_tailscale_ip, valid_run_id


def check(host: str, port: int, run_id: str) -> bool:
    if host == "tailscale":
        host = resolve_tailscale_ip()
    elif host == "localhost":
        host = "127.0.0.1"
    if not ip_allowed(host) or not valid_run_id(run_id):
        raise ValueError("expected a loopback or Tailscale IP and a valid run ID")
    # Connect directly without proxy settings, credentials or redirects.
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", "/")
        result = conn.getresponse()
        return result.status == 200 and f'href="/brief/{run_id}"'.encode() in result.read(4_000_000)
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        ok = check(sys.argv[1], int(sys.argv[2]), sys.argv[3])
    except (OSError, http.client.HTTPException, ValueError) as exc:
        sys.exit(str(exc))
    if not ok:
        sys.exit("The index did not include this delivery")
    print("Feedback index serves this delivery")
