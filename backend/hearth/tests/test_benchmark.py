"""The benchmark must tell apart: sensors that know, and sensors that don't."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from hearth.domain.features.registry import active_feature_set_version
from hearth.domain.schemas import Binding, Person, Role, Rule
from hearth.tests.test_training import FakeRepo, FakeTsdb
from hearth.tools import benchmark


class Home(FakeRepo):
    def __init__(self):
        super().__init__()
        self._rules = [Rule(activity_slug="gaming", priority=10, predicate={
            "all": [{"feat": "console_playing", "op": "==", "value": 1}]})]
    def persons(self): return [Person(id="alice", name="Alice")]
    def bindings(self):
        return [Binding(entity_id=f"sensor.{n}", role=Role.MEDIA, name=n)
                for n in ("console", "console_plug", "tv_power", "desk", "noise")]


@pytest.mark.parametrize("informative", [True, False])
def test_hidden_console_is_found_only_if_the_desk_knows(monkeypatch, informative):
    monkeypatch.setattr(benchmark, "MODELS", {k: benchmark.MODELS[k] for k in
                        ("most common", "clock only", "random forest (now)")})
    idx = pd.date_range(end=pd.Timestamp.now(tz="UTC").floor("30min"), periods=8 * 7 * 48,
                        freq="30min")
    r = np.random.default_rng(0)
    gaming = r.random(len(idx)) < .15
    X = pd.DataFrame({"console_playing": gaming.astype(float),
                      "console_plug_w": gaming * 90.0, "tv_power_w": gaming * 60.0,
                      "mob_rooms_active": gaming * 1.0,
                      "desk_frac": (gaming if informative else r.random(len(idx)) < .15)
                      + r.normal(0, .2, len(idx)),
                      "noise_mean": r.normal(0, 1, len(idx))}, index=idx)
    repo = Home()
    repo.set_setting("ha.entity_device", {"sensor.console": "d1", "sensor.console_plug": "d1"})
    out = benchmark.run(FakeTsdb(X, active_feature_set_version(repo)), repo, jobs=1,
                        hide=["tv_power", "unknown"])
    s = out["alice"]["sensors"]
    assert s["hidden sensors"] == 3 and s["columns left"] == 2
    score = s["models"]["random forest (now)"]["score"]
    assert abs(s["models"]["clock only"]["score"] - .5) < .1
    if informative:
        assert score > .9
        assert next(iter(s["most useful sensors (score lost without)"])) == "desk"
    else:
        assert abs(score - .5) < .1
    assert "too few answers" in out["alice"]["answers"]["note"]
