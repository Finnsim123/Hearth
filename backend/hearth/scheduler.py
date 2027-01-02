"""Job registry — all periodic work in one place (APScheduler).

| job              | cadence            | entrypoint                          |
|------------------|--------------------|--------------------------------------|
| window_builder   | every 5 min (cfg)  | features.pipeline.build_latest_windows |
| ingest           | long-running task  | domain.ingest.run_ingest             |
(training / discovery jobs land in Phase 2/4)
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .config import settings
from .domain.features.pipeline import build_latest_windows
from .domain.ingest import run_ingest
from .domain.inference.predictor import predict_latest
from .domain.labeling.active import expire_stale_questions
from .domain.milestones import check_milestones
from .domain.training.trainer import train_person

log = logging.getLogger(__name__)


def build_scheduler(deps: dict) -> AsyncIOScheduler:
    """deps: {'repo': AppRepo, 'tsdb': TimeSeriesStore|None, 'events': EventSource|None}"""
    # predictions hold the loop for a second or so; with APScheduler's default
    # one second of grace, every job due at that same moment was skipped
    scheduler = AsyncIOScheduler(
        timezone="UTC", job_defaults={"misfire_grace_time": 300, "coalesce": True})
    repo, tsdb, events = deps.get("repo"), deps.get("tsdb"), deps.get("events")

    # ── governor: sense load, gate heavy jobs, alert on sustained pressure ──
    from .domain.system import runtime as gov_runtime
    from .domain.system.governor import DISCOVERY, IMPORT, TRAINING, GovernorState, admit
    from .domain.system.vitals import heaviness_index

    def _governor_tick() -> None:
        try:
            v, state = gov_runtime.refresh()
        except Exception:
            return
        try:                                   # rolling history for the Vitals page
            hist = repo.get_setting("system.vitals.history")
            hist = hist if isinstance(hist, list) else []
            hist.append({"t": v.ts.isoformat(), "cpu": round(v.cpu_pct, 1),
                         "temp": v.temp_c, "mem": round(v.mem_pct, 1), "watts": v.watts,
                         "h": round(heaviness_index(v, gov_runtime.config()), 3),
                         "state": state.name.lower()})
            repo.set_setting("system.vitals.history", hist[-180:])
        except Exception:
            pass
        from .domain.health import clear_issue, record_issue
        if state >= GovernorState.HIGH:        # surface on the buddy (same channel)
            record_issue(repo, "system_heavy", "Hearth is running heavy",
                         f"System load is {state.name.lower()} — I've paused heavy work "
                         "and kept predictions live. It resumes automatically when load "
                         "eases.", cta={"label": "System", "href": "/system"})
        else:
            clear_issue(repo, "system_heavy")

    scheduler.add_job(_governor_tick, "interval", seconds=60,
                      id="governor", max_instances=1, coalesce=True)

    def _admit(kind: str) -> bool:
        """Gate a heavy job on the current governor state (inference is never gated)."""
        try:
            return admit(kind, gov_runtime.state())
        except Exception:
            return True

    def _influx_down(exc: Exception) -> bool:
        """Does this look like InfluxDB being unreachable / timing out (vs a real
        bug)? Match on the connectivity vocabulary urllib3/influxdb raise."""
        s = f"{type(exc).__name__} {exc}".lower()
        return any(k in s for k in (
            "timed out", "timeout", "connection", "max retries",
            "newconnectionerror", "protocolerror", "8086"))

    def _guard_influx(exc: Exception, what: str) -> None:
        """Surface a database-unreachable hiccup on the buddy (the user asked for
        these to be visible), or log a genuine bug normally."""
        from .domain.health import record_issue
        if _influx_down(exc):
            record_issue(repo, "influx_unreachable", "I can't reach your database",
                         "InfluxDB isn't responding — features and predictions are "
                         "paused until it's back. Check it's running and reachable.",
                         cta={"label": "Logs", "href": "/settings#logs"})
        else:
            log.exception("%s failed", what)

    if tsdb is not None:
        def _window_builder() -> None:
            from .domain.health import clear_issue
            try:
                build_latest_windows(tsdb, repo)
                clear_issue(repo, "influx_unreachable")
            except Exception as exc:                       # noqa: BLE001
                _guard_influx(exc, "window builder")

        scheduler.add_job(_window_builder, "interval",
                          seconds=settings.window_builder_interval,
                          id="window_builder", max_instances=1, coalesce=True)

    if tsdb is not None:
        async def _inference() -> None:
            from .domain.health import clear_issue
            try:
                await predict_latest(tsdb, repo, deps.get("models"),
                                     deps.get("publisher"), deps.get("notifier"))
                clear_issue(repo, "influx_unreachable")
            except Exception as exc:                       # noqa: BLE001
                _guard_influx(exc, "inference")

        scheduler.add_job(_inference, "interval", minutes=5,
                          id="inference", max_instances=1, coalesce=True)

        def _set_training(running: bool) -> None:
            repo.set_setting("training.status",
                             {"running": running, "at": datetime.now(timezone.utc).isoformat()})

        def _audit_bindings() -> None:
            # the ACT half of the self-awareness loop: after models change, check
            # whether any lean on a device's AMBIENT entity while its direct
            # sibling sits unused — findings become one-tap advisories.
            from .domain.binding_audit import run_binding_audit
            try:
                n = len(run_binding_audit(repo))
                if n:
                    log.info("binding audit: %d finding(s) raised", n)
            except Exception:
                log.exception("binding audit failed")

        def _train_all() -> None:
            # ADAPTIVE cadence (training/cadence.py): training takes seconds, so a
            # young model retrains DAILY while it's still improving; once the
            # promotion gate keeps saying "no better" it backs off to every 3 days,
            # then weekly. A promoted improvement or a burst of new confirmed
            # labels snaps it back to daily.
            from .domain.health import clear_issue, record_issue
            from .domain.training.cadence import should_train
            if not _admit(TRAINING):
                log.info("training deferred — system %s",
                         gov_runtime.state().name.lower())
                return
            _set_training(True)
            tried = ok = 0
            try:
                for person in repo.persons():
                    if not person.enabled:
                        continue
                    if not should_train(repo, person.id):
                        continue                    # not due yet — stable model
                    tried += 1
                    try:
                        train_person(person.id, tsdb, repo, deps.get("models"))
                        ok += 1
                    except Exception:
                        log.exception("training failed for %s", person.id)
            finally:
                _set_training(False)
            if tried and ok == 0:       # every model failed → surface it
                record_issue(repo, "training_failed", "I couldn't train a model",
                             "The latest training run failed for everyone — check the logs.",
                             cta={"label": "Logs", "href": "/settings#logs"})
            elif ok:
                clear_issue(repo, "training_failed")
                _audit_bindings()       # fresh models → immediately re-audit
                _selection_trials()     # …and let selection act on the strikes

        def _selection_trials() -> None:
            # the acting half of feature selection: prune features with enough
            # strikes (challenger must pass the gate) / audition old drops back in
            from .domain.training.selection import run_selection_trial
            for person in repo.persons():
                if not person.enabled:
                    continue
                try:
                    res = run_selection_trial(person.id, tsdb, repo)
                    if res.get("adopted"):
                        log.info("selection trial (%s): %s adopted — %s",
                                 person.id, res.get("mode"),
                                 res.get("dropped") or res.get("readmitted"))
                except Exception:
                    log.exception("selection trial failed for %s", person.id)

        scheduler.add_job(_train_all, "cron", hour=3,
                          id="adaptive_training", max_instances=1)

        async def _weekly_newsletter() -> None:
            # Sunday morning recap, after the overnight retrain so accuracy is
            # fresh. No-ops cleanly when SMTP is off or nobody opted in.
            from .domain.behaviour.newsletter_service import send_weekly
            try:
                await send_weekly(deps)
            except Exception:
                log.exception("weekly newsletter failed")

        scheduler.add_job(_weekly_newsletter, "cron", day_of_week="sun", hour=8,
                          id="weekly_newsletter", max_instances=1)

        def _first_train_if_ready() -> None:
            """Cold-start accelerator: a fresh no-history install shouldn't wait
            until Sunday for its first model. As soon as a person has enough
            feature windows, train + promote — then this becomes a no-op."""
            if not _admit(TRAINING):
                return
            from .domain.features.registry import active_feature_set_version
            from .domain.training.trainer import MIN_TRAIN_WINDOWS
            fset = active_feature_set_version(repo)
            now = datetime.now(timezone.utc)
            for person in repo.persons():
                if not person.enabled:
                    continue
                if any(m.promoted for m in repo.models(person.id)):
                    continue                                  # already live
                try:
                    feats = tsdb.read_features(person.id, fset, now - timedelta(weeks=8), now)
                    if len(feats) < MIN_TRAIN_WINDOWS:
                        continue
                    _set_training(True)
                    train_person(person.id, tsdb, repo, deps.get("models"))
                    _audit_bindings()   # the very first model deserves a check too
                except Exception:
                    log.exception("first-train check failed for %s", person.id)
                finally:
                    _set_training(False)

        scheduler.add_job(_first_train_if_ready, "interval", minutes=30,
                          id="first_train", max_instances=1, coalesce=True)
        # daily backstop: catches applied fixes, importance drift between trains,
        # and installs upgraded from before the audit existed
        scheduler.add_job(_audit_bindings, "interval", hours=24,
                          id="binding_audit", max_instances=1, coalesce=True)

        async def _confirm_yesterday() -> None:
            # morning label harvest: segment yesterday's predictions into runs,
            # ask about the flappy/uncertain ones + ONE random gold probe —
            # batched into the Inbox with a single summary push, so the label
            # supply grows without spending the live asking budget.
            from .domain.labeling.harvest import run_harvest
            try:
                await run_harvest(repo, tsdb, deps.get("notifier"))
            except Exception:
                log.exception("confirm-yesterday harvest failed")

        scheduler.add_job(_confirm_yesterday, "cron", hour=8, minute=15,
                          id="label_harvest", max_instances=1)

        def _drift_check() -> None:
            from .domain.training.drift import run_drift_check
            try:
                run_drift_check(tsdb, repo, deps.get("models"))
            except Exception:
                log.exception("drift check failed")

        # daily: detect feature/regime drift (train window vs recent) before it
        # silently degrades predictions; flags features and can trigger a retrain
        scheduler.add_job(_drift_check, "interval", hours=24,
                          id="drift_check", max_instances=1, coalesce=True)

        def _foundational_verdicts() -> None:
            # score each bound foundational sensor (away/asleep) so only ones that
            # EARN it bypass the model; degraded ones auto-demote to a hint (§7a)
            from .domain.foundational.facts import run_verdicts
            try:
                run_verdicts(tsdb, repo)
            except Exception:
                log.exception("foundational verdict scoring failed")

        scheduler.add_job(_foundational_verdicts, "interval", hours=24,
                          id="foundational_verdicts", max_instances=1, coalesce=True)

        def _marker_timing() -> None:
            # learn each transition marker's lead/lag + reliability from history
            from .domain.markers import learn_marker_timing
            try:
                learn_marker_timing(repo, tsdb)
            except Exception:
                log.exception("marker timing learning failed")

        scheduler.add_job(_marker_timing, "interval", hours=24,
                          id="marker_timing", max_instances=1, coalesce=True)

        def _advisory_scan() -> None:
            # turn coverage blind-spots + poor model health into standing advisories
            # the buddy can surface (foundational demotions are produced inline above)
            from .domain.advisory_scan import refresh_system_advisories
            try:
                refresh_system_advisories(repo)
            except Exception:
                log.exception("advisory scan failed")

        scheduler.add_job(_advisory_scan, "interval", hours=24,
                          id="advisory_scan", max_instances=1, coalesce=True)

        def _discover_all() -> None:
            if not _admit(DISCOVERY):
                log.info("discovery deferred — system %s", gov_runtime.state().name.lower())
                return
            from .domain.discovery.clustering import run_discovery
            run_discovery(tsdb, repo)

        # Saturday: fresh pattern candidates waiting in the UI before Sunday's
        # retrain — name one and the very next training run learns from it.
        scheduler.add_job(_discover_all, "cron", day_of_week="sat", hour=4,
                          id="weekly_discovery", max_instances=1)
        scheduler.add_job(expire_stale_questions, "interval", hours=6,
                          args=[repo], id="question_expiry")

        if events is not None:
            async def _sync_inventory() -> None:
                if not _admit(IMPORT):
                    return
                from .domain.onboarding.inventory_sync import sync_inventory
                await sync_inventory(repo, events, use_llm=False)

            # daily: pick up new sensors / renamed entities / new HA areas
            scheduler.add_job(_sync_inventory, "interval", hours=24,
                              id="inventory_sync", max_instances=1, coalesce=True)

            # New-device detection, three tiers so it feels instant without polling
            # the heavy entity list: (1) event-driven — react to HA's
            # device_registry_updated within seconds; (2) a cheap 10-min poll of just
            # the device-id set as a safety net if the subscription drops; (3) a daily
            # full scan as a backstop. The full scan itself runs only on a real change.
            async def _scan() -> None:
                from .domain.onboarding.device_watch import scan_new_nodes
                try:
                    await scan_new_nodes(repo, events)
                except Exception:
                    log.exception("device scan failed")

            async def _registry_watch_forever() -> None:
                # debounce HA's burst of registry events (a new device also registers
                # its entities) into a single scan ~45 s after things settle.
                dirty = asyncio.Event()

                async def _watch() -> None:
                    async for _ in events.watch_registry():
                        dirty.set()

                async def _consume() -> None:
                    while True:
                        await dirty.wait()
                        await asyncio.sleep(45)
                        dirty.clear()
                        await _scan()

                while True:
                    # gather() does NOT cancel siblings when one coroutine
                    # raises — each crash+restart would leave the old _consume
                    # alive on the same dirty event (duplicate scans). Create
                    # explicit tasks and cancel BOTH before restarting.
                    tasks = [asyncio.create_task(_watch()),
                             asyncio.create_task(_consume())]
                    try:
                        await asyncio.gather(*tasks)
                    except asyncio.CancelledError:
                        for t in tasks:
                            t.cancel()
                        raise
                    except Exception:
                        log.exception("registry watch crashed — restarting in 10 s")
                        for t in tasks:
                            t.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        await asyncio.sleep(10)

            deps["registry_coro"] = _registry_watch_forever   # started from main.py

            _dev_ids: dict = {"seen": None}

            async def _registry_poll() -> None:
                try:
                    ids = await events.list_device_ids()
                except Exception:
                    return
                prev, _dev_ids["seen"] = _dev_ids["seen"], ids
                if prev is not None and (ids - prev):          # a new device id appeared
                    await _scan()

            scheduler.add_job(_registry_poll, "interval", minutes=10,
                              id="registry_poll", max_instances=1, coalesce=True)
            scheduler.add_job(_scan, "interval", hours=24,
                              id="device_watch", max_instances=1, coalesce=True)

    if deps.get("notifier") is not None:
        async def _llm_credit_watch() -> None:
            # push through HA once when the AI key runs dry / gets rate-limited
            from .domain.llm_notify import check_llm_credits
            try:
                await check_llm_credits(repo, deps["notifier"])
            except Exception:
                log.exception("llm credit watch failed")

        async def _issue_watch() -> None:
            # database down, nothing saved, training broken: say so on the phone
            from .domain.issue_notify import push_lasting_issues
            try:
                await push_lasting_issues(repo, deps["notifier"])
            except Exception:
                log.exception("issue watch failed")

        async def _publish_questions() -> None:
            # open questions as an HA entity, so a dashboard can show them
            for person in repo.persons():
                if person.enabled:
                    try:
                        await deps["notifier"].publish_questions(person.id)
                    except Exception:
                        log.exception("publishing open questions failed")

        scheduler.add_job(_publish_questions, "interval", minutes=1,
                          id="publish_questions", max_instances=1, coalesce=True)

        scheduler.add_job(_issue_watch, "interval", minutes=5,
                          id="issue_watch", max_instances=1, coalesce=True)
        scheduler.add_job(_llm_credit_watch, "interval", minutes=15,
                          id="llm_credit_watch", max_instances=1, coalesce=True)

    if tsdb is not None and deps.get("notifier") is not None:
        scheduler.add_job(check_milestones, "interval", minutes=30,
                          args=[repo, tsdb, deps["notifier"]], id="milestones",
                          max_instances=1, coalesce=True)

        async def _behaviour_digest() -> None:
            # opt-in weekly recap (descriptive, via the same notification channel).
            # No-op unless behaviour.digest.enabled is set.
            from .domain.behaviour.digest import run_weekly_digest
            try:
                await run_weekly_digest(repo, tsdb, deps["notifier"])
            except Exception:
                log.exception("weekly behaviour digest failed")

        # Monday 08:00 — a gentle start-of-week "here's how last week went".
        scheduler.add_job(_behaviour_digest, "cron", day_of_week="mon", hour=8,
                          id="behaviour_digest", max_instances=1)

    if tsdb is not None and events is not None:
        from .domain.inference.realtime import RealtimeSignal, realtime_loop
        signal = RealtimeSignal()
        deps["realtime_signal"] = signal

        async def _ingest_forever() -> None:
            while True:
                try:
                    await run_ingest(events, tsdb, repo, signal)
                    await asyncio.sleep(30)   # no bindings yet -> poll for some
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("ingest crashed — restarting in 10 s")
                    await asyncio.sleep(10)

        scheduler.add_job(_ingest_forever, id="ingest", next_run_time=None)
        # started as a one-shot task from main (long-running, not interval)
        deps["ingest_coro"] = _ingest_forever

        async def _realtime_forever() -> None:
            while True:
                try:
                    await realtime_loop(tsdb, repo, deps.get("models"), signal,
                                        deps.get("notifier"))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("realtime lane crashed — restarting in 10 s")
                    await asyncio.sleep(10)

        deps["realtime_coro"] = _realtime_forever
    return scheduler
