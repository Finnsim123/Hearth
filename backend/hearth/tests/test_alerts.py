"""Alerts for real problems, and no hammering on a refused key."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from hearth.adapters import ha_gate
from hearth.domain import health
from hearth.domain.issue_notify import push_lasting_issues
from hearth.domain.llm_notify import check_llm_credits


class Repo:
    def __init__(self): self.s = {}
    def get_setting(self, k, d=None): return self.s.get(k, d)
    def set_setting(self, k, v): self.s[k] = v
    def persons(self): return [SimpleNamespace(id="a", notify_system=True),
                               SimpleNamespace(id="b", notify_system=False)]


class Phone:
    def __init__(self): self.got = []

    async def notify(self, person, title, message, data=None):
        self.got.append((person.id, title))
        return True


@pytest.mark.asyncio
async def test_a_lasting_problem_is_pushed_once_and_a_blip_never():
    repo, phone, t = Repo(), Phone(), datetime.now(timezone.utc)
    for minute in range(0, 60, 5):
        health.record_issue(repo, "influx_unreachable", "I can't reach your database", "x")
        await push_lasting_issues(repo, phone, t + timedelta(minutes=minute))
        assert len(phone.got) == (minute >= 15)
    assert phone.got == [("a", "Hearth: I can't reach your database")]
    health.clear_issue(repo, "influx_unreachable")
    await push_lasting_issues(repo, phone, t + timedelta(minutes=90))
    health.record_issue(repo, "influx_unreachable", "again", "x")
    await push_lasting_issues(repo, phone, t + timedelta(minutes=95))
    assert len(phone.got) == 1


@pytest.mark.asyncio
async def test_failed_training_is_pushed_right_away_and_not_every_day():
    repo, phone, t = Repo(), Phone(), datetime.now(timezone.utc)
    for day in range(3):
        health.record_issue(repo, "training_failed", "I couldn't train a model", "x")
        await push_lasting_issues(repo, phone, t + timedelta(days=day))
    assert len(phone.got) == 1


@pytest.mark.asyncio
async def test_no_ai_credits_reaches_the_phone_once():
    repo, phone = Repo(), Phone()
    repo.set_setting("llm.status", {"ok": False, "code": 402})
    await check_llm_credits(repo, phone)
    await check_llm_credits(repo, phone)
    assert phone.got == [("a", "Hearth: AI credits used up")]


def test_a_refused_key_is_left_alone(monkeypatch):
    conn, now = {"url": "http://ha", "token": "old"}, [1000.0]
    monkeypatch.setattr(ha_gate, "_seen", {})
    monkeypatch.setattr(ha_gate.time, "monotonic", lambda: now[0])
    tries = 0
    for _ in range(1000):                       # a push or reconnect every minute
        now[0] += 60
        try:
            ha_gate.check(conn)
        except ha_gate.HaRefused:
            continue
        tries += 1
        with pytest.raises(ha_gate.HaRefused):
            ha_gate.verify(conn, SimpleNamespace(status=401))
    assert tries == ha_gate.MAX_REFUSALS        # HA bans after 10
    ha_gate.check({**conn, "token": "new"})     # a new key works at once


def test_an_accepted_key_starts_clean(monkeypatch):
    conn = {"url": "http://ha", "token": "t"}
    monkeypatch.setattr(ha_gate, "_seen", {})
    ha_gate.refused(conn)
    ha_gate.accepted(conn)
    ha_gate.check(conn)
