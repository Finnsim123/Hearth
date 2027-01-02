"""The loop as a person experiences it: Hearth asks, they answer, it learns.

Each test pins one way that loop was broken while every unit test passed."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from hearth.domain.features.presence import presence_series, presence_state
from hearth.domain.features.registry import active_feature_set_version
from hearth.domain.inference.predictor import FACT_VERSION, predict_latest, predict_person
from hearth.domain.inference.smoothing import previous_run
from hearth.domain.labeling import active, harvest
from hearth.domain.labeling.merge import answer_moment, merge_labels
from hearth.domain.labeling.phrasing import home_options, next_batch
from hearth.domain.schemas import (Activity, Binding, LabelEvent, ModelRecord, Person,
                                   Prediction, Provenance, Question, Role)
from hearth.domain.training import selection, trainer
from hearth.domain.training.trainer import (TrainingConfig, promotion_gate, train_person,
                                            training_weights)
from hearth.tests.test_training import FakeRepo, FakeStore, FakeTsdb

UTC = timezone.utc
T0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
ACTS = [Activity(id=1, slug="sleeping", name="Sleeping", silent=True),
        Activity(id=2, slug="home", name="Home"),
        Activity(id=3, slug="away", name="Away"),
        *[Activity(id=4 + i, slug=s, name=s.capitalize(), parent_id=2)
          for i, s in enumerate(("cooking", "movie", "working", "gaming"))]]


def _pred(ts, slug="home", version="alice-v1", probs=None, parent=None, conf=0.9):
    return Prediction(person_id="alice", window_ts=ts, model_version=version, predicted=slug,
                      smoothed=slug, confidence=conf, probabilities=probs or {slug: conf},
                      parent=parent)


def _tracker(entity, name):
    return Binding(entity_id=entity, role=Role.PERSON, name=name, person_id="alice")


# ── training: answers must win from silence ────────────────────────────────
def _world(seed, weeks=5):
    end = pd.Timestamp.now(tz="UTC").floor("30min")
    idx = pd.date_range(end=end, periods=weeks * 7 * 48, freq="30min")
    r, h, n = np.random.default_rng(seed), idx.hour, len(idx)
    night = (h >= 23) | (h < 7)
    working = (h >= 9) & (h < 12) & (r.random(n) < .8)
    feats = pd.DataFrame({
        "hour_of_day": h.astype(float), "bed_occupied": night.astype(float),
        "tv_playing": np.zeros(n),
        "laptop_w": np.where(working, 45, 6) + r.normal(0, 6, n),
        "desk_frac": np.where(working, .85, .08) + r.normal(0, .07, n),
        "co2": r.normal(700, 60, n)}, index=idx)
    truth = pd.Series("home", index=idx, dtype=object)
    truth[working], truth[night] = "working", "sleeping"
    return feats, truth


class HomeRepo(FakeRepo):
    def activities(self): return ACTS


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(trainer, "tune_hyperparams", lambda *a, **k: {})
    monkeypatch.setattr(selection, "holdout_permutation_importance", lambda *a, **k: {})


def _teach(ts, truth, slug, n, seed=0):
    slots = truth.index[truth == slug]
    for w in np.random.default_rng(seed).choice(np.arange(len(slots)), n, replace=False):
        start = slots[w].to_pydatetime()
        ts.labels.append(LabelEvent(person_id="alice", window_ts=start, label=slug,
                                    provenance=Provenance.CONFIRMED, source="notification",
                                    at=start + timedelta(minutes=15)))


def test_twenty_answers_teach_an_activity(fast):
    """Every unanswered window used to count as proof of "home": after 20 answers
    "working", it recognised 0-4% of working hours."""
    feats, truth = _world(1)
    repo, store = HomeRepo(), FakeStore()
    ts = FakeTsdb(feats, active_feature_set_version(repo))
    _teach(ts, truth, "working", 20)
    train_person("alice", ts, repo, store)
    child = next(m for m in repo.models("alice") if m.node == "home" and m.promoted)
    X, t = _world(2)
    said = store.load(child).predict_proba(X).idxmax(axis=1)
    assert (said[t == "working"] == "working").mean() > 0.7
    assert (said[t == "home"] == "working").mean() < 0.05


def test_filler_never_outweighs_answers():
    y = pd.Series(["home"] * 1000 + ["working"] * 10 + ["home"] * 5)
    prov = pd.Series(["bootstrap"] * 1000 + ["confirmed"] * 15)
    filler = pd.Series([True] * 1000 + [False] * 15)
    w = training_weights(y, prov, filler, np.ones(len(y)), TrainingConfig())
    assert w[:1000].sum() < w[1000:1010].sum()
    assert w[:1000].sum() > 0                       # but the default class stays alive


def test_newest_answers_reach_the_live_model(fast):
    """The last 7 days were held out for scoring and then never trained on."""
    feats, truth = _world(3)
    repo, store = HomeRepo(), FakeStore()
    ts = FakeTsdb(feats, active_feature_set_version(repo))
    recent = truth[truth.index > truth.index[-1] - pd.Timedelta(days=5)]
    _teach(ts, recent, "working", 12)
    train_person("alice", ts, repo, store)
    models = {m.node: m for m in repo.models("alice")}
    assert models["root"].metrics["n_train_shipped"] == len(feats)
    assert models["root"].metrics["last_confirmed"]


def test_tracker_decides_home_and_away_in_training(fast):
    feats, _ = _world(4)
    feats["phone_home_last"] = np.where(feats.index.hour == 15, 0.0, 1.0)
    repo = HomeRepo()
    repo.bindings = lambda: [_tracker("person.alice", "phone")]
    store, ts = FakeStore(), FakeTsdb(feats, active_feature_set_version(repo))
    rec = train_person("alice", ts, repo, store)
    assert rec.label_counts["class_away"] == int((feats.index.hour == 15).sum())


def test_new_answers_may_replace_the_live_model():
    def rec(acc, confirmed, **m):
        return ModelRecord(person_id="a", version="v", algo="rf", feature_set="f",
                           trained_at=T0, label_counts={"confirmed": confirmed},
                           metrics={"accuracy_bootstrap": acc, **m})
    # "agrees with the rules a bit less" is no reason to ignore new answers
    assert promotion_gate(rec(0.80, 30), rec(0.99, 10))
    assert not promotion_gate(rec(0.80, 10), rec(0.99, 10))
    # scored under the old recipe: not comparable
    assert promotion_gate(rec(0.80, 10, recipe=2), rec(0.99, 10))


def test_models_are_compared_on_answers_neither_has_seen():
    from hearth.domain.training.trainer import _head_to_head, promotion_explain
    idx = pd.date_range(T0, periods=24, freq="30min")
    feats = pd.DataFrame({"x": 1.0}, index=idx)
    truth = pd.Series(["home"] * 24, index=idx)
    confirmed = pd.Series("confirmed", index=idx)

    class Live:                                  # right only on what it knew
        def predict_proba(self, X):
            ok = X.index < idx[10]
            return pd.DataFrame({"home": ok * 1.0, "away": ~ok * 1.0}, index=X.index)
    live = ModelRecord(person_id="a", version="v1", algo="rf", feature_set="f", metrics={
        "recipe": 3, "accuracy_confirmed": 1.0, "n_confirmed": 10,
        "answered_slots": [int(t.timestamp()) // 1800 for t in idx[:10]]})

    def new(right):
        probs = pd.DataFrame({"home": [1.0 * r for r in right],
                              "away": [1.0 * (not r) for r in right]}, index=idx)
        h = _head_to_head(Live(), live, feats, probs, truth, confirmed)
        return ModelRecord(person_id="a", version="v2", algo="rf", feature_set="f", metrics={
            "recipe": 3, "accuracy_confirmed": 0.85, "n_confirmed": 24, "head_to_head": h})
    better = new([False] * 4 + [True] * 20)
    assert better.metrics["head_to_head"]["n"] == 14
    # a perfect score on ten old answers is not unbeatable
    assert promotion_gate(better, live) and promotion_explain(better, live)["promoted"]
    Live.predict_proba = lambda self, X: pd.DataFrame({"home": 1.0, "away": 0.0}, index=X.index)
    worse = new([True] * 10 + [False] * 5 + [True] * 9)
    assert not promotion_gate(worse, live)
    assert promotion_explain(worse, live)["basis"] == "same answers"
    assert promotion_gate(new([True] * 22 + [False] * 2), live)      # could be chance


# ── answers: the right moment, corrections, lateness ───────────────────────
def _event(slug, at=None, window=T0, source="notification"):
    return LabelEvent(person_id="alice", window_ts=window, label=slug, at=at,
                      provenance=Provenance.CONFIRMED, source=source)


def test_answer_labels_the_moment_it_was_about():
    """Asked at 10:57 "right now": the label used to land on 10:00-10:25."""
    idx = pd.date_range(T0, periods=18, freq="5min")
    asked = T0 + timedelta(minutes=57)
    moment = answer_moment(T0 + timedelta(minutes=25), asked)
    assert moment == asked
    labels, _, _ = merge_labels(pd.Series("home", index=idx, dtype=object),
                                [_event("cooking", at=moment)])
    hit = list(labels.index[labels == "cooking"])
    assert hit and all(t <= asked < t + timedelta(minutes=30) for t in hit)


def test_answer_on_coarse_history_hits_exactly_one_window():
    idx = pd.date_range(T0, periods=4, freq="30min")
    for minute in range(0, 120, 7):
        at = T0 + timedelta(minutes=minute)
        labels, _, _ = merge_labels(pd.Series("home", index=idx, dtype=object),
                                    [_event("cooking", at=at)])
        assert list(labels.index[labels == "cooking"]) == [pd.Timestamp(at).floor("30min")]


def test_recap_answer_is_about_its_window():
    next_morning = T0 + timedelta(hours=22)
    assert answer_moment(T0, next_morning) == T0 + timedelta(minutes=15)
    assert answer_moment(T0, (T0 + timedelta(minutes=31)).replace(tzinfo=None)) \
        == T0 + timedelta(minutes=31)               # SQLite hands back naive UTC


def test_influx_labels_come_back_oldest_first():
    """One table per source: the inbox correction was read BEFORE the tap it
    corrected, so the wrong answer won."""
    from hearth.adapters.influx_store import InfluxStore

    class Query:
        def query_data_frame(self, _):
            row = {"provenance": "confirmed", "window_ts": T0.timestamp(), "gold": False}
            return [pd.DataFrame([{**row, "_time": T0 + timedelta(hours=2), "label": "movie",
                                   "source": "inbox", "at_ts": T0.timestamp() + 900}]),
                    pd.DataFrame([{**row, "_time": T0 + timedelta(hours=1), "label": "cooking",
                                   "source": "notification"}])]
    store = InfluxStore.__new__(InfluxStore)
    store.query_api = Query()
    events = store.read_labels("alice", T0, T0 + timedelta(days=1))
    assert [e.label for e in events] == ["cooking", "movie"]
    assert events[0].at is None and events[1].at == T0 + timedelta(minutes=15)
    labels, _, _ = merge_labels(pd.Series("home", index=[pd.Timestamp(T0)], dtype=object), events)
    assert labels.iloc[0] == "movie"


@pytest.fixture
def api(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hearth.adapters.app_db import AppDb
    from hearth.api.router import build_api_router

    class Tsdb:
        def __init__(self): self.labels = []
        def write_label(self, ev): self.labels.append(ev)

    repo = AppDb(tmp_path / "t.db")
    repo.migrate()
    tsdb = Tsdb()
    app = FastAPI()
    app.include_router(build_api_router({"repo": repo, "tsdb": tsdb}), prefix="/api")
    return TestClient(app), repo, tsdb


def _question(repo, **kw):
    now = datetime.now(UTC)
    return repo.save_question(Question(**{
        "person_id": "alice", "window_ts": now - timedelta(minutes=32), "predicted": "home",
        "confidence": 0.5, "alternatives": ["cooking", "movie"], "asked": ["cooking", "movie"],
        "probabilities": {"cooking": 0.4, "movie": 0.3}, "channel": "notification", **kw}))


def test_late_tap_still_counts(api):
    client, repo, tsdb = api
    q = _question(repo)
    repo.expire_questions(datetime.now(UTC) + timedelta(minutes=1))
    assert repo.get_question(q.id).status == "expired"
    r = client.post("/api/feedback/action", json={"action": f"HEARTH_{q.id}_1"})
    assert r.json()["answer"] == "movie"
    assert abs(tsdb.labels[0].at - datetime.now(UTC)) < timedelta(minutes=1)
    # a second tap on the same notification changes nothing
    client.post("/api/feedback/action", json={"action": f"HEARTH_{q.id}_0"})
    assert len(tsdb.labels) == 1


def test_inbox_only_questions_leave_the_phone_budget_alone(api):
    _, repo, _ = api
    root = _question(repo)
    _question(repo, channel="inbox")
    _question(repo, parent_id=root.id)
    assert repo.questions_since("alice", datetime.now(UTC) - timedelta(days=1)) == 1


# ── questions: never home or away, always the activity ─────────────────────
class AskRepo:
    def __init__(self, **settings):
        self.saved, self.settings = [], {"timezone": "UTC", **settings}
    def activities(self): return ACTS
    def bindings(self): return [_tracker("person.alice", "phone")]
    def get_setting(self, k, d=None): return self.settings.get(k, d)
    def questions_since(self, *a): return 0
    def last_question(self, *a): return None
    def open_questions(self, *a): return []
    def question_windows_since(self, *a): return set()
    def persons(self): return [ALICE]
    def save_question(self, q):
        q.id = len(self.saved) + 1
        self.saved.append(q)
        return q


ALICE = Person(id="alice", name="Alice", notify_service="mobile_app_x", quiet_hours=(23, 6))


@pytest.fixture
def midday(monkeypatch):
    monkeypatch.setattr(active, "_utcnow", lambda: datetime(2026, 6, 1, 14, 0, tzinfo=UTC))
    monkeypatch.setattr(active.random, "random", lambda: 0.99)


@pytest.mark.asyncio
async def test_known_presence_is_never_a_question(midday):
    repo = AskRepo()
    for pred, presence in ((_pred(T0, "away", FACT_VERSION, conf=1.0), "away"),
                           (_pred(T0, "home", conf=0.4), "away"),
                           (_pred(T0, "home", conf=0.4), "unknown")):
        assert await active.maybe_ask(pred, ALICE, repo, None, presence=presence) is None


@pytest.mark.asyncio
async def test_home_question_offers_activities_only(midday):
    repo = AskRepo(**{"asking.policy": {"max_buttons": 8}})
    # 95% sure of "home" is not knowing what they're doing: no activity learned yet
    q = await active.maybe_ask(_pred(T0, conf=0.95, probs={"home": 0.95, "sleeping": 0.05}),
                               ALICE, repo, None, presence="home")
    assert sorted(q.alternatives[:-1]) == ["cooking", "gaming", "movie", "working"]
    assert q.alternatives[-1] == "home"


@pytest.mark.asyncio
async def test_home_question_reaches_the_phone_with_time_and_buttons(midday):
    from hearth.adapters.ha_rest import HaRestNotifier
    sent = {}
    for buttons in (3, 8):
        repo = AskRepo(**{"asking.policy": {"max_buttons": buttons}})
        n = HaRestNotifier.__new__(HaRestNotifier)
        n.repo, n.base_url = repo, ""

        async def post(service, payload): sent[buttons] = payload; return True
        n._post_notify = post
        await active.maybe_ask(_pred(T0, conf=0.6), ALICE, repo, n, presence="home")
    titles = {k: [a["title"] for a in v["data"]["actions"]] for k, v in sent.items()}
    assert len(titles[3]) == 3 and titles[3][-1] == "Other"
    assert titles[8][-1] == "Just at home" and len(titles[8]) == 5
    assert ":" in sent[8]["message"] and "Away" not in titles[3] + titles[8]


def test_follow_ups_reach_every_activity_but_never_away():
    seen, (batch, excluded) = [], home_options({"home": 0.9}, ACTS, {"sleeping"}, 3)
    asked = list(excluded)
    while batch:
        seen += batch
        asked += batch
        batch, _ = next_batch({"home": 0.9}, ACTS, asked, 3)
    assert sorted(seen) == ["cooking", "gaming", "home", "movie", "working"]
    assert seen[-1] == "home"


@pytest.mark.asyncio
async def test_harvest_asks_what_not_whether():
    day = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)

    def rows(start, slug, version):
        return [{"time": (start + timedelta(minutes=5 * i)).isoformat(), "predicted": slug,
                 "smoothed": slug, "confidence": 0.5, "model_version": version,
                 "probs": {slug: 0.5}} for i in range(12)]

    class Tsdb:
        def read_predictions(self, *a):
            return rows(day, "away", FACT_VERSION) + rows(day + timedelta(hours=1), "home", "v1")
        def read_labels(self, *a): return []

    repo = AskRepo()
    await harvest.run_harvest(repo, Tsdb())
    assert [q.predicted for q in repo.saved] == ["home"]
    assert "away" not in repo.saved[0].alternatives


# ── live prediction ────────────────────────────────────────────────────────
def test_previous_state_is_half_an_hour_back():
    """Transitions are learned in 30-min steps; live rows are 5 min apart, so
    the filter never found a "previous" window and never ran."""
    now = T0 + timedelta(hours=3)
    history = [_pred(now - timedelta(minutes=5 * i), "cooking" if i < 6 else "home")
               for i in range(1, 30)]
    assert previous_run(history, now) == ("home", 4)
    assert previous_run(history[:3], now) == (None, 0)


class LiveRepo(FakeRepo):
    def __init__(self, bindings):
        super().__init__()
        self._b = bindings
        self._models = [ModelRecord(id=1, person_id="alice", version="alice-v1", algo="rf",
                                    feature_set="f", trained_at=T0, promoted=True)]
    def bindings(self): return self._b
    def activities(self): return ACTS
    def rules(self): return []


class OneModel:
    def load(self, _):
        class M:
            def predict_proba(self, X):
                return pd.DataFrame({"home": 0.4, "away": 0.6}, index=X.index)
            def explain(self, X): return pd.DataFrame(index=X.index)
        return M()


@pytest.mark.parametrize("home_last, expected", [(0.0, "away"), (1.0, "home")])
def test_both_lanes_agree_with_the_tracker(monkeypatch, home_last, expected):
    from hearth.domain.inference import realtime
    now = pd.Timestamp.now(tz="UTC").floor("5min")
    row = pd.DataFrame({"phone_home_last": [home_last]}, index=[now - pd.Timedelta(minutes=30)])
    repo = LiveRepo([_tracker("person.alice", "phone")])
    ts = FakeTsdb(row, active_feature_set_version(repo))
    monkeypatch.setattr(realtime, "current_window_features", lambda *a: row)
    live = realtime.predict_current("alice", ts, repo, OneModel())
    grid = predict_person("alice", ts, repo, OneModel())[0]
    assert live.predicted == live.smoothed == grid.predicted == expected


def test_person_entity_overrules_forgotten_tablets():
    b = [_tracker("person.alice", "alice"), _tracker("device_tracker.tablet", "tablet")]
    row = pd.Series({"alice_home_last": 0.0, "tablet_home_last": 1.0})
    assert presence_state(row, b, "alice") == "away"
    assert presence_state(row, b[1:], "alice") == "home"
    assert presence_series(pd.DataFrame([row]), b, "alice").iloc[0] == "away"
    b[0].enabled = False
    assert presence_state(row, b, "alice") == "home"


@pytest.mark.asyncio
async def test_asks_when_the_realtime_lane_wrote_the_window(monkeypatch):
    now = pd.Timestamp.now(tz="UTC").floor("5min")
    start = now - pd.Timedelta(minutes=30)
    repo = LiveRepo([_tracker("person.alice", "phone")])
    repo.persons = lambda: [ALICE]
    ts = FakeTsdb(pd.DataFrame({"phone_home_last": [1.0]}, index=[start]),
                  active_feature_set_version(repo))
    ts.predictions.append(_pred(start.to_pydatetime(), "cooking", conf=0.5))
    considered = []

    async def spy(pred, person, repo, notifier, presence=None):
        considered.append((pred.predicted, presence))
    monkeypatch.setattr(active, "maybe_ask", spy)
    await predict_latest(ts, repo, OneModel(), notifier=object())
    assert considered == [("cooking", "home")]


# ── startup ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_connects_once_the_database_is_back():
    from hearth.main import wait_for_tsdb
    answers, restarts = iter([False, False, True]), []

    class Store:
        def ping(self): return next(answers)
    await asyncio.wait_for(
        wait_for_tsdb(Store(), lambda: restarts.append(1), interval=0.001), 2)
    assert restarts == [1]




# ── bed sensors ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("entity, options, value, occupied", [
    ("binary_sensor.bed", {}, 1.0, 1.0), ("binary_sensor.bed", {}, 0.0, 0.0),
    ("sensor.pad_v", {"threshold": 2.0, "occupied_when": "below"}, 3.15, 0.0),
    ("sensor.pad_v", {"threshold": 2.0, "occupied_when": "below"}, 0.6, 1.0),
    ("sensor.pad_v", {}, 3.0, 1.0)])
def test_bed_direction(entity, options, value, occupied):
    from hearth.domain.features.extractors import bed
    b = Binding(entity_id=entity, role=Role.BED, name="bed", options=options)
    assert bed(pd.Series([value] * 4), b)["occupied"] == occupied


# ── after a time switched off ──────────────────────────────────────────────
def test_windows_without_sensor_data_are_not_learned_from(fast):
    feats, truth = _world(4)
    names = ("laptop", "desk", "tv", "co2")
    dark = np.arange(len(feats)) < len(feats) // 2
    for n in names:
        feats[f"{n}_missing"] = dark.astype(float)
    feats["pad_missing"] = 1.0                  # one sensor that is always silent
    assert list(trainer.seen_windows(feats)) == list(~dark)
    assert not trainer.seen_windows(feats[dark]).any()
    repo = HomeRepo()
    ts = FakeTsdb(feats[dark], active_feature_set_version(repo))
    assert train_person("alice", ts, repo, FakeStore()) is None


def test_unreadable_model_hands_over_to_the_rules():
    class Broken:
        def load(self, _):
            raise ValueError("saved by another version")
    row = pd.DataFrame({"co2": [700.0]},
                       index=[pd.Timestamp.now(tz="UTC").floor("5min") - pd.Timedelta(minutes=30)])
    repo = LiveRepo([])
    ts = FakeTsdb(row, active_feature_set_version(repo))
    assert predict_person("alice", ts, repo, Broken())[0].model_version == "rules-v0"


def test_jobs_survive_a_busy_moment():
    from hearth.scheduler import build_scheduler
    sched = build_scheduler({"repo": HomeRepo(), "tsdb": None, "events": None})
    async def go():
        sched.start(paused=True)
        try:
            return [j.misfire_grace_time for j in sched.get_jobs()]
        finally:
            sched.shutdown(wait=False)
    grace = asyncio.run(go())
    assert grace and min(grace) >= 60


# ── a tap on the notification ──────────────────────────────────────────────
def test_tap_opens_the_answers_without_login(api):
    from hearth.security import answer_key
    client, repo, tsdb = api
    q = _question(repo)
    url = f"/api/answer/{q.id}/{answer_key(q.id)}"
    page = client.get(url)
    assert page.status_code == 200 and "Cooking" in page.text and "Movie" in page.text
    assert not tsdb.labels                              # looking is not answering
    assert client.get(f"/api/answer/{q.id}/{answer_key(q.id + 1)}").status_code == 404
    assert client.post(f"/api/answer/{q.id}/wrong/1").status_code == 404
    done = client.post(f"{url}/1")
    assert "noted" in done.text and [e.label for e in tsdb.labels] == ["movie"]


@pytest.mark.asyncio
async def test_new_devices_stay_off_the_phone():
    from hearth.domain.onboarding import device_watch
    assert not hasattr(device_watch, "_push")


def test_a_year_of_features_is_read_in_slices(monkeypatch):
    from hearth.adapters.influx_store import FEATURE_READ_DAYS, InfluxStore
    store, asked = InfluxStore.__new__(InfluxStore), []

    def part(person, fset, start, end):
        asked.append((start, end))
        extra = {"new_missing": 0.0, "new": 1.0} if len(asked) > 1 else {}
        return pd.DataFrame({"x": [1.0], **extra}, index=[pd.Timestamp(start)])
    monkeypatch.setattr(store, "_read_feature_slice", part, raising=False)
    out = store.read_features("alice", "f", T0, T0 + timedelta(days=365))
    assert asked[0][0] == T0 and asked[-1][1] == T0 + timedelta(days=365)
    assert all(b[0] == a[1] for a, b in zip(asked, asked[1:]))
    assert max(e - s for s, e in asked) <= timedelta(days=FEATURE_READ_DAYS)
    assert len(out) == len(asked) and out["new_missing"].iloc[0] == 1.0


def test_inbox_refuses_an_activity_that_does_not_exist(api):
    client, repo, tsdb = api
    repo.save_activity(Activity(slug="cooking", name="Cooking"))
    q = _question(repo)
    assert client.post(f"/api/inbox/{q.id}/answer", json={"answer": "flying"}).status_code == 400
    assert not tsdb.labels and repo.get_question(q.id).status == "open"
    assert client.post(f"/api/inbox/{q.id}/answer", json={"answer": "cooking"}).status_code == 200


# ── questions on a dashboard (also away from home) ─────────────────────────
def test_open_questions_carry_every_choice_in_plain_words(api):
    from hearth.domain.labeling.board import open_board
    from hearth.domain.schemas import Activity
    _, repo, _ = api
    for slug, name in (("away", "Away"), ("home", "Home"), ("cooking", "Cooking"),
                       ("movie", "Movie"), ("deep_work", "Deep work")):
        repo.save_activity(Activity(slug=slug, name=name))
    q = _question(repo, alternatives=["cooking", "home"], asked=["away", "cooking", "home"])
    [b] = open_board(repo, "alice")
    assert b["id"] == q.id and b["text"].startswith("What were you doing at ")
    assert [c["title"] for c in b["choices"]] == ["Cooking", "Home, awake"]
    # also what Hearth had ruled out: the answer must be able to correct it
    assert {c["choice"] for c in b["more"]} == {"away", "movie", "deep_work"}
    assert open_board(repo, "bob") == []


def test_answer_by_name_and_skip(api):
    from hearth.domain.schemas import Activity
    client, repo, tsdb = api
    repo.save_activity(Activity(slug="deep_work", name="Deep work"))
    a, b = _question(repo), _question(repo)

    def act(x):
        return client.post("/api/feedback/action", json={"action": x})
    assert act(f"HEARTH_{a.id}_dancing").status_code == 400
    assert act(f"HEARTH_{a.id}_deep_work").json()["answer"] == "deep_work"
    assert act(f"HEARTH_{b.id}_skip").json()["ok"]
    assert [e.label for e in tsdb.labels] == ["deep_work"]
    assert repo.open_questions("alice") == []


@pytest.mark.asyncio
async def test_questions_are_sent_to_ha_when_they_change(api, monkeypatch):
    from hearth.adapters import ha_rest
    _, repo, _ = api
    repo.set_connection("ha", "http://ha", "t")
    sent = []

    class Reply:
        status = 200
        def raise_for_status(self): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass

    class Session:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def post(self, url, json, **k):
            sent.append((url, json["state"]))
            return Reply()
    monkeypatch.setattr(ha_rest.aiohttp, "ClientSession", Session)
    n = ha_rest.HaRestNotifier(repo)
    await n.publish_questions("alice")
    await n.publish_questions("alice")
    q = _question(repo)
    await n.publish_questions("alice")
    repo.supersede_question(q.id)
    await n.publish_questions("alice")
    url = "http://ha/api/states/sensor.hearth_alice_questions"
    assert sent == [(url, "0"), (url, "1"), (url, "0")]


@pytest.mark.asyncio
async def test_a_tap_opens_the_dashboard_page_when_there_is_one(api, monkeypatch):
    from hearth.adapters.ha_rest import HaRestNotifier
    from hearth.domain.schemas import Person
    _, repo, _ = api
    n, sent = HaRestNotifier(repo), []

    async def post(service, payload):
        sent.append(payload["data"]["url"])
        return True
    monkeypatch.setattr(n, "_post_notify", post)
    alice, q = Person(id="alice", name="Alice", notify_service="mobile_app_x"), _question(repo)
    await n.ask(q, alice)
    repo.set_setting("questions.page", "/my-dashboard/questions")
    await n.ask(q, alice)
    assert "/api/answer/" in sent[0] and sent[1] == "/my-dashboard/questions"


@pytest.mark.asyncio
@pytest.mark.parametrize("label,asked", [("away", 0), ("home", 1)])
async def test_no_old_questions_while_travelling(label, asked, monkeypatch):
    from types import SimpleNamespace
    from hearth.domain.labeling import harvest
    from hearth.domain.training import label_quality
    now = datetime.now(UTC)
    saved = []
    repo = SimpleNamespace(
        get_setting=lambda k, d=None: d, set_setting=lambda k, v: None,
        persons=lambda: [SimpleNamespace(id="a", enabled=True, has_device=False)],
        open_questions=lambda p: [], question_windows_since=lambda p, s: set(),
        activities=lambda: [], bindings=lambda: [], save_question=saved.append)
    rows = [{"time": (now + timedelta(minutes=5 * i)).isoformat(), "predicted": label,
             "smoothed": label, "confidence": 0.9, "model_version": "fact-v0"}
            for i in range(12)]
    tsdb = SimpleNamespace(read_predictions=lambda *a: rows, read_labels=lambda *a: [])
    monkeypatch.setattr(label_quality, "suspects_to_ask", lambda *a, **k: [
        {"ts": now.isoformat(), "given": "cooking", "suggested": "movie"}])
    monkeypatch.setattr(label_quality, "mark_asked", lambda *a: None)
    await harvest.run_harvest(repo, tsdb)
    assert len(saved) == asked


def test_own_words_become_an_activity_under_home(api):
    from hearth.domain.labeling.board import open_board
    from hearth.domain.labeling.own_words import clean
    from hearth.domain.schemas import Activity
    client, repo, tsdb = api
    home = repo.save_activity(Activity(slug="home", name="Home"))
    repo.save_activity(Activity(slug="deep_work", name="Deep work", parent_id=home.id))

    def answer(words):
        q = _question(repo)
        return client.post("/api/feedback/action",
                           json={"action": f"HEARTH_{q.id}_own:{words}"})
    assert answer("  reading a\nbook ").json()["answer"] == "reading_a_book"
    assert answer("Reading a BOOK").json()["answer"] == "reading_a_book"    # no double
    assert answer("deep work").json()["answer"] == "deep_work"              # exists
    assert answer("skip").json()["answer"] == "own_skip"
    assert answer(" <> ").status_code == 400
    assert clean("<b>Zug</b> [x](y)" + "a" * 60) == ("bZug/b x(y)" + "a" * 60)[:40]
    new = next(a for a in repo.activities() if a.slug == "reading_a_book")
    assert (new.name, new.parent_id) == ("Reading a book", home.id)
    # next time it is a tap
    _question(repo)
    assert "Reading a book" in [o["title"] for o in open_board(repo, "alice")[0]["more"]]


def test_own_words_stay_out_of_ai_prompts(api):
    from hearth.adapters.openrouter_llm import OpenRouterAdvisor
    from hearth.domain.labeling.own_words import activity_for
    from hearth.domain.schemas import Activity
    _, repo, _ = api
    repo.save_activity(Activity(slug="home", name="Home"))
    activity_for(repo, "something private")
    assert "private" not in OpenRouterAdvisor(repo)._household_activities()


def test_a_word_typed_once_is_not_a_class_yet(api):
    from hearth.domain.labeling.own_words import MIN_ANSWERS, activity_for, too_few
    from hearth.domain.schemas import LabelEvent, Provenance
    _, repo, _ = api
    slug = activity_for(repo, "painting")
    now = datetime.now(UTC)
    events = [LabelEvent(person_id="alice", window_ts=now - timedelta(hours=i), label=slug,
                         provenance=Provenance.CONFIRMED, source="notification")
              for i in range(MIN_ANSWERS)]
    assert too_few(repo, []) == too_few(repo, events[:-1]) == {slug}
    assert too_few(repo, events) == set()


def test_earlier_questions_can_be_answered_and_corrected(api):
    from hearth.domain.labeling.board import earlier_board
    from hearth.domain.schemas import Activity
    client, repo, tsdb = api
    for slug in ("home", "cooking", "movie"):
        repo.save_activity(Activity(slug=slug, name=slug.capitalize()))

    def act(x):
        return client.post("/api/feedback/action", json={"action": x}).json()

    def answers():
        return {e["id"]: e["answer"] for e in earlier_board(repo, "alice")}
    missed = _question(repo)
    repo.expire_questions(datetime.now(UTC) + timedelta(minutes=1))
    forgot, replaced = _question(repo), _question(repo)
    act(f"HEARTH_{forgot.id}_skip")
    follow = act(f"HEARTH_{replaced.id}_more")["followup"]
    act(f"HEARTH_{follow}_home")
    assert answers() == {missed.id: None, forgot.id: "skip", follow: "home"}

    act(f"HEARTH_{missed.id}_movie")
    act(f"HEARTH_{missed.id}_cooking")              # a correction
    act(f"HEARTH_{missed.id}_cooking")              # the same again: nothing
    act(f"HEARTH_{missed.id}_0")                    # an old button: nothing
    act(f"HEARTH_{forgot.id}_movie")
    act(f"HEARTH_{replaced.id}_movie")              # its follow-up has the answer
    assert answers() == {missed.id: "cooking", forgot.id: "movie", follow: "home"}
    assert [e.label for e in tsdb.labels] == ["home", "movie", "cooking", "movie"]
    assert next(e for e in earlier_board(repo, "alice")
                if e["id"] == follow)["answer_title"] == "Home, awake"
