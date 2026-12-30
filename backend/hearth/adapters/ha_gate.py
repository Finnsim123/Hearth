"""Stop knocking when Home Assistant refuses our key.

HA can ban an address for good after a few refused logins (http.
login_attempts_threshold), and every push, event and reconnect counts as one.
So after a refusal nothing uses that key for a while, and after a few refusals
not at all until the key is changed or Hearth restarts.
"""
from __future__ import annotations

import hashlib
import time

PAUSE_S = 1800.0
MAX_REFUSALS = 3

_seen: dict[str, tuple[int, float]] = {}      # key fingerprint -> (refusals, when)


class HaRefused(RuntimeError):
    """HA does not accept this key."""


def _key(conn: dict) -> str:
    return hashlib.sha256(f"{conn.get('url')}|{conn.get('token')}".encode()).hexdigest()


def check(conn: dict) -> None:
    """Raise instead of trying a key that was just refused."""
    n, when = _seen.get(_key(conn), (0, 0.0))
    if n >= MAX_REFUSALS or (n and time.monotonic() - when < PAUSE_S):
        raise HaRefused("Home Assistant refused this key; not trying again yet")


def refused(conn: dict) -> None:
    k = _key(conn)
    _seen[k] = (_seen.get(k, (0, 0.0))[0] + 1, time.monotonic())


def accepted(conn: dict) -> None:
    _seen.pop(_key(conn), None)


def verify(conn: dict, response) -> None:
    """raise_for_status() that remembers a refusal."""
    if response.status == 401:
        refused(conn)
        raise HaRefused("Home Assistant refused this key")
    response.raise_for_status()
    accepted(conn)
