"""Provenance-aware label merge — trust order decides, latest wins per tier.

bootstrap (rules) < llm (weak annotator) < discovered (named cluster)
< confirmed (human). An event is about either a MOMENT (`at`, answers to
questions) or a whole 30-min grid slot (`window_ts` floored, everything else).
Also resolves stage-2 sub-activity into the leaf label when present.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

from ..schemas import LabelEvent, Provenance

_TRUST = {Provenance.BOOTSTRAP: 0, Provenance.LLM: 1,
          Provenance.DISCOVERED: 2, Provenance.CONFIRMED: 3}


# A 30-min window is labeled by a moment only when that moment is well inside it:
# the window [start, start+30) with the moment 5 to 25 minutes after its start.
_WINDOW_S = 1800
_EDGE_S = 300

# A question about "now" goes out within minutes of its window. Further apart
# than this, it was a look back (morning recap), so the window is the moment.
LIVE_QUESTION_MAX = timedelta(minutes=45)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def answer_moment(window_ts: datetime, asked_at: datetime | None) -> datetime:
    """The moment an answer is about. A live question asks what is happening
    NOW, which is up to half an hour after its window STARTED; a recap question
    asks about the window itself, so its middle is used."""
    window_ts = _aware(window_ts)
    if asked_at is not None:
        asked_at = _aware(asked_at)
        if timedelta(0) <= asked_at - window_ts <= LIVE_QUESTION_MAX:
            return asked_at
    return window_ts + timedelta(seconds=_WINDOW_S // 2)


def _event_mask(ev: LabelEvent, starts: np.ndarray, floored: np.ndarray) -> np.ndarray:
    """Which windows this event labels. `starts`/`floored`: epoch seconds."""
    if ev.at is None:
        return floored == (_aware(ev.window_ts).timestamp() // _WINDOW_S) * _WINDOW_S
    age = _aware(ev.at).timestamp() - starts            # moment − window start
    mask = (age >= _EDGE_S) & (age <= _WINDOW_S - _EDGE_S)
    if mask.any():
        return mask
    # coarse history (one window per 30 min) and a moment close to an edge:
    # take the one window that contains it
    inside = np.flatnonzero((age >= 0) & (age < _WINDOW_S))
    if len(inside):
        mask[inside[np.argmin(np.abs(age[inside] - _WINDOW_S / 2))]] = True
    return mask


def merge_labels(
    bootstrap: pd.Series,
    events: list[LabelEvent],
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Returns (labels, provenance, gold) aligned to bootstrap.index (UTC windows).
    `events` come oldest first (the store sorts them by when they were given), so
    within one trust tier the latest answer wins — a correction beats the tap it
    corrects. `gold` flags confirmed windows answered to a random ε-explore ask —
    the unbiased subset the honest headline metric is measured on (audit F1)."""
    labels = bootstrap.copy()
    provenance = pd.Series(Provenance.BOOTSTRAP.value, index=bootstrap.index, dtype=object)
    gold = pd.Series(False, index=bootstrap.index, dtype=bool)
    if not events or not len(bootstrap):
        return labels, provenance, gold
    starts = np.array([ts.timestamp() for ts in bootstrap.index])
    floored = (starts // _WINDOW_S) * _WINDOW_S
    for ev in sorted(events, key=lambda e: _TRUST[e.provenance]):   # stable sort
        mask = _event_mask(ev, starts, floored)
        if mask.any():
            labels[mask] = ev.activity or ev.label  # leaf slug wins when present
            provenance[mask] = ev.provenance.value
            gold[mask] = bool(ev.gold)
    return labels, provenance, gold
