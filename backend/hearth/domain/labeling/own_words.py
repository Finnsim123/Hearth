"""Activities a person typed themselves ("Something else: painting").

Typed words become an activity under "home" (questions are only asked when
someone is home), so the next time it is one tap. Two rules keep that safe:
  * until it has been given often enough, a typed activity counts as plain
    "home" in training: one or two examples teach a class nothing and would
    only make the others worse;
  * the words stay in this house: they are never part of a request to an
    outside AI service.
"""
from __future__ import annotations

import re
import unicodedata

from ..schemas import Activity, LabelEvent, Provenance

PREFIX = "own:"
SETTING = "activities.own"
MAX_LEN = 40
MIN_ANSWERS = 5
_NOT_PLAIN = re.compile(r"[^\w\s'’&+\-.,/()!?]")
_RESERVED = {"skip", "more"}            # words with a meaning of their own in an answer


def clean(text: str) -> str:
    """One line of plain words, at most MAX_LEN characters."""
    words = _NOT_PLAIN.sub("", " ".join(str(text).split()))
    return " ".join(words.split())[:MAX_LEN].strip(" _-.,/&+")


def _slug(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", plain.lower()).strip("_")


def own_slugs(repo) -> set[str]:
    return set(repo.get_setting(SETTING) or [])


def activity_for(repo, text: str) -> str | None:
    """The activity these words mean: one that exists (by name, whatever the
    capitals) or else a new one. None when no words are left."""
    name = clean(text)
    if not any(ch.isalnum() for ch in name):
        return None
    activities = repo.activities()
    slug = _slug(name)
    for a in activities:
        if name.casefold() == a.name.casefold() or (slug and slug == a.slug):
            return a.slug
    if slug in (repo.get_setting("activity.aliases") or {}):
        return repo.get_setting("activity.aliases")[slug]      # merged earlier
    taken = {a.slug for a in activities} | _RESERVED
    if not slug or slug.isdigit() or slug in taken:            # "✎", "10", "skip"
        slug = f"own_{slug}" if slug else "own"
    base, n = slug, 2
    while slug in taken:
        slug, n = f"{base}_{n}", n + 1
    home = next((a for a in activities if a.slug == "home"), None)
    repo.save_activity(Activity(slug=slug, name=name[:1].upper() + name[1:],
                                parent_id=home.id if home else None))
    repo.set_setting(SETTING, sorted(own_slugs(repo) | {slug}))
    return slug


def too_few(repo, events: list[LabelEvent]) -> set[str]:
    """Typed activities with fewer than MIN_ANSWERS answers about different
    moments: these still count as their parent in training."""
    given: dict[str, set] = {s: set() for s in own_slugs(repo)}
    for e in events:
        label = e.activity or e.label
        if label in given and e.provenance == Provenance.CONFIRMED:
            given[label].add(e.at or e.window_ts)
    return {s for s, moments in given.items() if len(moments) < MIN_ANSWERS}
