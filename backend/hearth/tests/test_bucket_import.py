"""Import from HA's own InfluxDB bucket: words win over their number twins."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from hearth.adapters.influx_import import import_history
from hearth.adapters.influx_store import coerce_value
from hearth.domain.schemas import Binding, Role

START = datetime(2026, 6, 1, tzinfo=timezone.utc)


def run_import(binding, rows):
    """rows: (minute, field, value) as the bucket returns them."""
    written = []

    class Store:
        class query_api:
            @staticmethod
            def query_data_frame(flux):
                if "_measurement ==" in flux:
                    return pd.DataFrame()
                return pd.DataFrame([{"_time": START + timedelta(minutes=m),
                                      "_field": f, "_value": v} for m, f, v in rows])

        @staticmethod
        def write_raw(b, states):
            written.extend(coerce_value(b, s.state)[1] for s in states)

    import_history(Store(), "ha", [binding], START, START + timedelta(days=1))
    return written


def b(role, eid="x.y"):
    return Binding(entity_id=eid, role=role, name="s")


def test_home_stays_home_when_written_twice():
    rows = [(0, "state", "home"), (5, "state", "not_home"),
            (0, "value", 1.0), (5, "value", 0.0)]
    assert run_import(b(Role.PERSON), rows) == ["home", "not_home"]


def test_player_keeps_its_words():
    rows = [(0, "state", "playing"), (5, "state", "idle"), (5, "value", 0.0)]
    assert run_import(b(Role.MEDIA), rows) == ["playing", "idle"]


def test_numbers_still_come_in():
    assert run_import(b(Role.MEDIA), [(0, "value", 2.0)]) == ["2.0"]      # client count
    assert run_import(b(Role.POWER), [(0, "value", 41.5)]) == [41.5]
    assert run_import(b(Role.PRESENCE), [(0, "state", "on"), (0, "value", 1.0)]) == [1.0, 1.0]


@pytest.mark.parametrize("state,stored", [
    ("home", "home"), (1.0, "home"), ("not_home", "not_home"), (0.0, "not_home"),
    ("Some place", "not_home"), ("unavailable", None)])
def test_no_place_name_is_ever_stored(state, stored):
    assert coerce_value(b(Role.PERSON, "person.a"), state) == ("str", stored)


def test_same_name_in_another_domain_is_not_mixed_in():
    asked = []

    class Store:
        class query_api:
            @staticmethod
            def query_data_frame(flux):
                asked.append(flux)
                return pd.DataFrame()

    import_history(Store(), "ha", [b(Role.MEDIA, "media_player.phone")],
                   START, START + timedelta(days=1))
    assert any('r["entity_id"] == "phone"' in q and 'r["domain"] == "media_player"' in q
               for q in asked)
