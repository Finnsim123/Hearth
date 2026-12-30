"""Presence gate — home/away is a SENSOR READING, not a prediction.

A person tracker that says `not_home` is ground truth: the person IS away, no
inference needed. Letting the model "predict" away from time/alarm features is
strictly worse — it never learns a rare class well and falls back on the clock,
so it gets stuck on "home" and never flips when you actually leave.

So at inference we GATE the model's coarse probability row with the person
tracker (PERSON-role bindings owned by that person):
  * tracker says away  → force "away" (instant, certain)
  * tracker says home  → the model may NOT say away (zero it, renormalize)
  * no tracker / unknown → leave the model alone

home_last (person recipe): 1.0 home · 0.0 not_home · -1.0 imputed-unknown.
"""
from __future__ import annotations

from ..schemas import Binding, Role

AWAY = "away"


def presence_columns(bindings: list[Binding], person_id: str) -> list[str]:
    """The tracker columns that decide home/away for this person. Home
    Assistant's own `person.*` entity already combines that person's trackers in
    the way the household configured, so when it is bound it decides ALONE: an
    iPad that never leaves the house must not keep its owner at home."""
    own = [b for b in bindings
           if b.enabled and b.role == Role.PERSON and b.person_id == person_id]
    official = [b for b in own if b.entity_id.startswith("person.")]
    return [f"{b.name}_home_last" for b in (official or own)]


def presence_state(row, bindings: list[Binding], person_id: str) -> str | None:
    """'home' | 'away' | None (unknown). Without a `person.*` entity any tracker
    reading home wins (you're home if you're home on either phone)."""
    cols = presence_columns(bindings, person_id)
    seen = [row[c] for c in cols if c in row.index and row[c] in (0.0, 1.0)]
    if not seen:
        return None
    return "home" if any(v == 1.0 for v in seen) else AWAY


def presence_series(feats, bindings: list[Binding], person_id: str):
    """presence_state for every row: Series of 'home' | 'away' | None."""
    import pandas as pd
    out = pd.Series(None, index=feats.index, dtype=object)
    cols = [c for c in presence_columns(bindings, person_id) if c in feats.columns]
    if cols:
        out[(feats[cols] == 0.0).any(axis=1)] = AWAY
        out[(feats[cols] == 1.0).any(axis=1)] = "home"
    return out


def gate_row(row, presence: str | None):
    """Apply the presence verdict to a coarse probability Series. Returns a
    (possibly new) row; argmax it afterwards."""
    if presence == AWAY and AWAY in row.index:
        out = row * 0.0
        out[AWAY] = 1.0
        return out
    if presence == "home" and AWAY in row.index and row[AWAY] > 0:
        out = row.copy()
        out[AWAY] = 0.0
        total = float(out.sum())
        return out / total if total > 0 else out
    return row
