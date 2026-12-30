"""Asking policy — ε-greedy uncertainty sampling with budgets and manners.

ask if confidence < threshold (uncertainty) OR with probability ε (exploration
— without it, confidently-wrong predictions are never corrected). Subject to:
daily budget, cooldown, same-label repeat suppression, quiet hours,
person.has_device. Questions always land in the Inbox; the notification is
just the push channel.
"""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..schemas import Person, Prediction, Question
from .phrasing import AWAY, HOME, MAX_BUTTONS, home_options
from .phrasing import root_options as phrase_question_options

log = logging.getLogger(__name__)

ASK_THRESHOLD = 0.75
MARGIN_THRESHOLD = 0.25  # top-2 gap: cooking 55% vs eating 43% is a GREAT
                         # question even though 0.55 > naive uncertainty alone
EPSILON = 0.07
COOLDOWN_MIN = 30
REPEAT_MIN = 90
EXPIRE_HOURS = 12        # unanswered questions expire after this many hours


@dataclass(frozen=True)
class AskingPolicy:
    """Instance-wide asking thresholds as DATA (editable via the 'asking.policy'
    setting) rather than scattered constants. Per-person budget and quiet hours
    stay on the Person record. Defaults equal the historical constants, so
    loading with no override is a no-op. (gap analysis B3; model_levers.md G6)"""
    ask_threshold: float = ASK_THRESHOLD
    margin_threshold: float = MARGIN_THRESHOLD
    epsilon: float = EPSILON
    cooldown_min: int = COOLDOWN_MIN
    repeat_min: int = REPEAT_MIN
    expire_hours: int = EXPIRE_HOURS
    max_buttons: int = MAX_BUTTONS   # answers per notification (iPhone up to 10)


def load_asking_policy(repo) -> AskingPolicy:
    """AskingPolicy with overrides from the 'asking.policy' setting merged over
    the defaults. Unknown keys and non-numeric values are ignored, so a bad
    setting degrades to defaults and never blocks the feedback loop."""
    try:
        raw = repo.get_setting("asking.policy") or {}
    except Exception:
        raw = {}
    if not isinstance(raw, dict) or not raw:
        return AskingPolicy()
    names = {f.name for f in fields(AskingPolicy)}
    clean = {k: v for k, v in raw.items()
             if k in names and isinstance(v, (int, float)) and not isinstance(v, bool)}
    try:
        return replace(AskingPolicy(), **clean)
    except Exception:
        return AskingPolicy()

# Fallback when the activity has no explicit `silent` flag (old DBs, LLM
# taxonomies in other languages): slugs that obviously mean "asleep".
_SLEEP_WORDS = ("sleep", "slaap", "schlaf", "nap", "dormi", "sommeil", "sueno", "sueño")


def _is_sleep_like(slug: str) -> bool:
    s = slug.lower()
    return any(w in s for w in _SLEEP_WORDS)


def _is_silent(pred_slug: str, repo) -> bool:
    """True = never push about this prediction. You can't answer "are you
    asleep?" while asleep — the question goes to the Inbox instead, so the
    label can still be confirmed next morning."""
    try:
        for a in repo.activities():
            if a.slug == pred_slug:
                return bool(getattr(a, "silent", False)) or _is_sleep_like(a.slug)
    except Exception:
        pass
    return _is_sleep_like(pred_slug)


def _in_quiet_hours(person: Person, now: datetime, tz: str) -> bool:
    h = now.astimezone(ZoneInfo(tz)).hour
    start, end = person.quiet_hours
    return (start <= h or h < end) if start > end else (start <= h < end)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _silent_slugs(repo) -> set[str]:
    try:
        return {a.slug for a in repo.activities() if _is_silent(a.slug, repo)}
    except Exception:
        return set()


async def maybe_ask(pred: Prediction, person: Person, repo, notifier,
                    presence: str | None = None) -> Question | None:
    """`presence` is what the person's tracker says: "home", "away", "unknown", or
    None when they have no tracker. Home or away is never a question when a
    tracker can tell; what they are DOING at home is."""
    now = _utcnow()
    tz = repo.get_setting("timezone", "UTC") or "UTC"
    from ..controls import questions_disabled
    if questions_disabled(repo, person.id):           # the two-way "questions" switch is OFF
        return None
    if pred.model_version == "fact-v0" or pred.predicted == AWAY and presence \
            or presence in (AWAY, "unknown"):
        return None                                   # known, or nothing to ask about
    pol = load_asking_policy(repo)

    # margin sampling (active-learning standard): ask when the top two
    # classes are CLOSE, not only when the winner is weak
    ranked_p = sorted(pred.probabilities.values(), reverse=True)
    margin = (ranked_p[0] - ranked_p[1]) if len(ranked_p) > 1 else 1.0
    uncertain = pred.confidence < pol.ask_threshold or margin < pol.margin_threshold
    if presence == "home" and pred.predicted == HOME and not pred.parent:
        # sure they're home, but no idea about the activity: no activity has been
        # learned yet, so its probabilities aren't even in the running
        from .taxonomy import children_of
        try:
            children = children_of(HOME, repo.activities())
        except Exception:
            children = []
        uncertain = uncertain or bool(children) and not set(children) & set(pred.probabilities)
    explore = random.random() < pol.epsilon
    if not (uncertain or explore):
        return None
    if _in_quiet_hours(person, now, tz):
        return None
    today = repo.questions_since(person.id, now - timedelta(days=1))
    if today >= person.ask_budget_per_day:
        return None
    last = repo.last_question(person.id)
    if last and last.created_at:
        last_at = last.created_at if last.created_at.tzinfo else last.created_at.replace(tzinfo=timezone.utc)
        age_min = (now - last_at).total_seconds() / 60
        if age_min < pol.cooldown_min:
            return None
        if last.predicted == pred.predicted and age_min < pol.repeat_min:
            return None

    # Never push "are you sleeping?" — if they are, they can't answer; if the
    # push wakes them up, we've done harm. The question still lands in the
    # Inbox so the window can be confirmed next morning.
    silent = _is_silent(pred.predicted, repo)

    # Mode-based first options: confident -> [predicted] (Yes/No), toss-up /
    # unsure -> top two (+ an "Other" that opens a follow-up). The escape path
    # is handled at answer time (feedback_action) by sending the next batch.
    try:
        activities = repo.activities()
    except Exception:
        activities = []
    probs = pred.probabilities or {pred.predicted: pred.confidence}
    excluded: list[str] = []
    alternatives: list[str] = []
    if presence == "home" and not silent:
        alternatives, excluded = home_options(probs, activities, _silent_slugs(repo),
                                              pol.max_buttons)
        if len(alternatives) < 2:                     # only "home": nothing to choose
            alternatives, excluded = [], []
    if not alternatives:
        _msg, alternatives, _more = phrase_question_options(probs, activities, pred.window_ts)
        alternatives = alternatives or [pred.predicted]
    # gold (unbiased) eval labels come from PURE exploration only: a window we
    # asked about *despite* being confident/decisive. An explore roll that
    # coincides with an uncertain window is still a hard case, so it's not gold.
    ask_reason = "explore" if (explore and not uncertain) else "uncertain"
    q = Question(person_id=person.id, window_ts=pred.window_ts,
                 predicted=pred.predicted, confidence=pred.confidence,
                 alternatives=alternatives, asked=excluded + list(alternatives),
                 probabilities=pred.probabilities, ask_reason=ask_reason,
                 channel="notification" if (person.has_device and not silent) else "inbox")
    q = repo.save_question(q)
    if silent:
        log.info("silent activity %s — question for %s goes to inbox only",
                 pred.predicted, person.id)
        return q
    if person.has_device and notifier is not None:
        try:
            await notifier.ask(q, person)
        except Exception:
            log.exception("notification ask failed (question stays in inbox)")
    log.info("asked %s about %s (%.0f%%, %s)", person.id, pred.predicted,
             pred.confidence * 100, "explore" if not uncertain else "uncertain")
    return q


def expire_stale_questions(repo, max_age_hours: int | None = None) -> int:
    if max_age_hours is None:
        max_age_hours = load_asking_policy(repo).expire_hours
    return repo.expire_questions(datetime.now(timezone.utc) - timedelta(hours=max_age_hours))
