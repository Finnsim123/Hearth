"""Open questions as data, for a page that isn't Hearth's own.

Hearth is only reachable at home, Home Assistant often from anywhere. So the open
questions are also published as one HA entity per person, and any dashboard can
show them. An answer goes back as the action HEARTH_<question>_<choice>, the
same way a tap on a notification does.
"""
from __future__ import annotations

from datetime import datetime

from .merge import answer_moment
from .phrasing import button_titles, clock, is_home_question, option_universe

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


def open_board(repo, person_id: str) -> list[dict]:
    """The person's open questions, oldest moment first."""
    activities = repo.activities()
    tz = repo.get_setting("timezone", "UTC") or "UTC"
    out = []
    for q in repo.open_questions(person_id):
        at = moment_of(repo, q)
        likely, others = choices_for(q, activities)
        home_q = is_home_question(q.asked, q.alternatives)

        def options(slugs, home_q=home_q):
            return [{"choice": s, "title": t} for s, t in
                    zip(slugs, button_titles(slugs, activities, home_question=home_q))]
        out.append({"id": q.id, "at": at.isoformat(),
                    "text": f"What were you doing at {clock(at, tz)}?",
                    "choices": options(likely), "more": options(others)})
    return sorted(out, key=lambda x: x["at"])
