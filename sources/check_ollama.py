#!/usr/bin/env python3
"""Wait for the model list on Pi's configured Ollama endpoint, without inference."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def probe(url: str, timeout: float) -> tuple[bool, str]:
    """Use curl's total transfer deadline. Keep credentials and response text out of logs."""
    try:
        response = subprocess.run(
            ["curl", "-q", "--silent", "--globoff", "--proto", "=http,https",
             "--max-time", f"{timeout:.3f}", "--max-filesize", "1048576",
             "--write-out", r"\n%{http_code}", "--url", url],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, "request timed out"
    if response.returncode:
        detail = {6: "name resolution failed", 7: "connection failed",
                  28: "request timed out", 60: "certificate verification failed",
                  63: "model list exceeds 1 MiB"}.get(response.returncode, "request failed")
        return False, f"{detail} (curl {response.returncode})"

    body, _, status = response.stdout.rpartition(b"\n")
    if status != b"200":
        return False, f"HTTP {int(status)}" if status.isdigit() and len(status) == 3 else "no HTTP status"
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False, "HTTP 200 with invalid JSON"
    # Cloud models may be callable without any local models installed.
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return False, "HTTP 200 without a model list"
    return True, "HTTP 200, model list ready"


def wait_for_ollama(base_url: str, stage: str, seconds: float = 30) -> bool:
    parsed = urlsplit(base_url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.query or parsed.fragment or parsed.username is not None):
        raise ValueError("invalid Ollama base URL")
    url = base_url.rstrip("/") + "/models"
    start = time.monotonic()
    deadline = start + seconds
    attempt = 0
    while (remaining := deadline - time.monotonic()) >= 0.001:
        attempt += 1
        ready, message = probe(url, min(3.0, remaining))
        elapsed = time.monotonic() - start
        print(f"{stage} +{elapsed:.2f}s attempt {attempt}: {message}", flush=True)
        if ready:
            return True
        time.sleep(min(1.0, max(0, seconds - elapsed)))
    print(f"{stage} unavailable after {seconds:g}s")
    return False


if __name__ == "__main__":
    catalog, stage = sys.argv[1:]
    try:
        providers = json.loads(Path(catalog).read_text())["providers"]
        ready = wait_for_ollama(providers["ollama"]["baseUrl"], stage)
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as error:
        sys.exit(f"{stage} readiness check failed ({type(error).__name__}). "
                 "Check the catalog, endpoint and curl installation.")
    sys.exit(0 if ready else 1)
