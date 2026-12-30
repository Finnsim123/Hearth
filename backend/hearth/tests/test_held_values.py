"""HA reports changes only: a value counts until the next one, within limits."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd

from hearth.domain.features.pipeline import (compute_features, held_bindings, load_prepared,
                                             prepare, window_grid)
from hearth.domain.schemas import Binding, Role

T0 = datetime(2026, 6, 1, 18, tzinfo=timezone.utc)
PS = Binding(entity_id="media_player.console", role=Role.MEDIA, name="console")
FOCUS = Binding(entity_id="binary_sensor.focus", role=Role.FOCUS, name="focus")
TEMP = Binding(entity_id="sensor.temp", role=Role.ENV, name="temp")
ALL = [PS, FOCUS, TEMP]


def at(hours):
    return T0 + timedelta(hours=hours)


class Store:
    """Keeps (time, name, value) like hearth_raw does."""
    def __init__(self, rows):
        self.rows = rows

    def _wide(self, rows):
        s = {}
        for t, n, v in rows:
            s.setdefault(n, {})[t] = v
        return pd.concat({n: pd.Series(v) for n, v in s.items()}, axis=1) if s else pd.DataFrame()

    def read_raw(self, bindings, start, end):
        return self._wide([r for r in self.rows if start <= r[0] < end])

    def read_last_before(self, bindings, t, lookback):
        names = {b.name for b in bindings}
        last = {n: (a, n, v) for a, n, v in sorted(self.rows)
                if t - lookback <= a < t and n in names}
        return self._wide(last.values())


def feats(rows, start, end):
    prepared = load_prepared(Store(rows), ALL, start, end)
    return compute_features(prepared, ALL, window_grid(start, end, 30), "UTC", [], [])


def temps(a, b):
    """A thermometer that reports every half hour, so the recording is up."""
    return [(at(a + i / 2), "temp", 20.0 + i % 2) for i in range(int((b - a) * 2))]


def test_a_long_film_or_night_stays_on_until_it_ends():
    rows = temps(-12, 12) + [(at(0), "console", "playing"), (at(4), "console", "idle"),
                             (at(5), "focus", 1.0), (at(11), "focus", 0.0)]
    f = feats(rows, at(2), at(12))
    assert f["console_playing"].loc[at(2):at(3)].eq(1).all()      # said before the pre-roll
    assert f["console_playing"].loc[at(4.5):].eq(0).all()
    assert f["focus_on_last"].loc[at(5.5):at(10)].eq(1).all()
    assert f["focus_on_last"].loc[at(11):].eq(0).all()


def test_a_dead_sensor_stops_counting():
    f = feats(temps(-14, 6) + [(at(-13), "focus", 1.0)], at(-2), at(5))
    assert f["focus_on_last"].loc[at(-2)] == 1
    assert f["focus_on_last"].loc[at(1):].eq(0).all()
    assert f["focus_missing"].loc[at(1):].eq(1).all()


def test_nothing_is_carried_across_a_hole_in_the_recording():
    rows = temps(-4, 0) + [(at(-1), "console", "playing")] + temps(6, 10)
    f = feats(rows, at(-2), at(10))
    assert f["console_playing"].loc[at(0)] == 1                   # a short silence is fine
    assert f["console_missing"].loc[at(3):].eq(1).all()


def test_the_quiet_last_minutes_are_known_too():
    raw = pd.DataFrame({"console": ["playing"]}, index=pd.DatetimeIndex([at(0)]))
    p = prepare(raw, [PS], at(1))
    assert p.index[-1] == at(1) and p["console"].iloc[-1] == "playing"


def test_a_plug_switch_is_on_or_off_not_watts():
    from hearth.domain.features.extractors import power
    b = Binding(entity_id="switch.console", role=Role.POWER, name="p")
    assert power(pd.Series([1.0]), b)["on"] == 1
    assert power(pd.Series([0.0]), b)["on"] == 0
    assert held_bindings(ALL) == ALL
