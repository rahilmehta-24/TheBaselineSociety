"""
Rate Limiter Utility for Brute-force & Abuse Prevention (OWASP ASVS SEC-011, SEC-012, SEC-059)
The Baseline Society
"""

import json
import os
import time
import urllib.error
import urllib.request
from collections import defaultdict
from threading import Lock
from typing import Tuple

from flask import request

_lock = Lock()
_attempts = defaultdict(list)
_PRUNE_INTERVAL = 300  # prune stale keys every 5 minutes
_last_prune = 0.0


def _prune_stale_entries(now: float, max_window: int = 3600) -> None:
    global _last_prune
    if now - _last_prune < _PRUNE_INTERVAL:
        return
    cutoff = now - max_window
    stale_keys = [k for k, ts in _attempts.items() if not ts or ts[-1] <= cutoff]
    for k in stale_keys:
        _attempts.pop(k, None)
    _last_prune = now


def _kv_incr(key: str, window_seconds: int) -> int | None:
    """Optional Upstash/Vercel KV REST increment for shared serverless rate limiting."""
    kv_url = (os.environ.get("KV_REST_API_URL") or "").strip().rstrip("/")
    kv_token = (os.environ.get("KV_REST_API_TOKEN") or "").strip()
    if not kv_url or not kv_token:
        return None
    try:
        req = urllib.request.Request(
            f"{kv_url}/pipeline",
            data=json.dumps(
                [["INCR", f"rl:{key}"], ["EXPIRE", f"rl:{key}", window_seconds, "NX"]]
            ).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {kv_token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            payload = json.loads(resp.read().decode())
            if isinstance(payload, list) and payload and "result" in payload[0]:
                return int(payload[0]["result"])
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
        return None
    return None


def check_rate_limit(
    key: str, max_requests: int = 10, window_seconds: int = 60
) -> Tuple[bool, int]:
    """
    Checks if a given key has exceeded the maximum number of requests
    within the specified time window.

    Returns:
        (is_allowed: bool, retry_after_seconds: int)
    """
    kv_count = _kv_incr(key, window_seconds)
    if kv_count is not None:
        if kv_count > max_requests:
            return False, window_seconds
        return True, 0

    now = time.time()
    with _lock:
        _prune_stale_entries(now)
        timestamps = _attempts[key]
        cutoff = now - window_seconds
        valid_timestamps = [t for t in timestamps if t > cutoff]
        _attempts[key] = valid_timestamps

        if len(valid_timestamps) >= max_requests:
            oldest = valid_timestamps[0]
            retry_after = max(1, int(window_seconds - (now - oldest)))
            return False, retry_after

        valid_timestamps.append(now)
        return True, 0


def get_client_ip() -> str:
    """Safely extracts client IP address without trusting spoofable X-Forwarded-For left-most values."""
    if os.environ.get("VERCEL") or os.environ.get("TRUST_PROXY"):
        xff_list = request.headers.getlist("X-Forwarded-For")
        if xff_list:
            # Right-most entry is appended by the trusted edge proxy, not client-supplied.
            last_ip = xff_list[-1].split(",")[-1].strip()
            if last_ip:
                return last_ip
    return request.remote_addr or "127.0.0.1"


def _kv_del(key: str) -> None:
    """Optional Upstash/Vercel KV REST delete."""
    kv_url = (os.environ.get("KV_REST_API_URL") or "").strip().rstrip("/")
    kv_token = (os.environ.get("KV_REST_API_TOKEN") or "").strip()
    if not kv_url or not kv_token:
        return
    try:
        req = urllib.request.Request(
            f"{kv_url}/del/rl:{key}",
            method="POST",
            headers={"Authorization": f"Bearer {kv_token}"},
        )
        urllib.request.urlopen(req, timeout=2).close()
    except (urllib.error.URLError, TimeoutError, ValueError):
        pass


def reset_rate_limit(key: str) -> None:
    """Clears rate limit records for a given key upon successful action."""
    _kv_del(key)
    with _lock:
        _attempts.pop(key, None)


def record_account_failure(key: str, window_seconds: int = 300) -> float:
    """Record a failed login attempt for an account and return progressive delay in seconds.

    Never returns a hard lockout across all IPs (preventing cross-IP account lockout DoS);
    instead introduces progressive backoff after 3 failures within the window.
    """
    kv_count = _kv_incr(key, window_seconds)
    if kv_count is not None:
        if kv_count <= 3:
            return 0.0
        return float(min(8, 2 ** (kv_count - 4)))

    now = time.time()
    with _lock:
        _prune_stale_entries(now)
        cutoff = now - window_seconds
        timestamps = [t for t in _attempts[key] if t > cutoff]
        timestamps.append(now)
        _attempts[key] = timestamps
        count = len(timestamps)
    if count <= 3:
        return 0.0
    return float(min(8, 2 ** (count - 4)))
