"""Phone push when something that stops Hearth from working stays broken.

The buddy already shows issues in the app, but nobody has that open. One push
per problem, and only once it has lasted: a restart of the database is not news.
Home Assistant being away is left out, because the push itself goes through it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from .health import active_issues

log = logging.getLogger(__name__)

_STATE = "health.push"                 # kind -> {"since": iso, "last": iso, "sent": bool}
LASTING = {"influx_unreachable": timedelta(minutes=15),
           "influx_write": timedelta(minutes=15),
           "training_failed": timedelta(0)}      # recorded once per failed run
FORGET = {"training_failed": timedelta(days=7)}  # one push a week while it keeps failing
QUIET = timedelta(minutes=20)          # unseen this long = solved


async def push_lasting_issues(repo, notifier, now: datetime | None = None) -> int:
    """Returns how many problems were pushed."""
    now = now or datetime.now(timezone.utc)
    state = dict(repo.get_setting(_STATE) or {})
    before = dict(state)
    live = {i["kind"]: i for i in active_issues(repo) if i["kind"] in LASTING}
    for kind in list(state):
        gone = now - datetime.fromisoformat(state[kind]["last"])
        if kind not in live and gone > FORGET.get(kind, QUIET):
            del state[kind]
    pushed = 0
    for kind, issue in live.items():
        st = dict(state.get(kind) or {"since": now.isoformat(), "sent": False})
        st["last"] = now.isoformat()
        if not st["sent"] and now - datetime.fromisoformat(st["since"]) >= LASTING[kind]:
            for p in repo.persons():
                if getattr(p, "notify_system", False) and await notifier.notify(
                        p, f"Hearth: {issue['title']}", issue["detail"]):
                    st["sent"] = True
            pushed += st["sent"]
        state[kind] = st
    if state != before:
        repo.set_setting(_STATE, state)
    return pushed
