"""Realtime inference lane — near-instant predictions for automations.

The grid lane (predict_latest) runs every 5 min on 30-min windows aligned to a
5-min stride: great for the ribbon/history, useless for "dim the lights AS the
movie starts". This lane is event-driven:

    bound sensor changes (ingest WebSocket)  →  RealtimeSignal.mark(person)
    →  realtime_loop wakes (debounced)  →  predict a window ending NOW
    →  if the smoothed state CHANGED, fire `hearth_activity_changed` on HA's
       event bus so automations trigger instantly (no polling lag).

Cheap by design: no SHAP/evidence on this path (that's the grid lane's job for
the dashboard) — just model → hierarchy → transition filter → hysteresis, so it
can run on every sensor change without loading the CT.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from ..features.pipeline import (WINDOW, _bucket, bindings_for_person,
                                  compute_features, detect_anchors,
                                  max_window_min, prepare)
from ..features.presence import AWAY, gate_row, presence_state
from ..features.spec_builder import load_active_spec
from ..schemas import Prediction
from .smoothing import previous_run, smooth, transition_filter

log = logging.getLogger(__name__)

DEBOUNCE_S = 10.0     # every prediction costs database reads; coalesce a burst of sensor events into one prediction
SAFETY_S = 60.0       # also re-predict at least this often, even with no events


class RealtimeSignal:
    """Shared between the ingest task and the realtime loop (same event loop)."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._dirty: set[str] = set()

    def mark(self, person_ids) -> None:
        self._dirty.update(person_ids)
        self._event.set()

    async def wait(self) -> None:
        try:
            await asyncio.wait_for(self._event.wait(), timeout=SAFETY_S)
        except asyncio.TimeoutError:
            pass  # safety tick — fall through and predict everyone

    def drain(self) -> set[str]:
        """Snapshot + clear; empty set means 'safety tick → predict all'."""
        out, self._dirty = self._dirty, set()
        self._event.clear()
        return out


def current_window_features(tsdb, repo, person_id: str):
    """ONE feature row for the window ending NOW (in-memory, never persisted —
    off-grid rows must not pollute the training feature store)."""
    bindings = bindings_for_person(repo.bindings(), person_id)
    if not bindings:
        return pd.DataFrame()
    composites = repo.get_setting("composites", []) or []
    lag_features = repo.get_setting("lag_features", []) or []
    tz = repo.get_setting("timezone", "UTC") or "UTC"
    tg = repo.get_setting("time_granularity", "coarse") or "coarse"
    spec = load_active_spec(repo)
    end = datetime.now(timezone.utc)
    start = end - WINDOW
    preroll = max(120, max_window_min(bindings))   # cover the slowest role's lookback
    raw = tsdb.read_raw(bindings, start - timedelta(minutes=preroll), end)
    prepared = prepare(raw, bindings) if not raw.empty else raw
    return compute_features(prepared, bindings, [start], tz, composites, lag_features, tg, spec,
                            room_graph=repo.get_setting("room.graph") or {},
                            anchors=detect_anchors(bindings))


def predict_current(person_id: str, tsdb, repo, store) -> Prediction | None:
    """Predict the live window. Returns None when there's no promoted model
    (the grid/rules lane covers cold-start) or no data."""
    promoted = [m for m in repo.models(person_id) if m.promoted]
    record = next((m for m in promoted if m.node == "root"), None)
    if record is None:
        return None
    feats = current_window_features(tsdb, repo, person_id)
    if feats.empty:
        return None
    # Align to the 5-min prediction grid so realtime writes land on the same
    # window stamps as the scheduled grid lane (last-write-wins) instead of
    # scattering irregular points through the ribbon history.
    ts = feats.index[-1].floor("5min")
    from ..controls import active_override, override_prediction
    override = active_override(repo, person_id)
    # known facts first, exactly as in the grid lane: the tracker (and any sensor
    # that earned it) settles the window, the model is not asked
    presence = presence_state(feats.iloc[-1], repo.bindings(), person_id)
    fact = (AWAY, "you're out (tracker)") if presence == AWAY else None
    if fact is None:
        from ..foundational.facts import extra_gate_slugs, fact_series
        fact = next(((f.gate, "known from a reliable sensor")
                     for f in extra_gate_slugs(repo, person_id)
                     if bool(fact_series(feats, f).iloc[-1])), None)
    if fact is not None:
        from .predictor import FACT_VERSION
        slug, detail = fact
        pred = Prediction(person_id=person_id, window_ts=ts.to_pydatetime(),
                          model_version=FACT_VERSION, predicted=slug, smoothed=slug,
                          confidence=1.0, probabilities={slug: 1.0},
                          explanation=[(f"known: {detail}", 1.0)])
        return override_prediction(pred, override) if override else pred
    from .predictor import open_model
    est = open_model(store, record)
    if est is None:
        return None                             # the grid lane answers with rules
    row = gate_row(est.predict_proba(feats).iloc[-1], presence)

    # recent history for transition prior + hysteresis (newest first)
    now = datetime.now(timezone.utc)
    history = _recent(tsdb, person_id, now)
    trans = repo.get_setting(f"transitions.{person_id}") or None
    if trans and history:
        prev_state, run_len = previous_run(history, ts.to_pydatetime())
        if prev_state is not None:
            tz = repo.get_setting("timezone", "UTC") or "UTC"
            row = transition_filter(
                row, prev_state, trans,
                daypart=int(_bucket(ts.tz_convert(ZoneInfo(tz)).hour)),
                durations=repo.get_setting(f"durations.{person_id}") or None,
                run_len=run_len)
    predicted = str(row.idxmax())
    confidence = float(row.max())
    parent = None
    coarse_confidence = None
    for child in (m for m in promoted if m.node == predicted):
        try:
            fine_row = store.load(child).predict_proba(feats).iloc[-1]
        except Exception:
            break
        coarse_confidence = confidence
        fine = str(fine_row.idxmax())
        if fine != predicted:
            parent, predicted = predicted, fine
        confidence, row = float(fine_row.max()), fine_row
        break
    smoothed = smooth(history, predicted, confidence)
    if smoothed == AWAY and presence == "home":
        smoothed = predicted                # just came home: no lingering "away"
    from .output import apply_abstain, load_output_policy
    smoothed = apply_abstain(smoothed, confidence, load_output_policy(repo))
    pred = Prediction(person_id=person_id, window_ts=ts.to_pydatetime(),
                      model_version=record.version, predicted=predicted,
                      smoothed=smoothed, confidence=confidence,
                      probabilities={c: float(v) for c, v in row.items()},
                      parent=parent, coarse_confidence=coarse_confidence)
    return override_prediction(pred, override) if override else pred


def _recent(tsdb, person_id: str, now: datetime) -> list[Prediction]:
    out = []
    for r in tsdb.read_predictions(person_id, now - timedelta(hours=12), now):
        out.append(Prediction(person_id=person_id,
                              window_ts=datetime.fromisoformat(r["time"]),
                              model_version=r["model_version"], predicted=r["predicted"],
                              smoothed=r["smoothed"], confidence=r["confidence"],
                              probabilities=r.get("probs", {}), parent=r.get("parent")))
    return out


def state_changed(pred: Prediction, history: list[Prediction]) -> bool:
    """True when the published (smoothed) coarse-or-fine state differs from the
    most recent prediction — the trigger for an HA event + a fresh write."""
    if not history:
        return True
    last = history[0].smoothed or history[0].predicted
    return (pred.smoothed or pred.predicted) != last


async def realtime_loop(tsdb, repo, store, signal: RealtimeSignal,
                        notifier=None) -> None:
    """Long-running: wake on sensor change, predict the live window, push to HA
    on state change. Runs alongside the 5-min grid lane."""
    log.info("realtime inference lane started")
    while True:
        await signal.wait()
        await asyncio.sleep(DEBOUNCE_S)
        dirty = signal.drain()
        persons = repo.persons()
        targets = [p for p in persons
                   if p.enabled and (not dirty or p.id in dirty)]
        for person in targets:
            try:
                pred = await asyncio.to_thread(predict_current, person.id,
                                               tsdb, repo, store)
            except Exception:
                log.exception("realtime predict failed for %s", person.id)
                continue
            if pred is None:
                continue
            now = datetime.now(timezone.utc)
            history = _recent(tsdb, person.id, now)
            if not state_changed(pred, history):
                continue
            tsdb.write_prediction(pred)
            log.info("[realtime] %s → %s (%.0f%%)", person.id,
                     pred.smoothed, pred.confidence * 100)
            if notifier is not None and hasattr(notifier, "fire_event"):
                try:
                    await notifier.fire_event("hearth_activity_changed", {
                        "person": person.id, "person_name": person.name,
                        "state": pred.parent or pred.smoothed,   # coarse: stable
                        "activity": pred.smoothed,                # fine if any
                        "confidence": round(pred.confidence, 3),
                    })
                except Exception:
                    log.exception("fire_event failed")
