"""Open questions as data, for a page that isn't Hearth's own.

Hearth is only reachable at home, Home Assistant often from anywhere. So the open
questions are also published as one HA entity per person, and any dashboard can
show them. An answer goes back as the action HEARTH_<question>_<choice>, the
same way a tap on a notification does.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .merge import answer_moment
from .phrasing import HOME, button_titles, clock, option_universe

EARLIER_DAYS, EARLIER_MAX = 14, 30     # longer ago nobody remembers, and HA
                                       # doesn't store attributes over 16 KB
SKIP = "skip"          # "I don't remember": closes the question, teaches nothing


def moment_of(repo, q) -> datetime:
    """The moment a question was about. A follow-up (after No/Other) is about
    the same moment as the question that started it."""
    root, hops = q, 0
    while root.parent_id and hops < 20:
        parent = repo.get_question(root.parent_id)
        if parent is None:
            break
        root, hops = parent, hops + 1
    return answer_moment(root.window_ts, root.created_at)


def choices_for(q, activities) -> tuple[list[str], list[str]]:
    """(likely, others): the question's own options first, then every other
    activity. Also those Hearth had ruled out ("you were home", so not asleep
    or away): that is its guess, and the answer is there to correct it."""
    likely = list(q.alternatives)
    probs = q.probabilities or {q.predicted: q.confidence}
    return likely, [s for s in option_universe(probs, activities)
                    if s not in likely]


def _options(slugs, activities) -> list[dict]:
    """"Home" next to cooking and gaming reads as all of them, so say what it
    means: home and awake, nothing in particular."""
    return [{"choice": s, "title": "Home, awake" if s == HOME else t}
            for s, t in zip(slugs, button_titles(slugs, activities))]


def _text(at, tz) -> str:
    return f"What were you doing at {clock(at, tz)}?"


def all_options(repo) -> list[dict]:
    activities = repo.activities()
    return _options([a.slug for a in activities if a.enabled], activities)


def earlier_board(repo, person_id: str) -> list[dict]:
    """The questions of the last days that are closed, newest moment first:
    missed ones can still be answered, answers can be corrected. `answer` is
    None when missed and "skip" when the person didn't remember."""
    title = {o["choice"]: o["title"] for o in _options(
        [a.slug for a in repo.activities()], repo.activities())}
    tz = repo.get_setting("timezone", "UTC") or "UTC"
    since = datetime.now(timezone.utc) - timedelta(days=EARLIER_DAYS)
    out = []
    for q in repo.earlier_questions(person_id, since, EARLIER_MAX):
        at = moment_of(repo, q)
        answer = SKIP if q.status == "superseded" else q.answer
        out.append({"id": q.id, "at": at.isoformat(), "text": _text(at, tz),
                    "answer": answer,
                    "answer_title": "I don't remember" if answer == SKIP
                    else title.get(answer, answer)})
    return sorted(out, key=lambda x: x["at"], reverse=True)


def open_board(repo, person_id: str) -> list[dict]:
    """The person's open questions, oldest moment first."""
    activities = repo.activities()
    tz = repo.get_setting("timezone", "UTC") or "UTC"
    out = []
    for q in repo.open_questions(person_id):
        at = moment_of(repo, q)
        likely, others = choices_for(q, activities)
        out.append({"id": q.id, "at": at.isoformat(),
                    "text": _text(at, tz),
                    "choices": _options(likely, activities),
                    "more": _options(others, activities)})
    return sorted(out, key=lambda x: x["at"])
