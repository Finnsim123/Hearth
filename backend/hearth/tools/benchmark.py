"""How much can be recognised here, and what is missing? Read-only.

    python -m hearth.tools.benchmark [--person alice] [--days 300] [--jobs 1] [--hide a,b]

Two questions, each answered on days the model has not seen:

answers   Only what people answered counts as true. The other days, with their
          answers, rules and unlabeled windows, are the training material.
sensors   Answers are few, so this one takes activities a sensor already gives
          away (a console that is on, a film that plays), HIDES every sensor the
          rules look at, and asks whether the remaining ones could have told.
          That measures the information in the home, not the rule.

Every model gets the same rows, the same folds and the same weights, next to two
baselines: always the most common activity, and only the clock. Prints JSON with
counts and scores; no readings, times or places.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

OTHER = "something else"
DERIVED = ("mob_", "dist_to_")
CLOCK = ("hour_of_day", "day_of_week", "is_weekend", "part_of_day")


# ── models ─────────────────────────────────────────────────────────────────
class Clock:
    """Only the hour and the weekday: what any sensor has to beat."""
    def __init__(self, jobs): self.jobs = jobs
    def fit(self, X, y, w):
        from sklearn.ensemble import RandomForestClassifier
        self.m = RandomForestClassifier(200, min_samples_leaf=5, random_state=0,
                                        n_jobs=self.jobs).fit(X, y, sample_weight=w)
        return self
    def predict(self, X): return self.m.predict(X)


class Majority:
    def __init__(self, jobs): ...
    def fit(self, X, y, w):
        self.top = pd.Series(w, index=np.asarray(y)).groupby(level=0).sum().idxmax()
        return self
    def predict(self, X): return np.full(len(X), self.top, dtype=object)


class Forest:
    """The family Hearth ships."""
    def __init__(self, jobs): self.jobs = jobs
    def fit(self, X, y, w):
        from sklearn.ensemble import RandomForestClassifier
        self.m = RandomForestClassifier(300, min_samples_leaf=3, random_state=0,
                                        n_jobs=self.jobs).fit(X, y, sample_weight=w)
        return self
    def predict(self, X): return self.m.predict(X)


class Boosting:
    def __init__(self, jobs): ...
    def fit(self, X, y, w):
        from sklearn.ensemble import HistGradientBoostingClassifier
        self.m = HistGradientBoostingClassifier(
            max_iter=120, learning_rate=0.08, max_leaf_nodes=15, min_samples_leaf=10,
            l2_regularization=1.0, max_features=0.3, random_state=0).fit(X, y, sample_weight=w)
        return self
    def predict(self, X): return self.m.predict(X)


def _resample(y, w, n, seed=0):
    """Neural nets here get the weights as sampling odds."""
    p = np.asarray(w, dtype=float)
    return np.random.default_rng(seed).choice(len(y), size=n, p=p / p.sum())


class NeuralNet:
    """A small net on the scaled sensors."""
    def __init__(self, jobs): ...
    def fit(self, X, y, w):
        from sklearn.neural_network import MLPClassifier
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
        pick = _resample(y, w, max(len(y), 2000))
        self.m = make_pipeline(StandardScaler(), _Clip(), MLPClassifier(
            (64, 32), alpha=1e-2, max_iter=60, early_stopping=False, random_state=0))
        self.m.fit(np.asarray(X)[pick], np.asarray(y)[pick])
        return self
    def predict(self, X): return self.m.predict(np.asarray(X))


class _Clip:
    def fit(self, X, y=None): return self
    def transform(self, X): return np.clip(X, -5, 5)
    def fit_transform(self, X, y=None): return self.transform(X)


class Pretrained:
    """Learns the home from ALL windows first, unanswered ones too (compress and
    rebuild every window), then only has to put names on what it found."""
    def __init__(self, jobs, code=24): self.code = code
    def pretrain(self, X_all):
        from sklearn.decomposition import PCA
        from sklearn.neural_network import MLPRegressor
        from sklearn.preprocessing import StandardScaler
        self.scale = StandardScaler().fit(X_all)
        Z = np.clip(self.scale.transform(X_all), -5, 5)
        self.pca = PCA(min(80, *Z.shape), random_state=0).fit(Z)
        P = self.pca.transform(Z)
        noisy = P + np.random.default_rng(0).normal(0, 0.3 * P.std(axis=0), P.shape)
        self.net = MLPRegressor(hidden_layer_sizes=(64, self.code, 64), max_iter=40, random_state=0).fit(noisy, P)
        return self
    def _codes(self, X):
        h = self.pca.transform(np.clip(self.scale.transform(np.asarray(X)), -5, 5))
        for i in range(2):
            h = np.maximum(0, h @ self.net.coefs_[i] + self.net.intercepts_[i])
        return h
    def fit(self, X, y, w):
        from sklearn.linear_model import LogisticRegression
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
        self.m = make_pipeline(StandardScaler(), LogisticRegression(C=0.5, max_iter=500))
        self.m.fit(self._codes(X), y, logisticregression__sample_weight=np.asarray(w))
        return self
    def predict(self, X): return self.m.predict(self._codes(X))


MODELS = {"most common": Majority, "clock only": Clock, "random forest (now)": Forest,
          "gradient boosting": Boosting, "small neural net": NeuralNet,
          "neural net, learned from everything first": Pretrained}


# ── scoring ────────────────────────────────────────────────────────────────
def balanced(y, p) -> float:
    y, p = np.asarray(y), np.asarray(p)
    return float(np.mean([(p[y == c] == c).mean() for c in np.unique(y)]))


def interval(y, p, days, n=300) -> list[float]:
    """90% range of the balanced score, resampling whole days."""
    y, p, days = np.asarray(y), np.asarray(p), np.asarray(days)
    rows = {d: np.flatnonzero(days == d) for d in np.unique(days)}
    keys, rng = list(rows), np.random.default_rng(0)
    s = [balanced(y[i], p[i]) for i in
         (np.concatenate([rows[keys[k]] for k in rng.integers(0, len(keys), len(keys))])
          for _ in range(n))]
    return [round(float(v), 2) for v in np.quantile(s, [.05, .95])]


def per_activity(y, p) -> dict:
    y, p = np.asarray(y), np.asarray(p)
    out = {}
    for c in np.unique(y):
        said, wrong = p == c, pd.Series(p[(y == c) & (p != c)]).value_counts()
        out[str(c)] = {"windows": int((y == c).sum()),
                       "recognised": round(float((p[y == c] == c).mean()), 2),
                       "right when it says so":
                           round(float((y[said] == c).mean()), 2) if said.any() else None,
                       "mistaken for": {str(k): int(v) for k, v in wrong.head(3).items()}}
    return out


def _clock_frame(index, tz) -> pd.DataFrame:
    local = index.tz_convert(tz)
    return pd.DataFrame({"h": local.hour + local.minute / 60, "d": local.dayofweek}, index=index)


def cross_validate(X, y, w, groups, days, score, tz, jobs, only=None) -> dict:
    """Same folds for everyone. `score`: which rows count; all may train."""
    clock = _clock_frame(X.index, tz)
    n = min(5, len(np.unique(groups[score])))
    if n < 2:
        return {}
    held = np.unique(groups[score])
    part = {g: i % n for i, g in enumerate(np.random.default_rng(0).permutation(held))}
    fold = np.array([part.get(g, -1) for g in groups])
    out, preds = {}, {}
    for name, cls in MODELS.items():
        if only and name not in only:
            continue
        t0, pred = time.time(), np.full(len(y), None, dtype=object)
        data = clock if cls is Clock else X
        base = cls(jobs)
        if hasattr(base, "pretrain"):
            base.pretrain(np.asarray(X))         # sees sensors of all days, never a label
        for k in range(n):
            tr, te = fold != k, (fold == k) & score
            if not te.any() or y[tr].nunique() < 2:
                continue
            base.fit(data[tr], y[tr], w[tr])
            pred[te] = base.predict(data[te])
        ok = score & (pred != None)              # noqa: E711 — elementwise
        out[name] = {"score": round(balanced(y[ok], pred[ok]), 2),
                     "range": interval(y[ok], pred[ok], days[ok]),
                     "seconds": round(time.time() - t0)}
        preds[name] = (ok, pred)
    return {"models": out, "_preds": preds, "_fold": fold}


# ── the home's data ────────────────────────────────────────────────────────
def rule_features(rules) -> set[str]:
    found: set[str] = set()
    def walk(p):
        if isinstance(p, dict):
            if "feat" in p:
                found.add(p["feat"])
            for v in p.values():
                walk(v)
        elif isinstance(p, list):
            for v in p:
                walk(v)
    for r in rules:
        if getattr(r, "enabled", True):
            walk(r.predicate)
    return found


def owner(col: str, names: list[str]) -> str | None:
    """The sensor a column belongs to (the longest name that fits)."""
    return next((n for n in names if col == n or col.startswith(n + "_")), None)


def load(person_id, tsdb, repo, days):
    from ..domain.features.person_scope import drop_foreign_personal
    from ..domain.features.presence import AWAY, presence_series
    from ..domain.features.registry import active_feature_set_version
    from ..domain.labeling.merge import merge_labels
    from ..domain.labeling.rules import bootstrap_labels
    from ..domain.training.trainer import seen_windows
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    feats = tsdb.read_features(person_id, active_feature_set_version(repo), start, end)
    if feats.empty:
        return None
    feats = feats[seen_windows(feats)].copy()
    presence = presence_series(feats, repo.bindings(), person_id)
    feats, _ = drop_foreign_personal(feats, repo.bindings(), repo.persons(), person_id)
    default = repo.get_setting("default_activity", "home") or "home"
    rules, basis = bootstrap_labels(repo.rules(), feats, person_id, default, return_basis=True)
    rules[presence == AWAY], basis[presence == AWAY] = AWAY, "tracker"
    wrong = (presence == "home") & (rules == AWAY)
    rules[wrong], basis[wrong] = default, None
    labels, prov, _ = merge_labels(rules, tsdb.read_labels(person_id, start, end))
    answered = (prov == "confirmed").to_numpy()
    grid = feats.index.floor("30min") == feats.index     # live rows come every 5 minutes
    keep = grid | answered
    known = answered | basis.notna().to_numpy()
    feats = feats.fillna(0.0)
    return (feats[keep], labels[keep], prov[keep], known[keep], answered[keep],
            presence[keep].to_numpy(), default)


def weights(labels, prov, known) -> np.ndarray:
    from ..domain.training.trainer import TrainingConfig, training_weights
    base = np.ones(len(labels))
    return np.asarray(training_weights(labels, prov, pd.Series(~known, index=labels.index),
                                       base, TrainingConfig()), dtype=float)


def bench_answers(data, tz, jobs) -> dict:
    X, y, prov, known, answered, _, _ = data
    days = X.index.tz_convert(tz).strftime("%Y%m%d").to_numpy()
    out = {"answers": int(answered.sum()), "days with answers": len(np.unique(days[answered])),
           "per activity": {str(k): int(v) for k, v in y[answered].value_counts().items()}}
    if answered.sum() < 10 or y[answered].nunique() < 2:
        return out | {"note": "too few answers to judge a model on"}
    keep = X.columns[X.nunique() > 1]
    res = cross_validate(X[keep], y, weights(y, prov, known), days, days, answered, tz, jobs)
    if not res:
        return out | {"note": "answers from a single day only"}
    out["models"] = res["models"]
    ok, pred = res["_preds"]["random forest (now)"]
    out["random forest per activity"] = per_activity(y[ok], pred[ok])
    return out


def bench_sensors(data, repo, tz, jobs, hide=()) -> dict:
    X, labels, _, known, answered, presence, default = data
    names = sorted((b.name for b in repo.bindings()), key=len, reverse=True)
    told = {owner(f, names) for f in rule_features(repo.rules())} - {None}
    # a second sensor of the same device gives the same thing away (its power
    # next to its player), and so do the columns worked out from all rooms
    device = repo.get_setting("ha.entity_device") or {}
    where = {b.name: device.get(b.entity_id) for b in repo.bindings()}
    gone = {where.get(n) for n in told} - {None}
    told |= {n for n, d in where.items() if d in gone} | (set(hide) & set(names))
    at_home = presence != "away"
    y = labels.where(known, OTHER).replace({default: OTHER})
    use = at_home & ~answered
    counts = y[use].value_counts()
    few = [c for c in counts.index if counts[c] < 30]
    use = use & ~y.isin(few).to_numpy()
    cols = [c for c in X.columns if owner(c, names) not in told and not c.startswith(CLOCK + DERIVED)
            and X[c].nunique() > 1]
    out = {"hidden sensors": len(told), "columns left": len(cols),
           "windows per activity": {str(k): int(v) for k, v in counts.items()}}
    if y[use].nunique() < 2 or not cols:
        return out | {"note": "no activity that a sensor gives away often enough"}
    X, y = X.loc[use, cols], y[use]
    local = X.index.tz_convert(tz)
    days = local.strftime("%Y%m%d").to_numpy()
    weeks = local.strftime("%G%V").to_numpy()            # whole weeks: habits repeat daily
    w = (1 / y.map(y.value_counts())).to_numpy()
    w = w / w.mean()
    res = cross_validate(X, y, w, weeks, days, np.ones(len(y), bool), tz, jobs)
    if not res:
        return out | {"note": "less than two weeks of data"}
    out["models"] = res["models"]
    ok, pred = res["_preds"]["random forest (now)"]
    out["random forest per activity"] = per_activity(y[ok], pred[ok])

    # one split for the slower questions: the last quarter of the weeks
    uw = np.unique(weeks)
    test = np.isin(weeks, uw[-max(1, len(uw) // 4):])
    tr, te = np.flatnonzero(~test), np.flatnonzero(test)
    if y.iloc[tr].nunique() < 2 or y.iloc[te].nunique() < 2:
        return out
    rng, curve = np.random.default_rng(0), {}
    for n in (3, 5, 10, 20, 40, 80):
        got = []
        for _ in range(5):
            pick = np.concatenate([rng.permutation(tr[(y.iloc[tr] == c).to_numpy()])[:n]
                                   for c in y.iloc[tr].unique()])
            m = Forest(jobs).fit(X.iloc[pick], y.iloc[pick], np.ones(len(pick)))
            got.append(balanced(y.iloc[te], m.predict(X.iloc[te])))
        curve[n] = round(float(np.mean(got)), 2)
    out["score by examples per activity"] = curve
    m = Forest(jobs).fit(X.iloc[tr], y.iloc[tr], w[tr])
    Xt, yt = X.iloc[te], y.iloc[te]
    full, loss = balanced(yt, m.predict(Xt)), {}
    groups: dict[str, list[str]] = {}
    for c in cols:
        groups.setdefault(owner(c, names) or "house as a whole", []).append(c)
    order = rng.permutation(len(Xt))
    for g, cs in groups.items():
        Z = Xt.copy()
        Z[cs] = Xt[cs].to_numpy()[order]
        loss[g] = full - balanced(yt, m.predict(Z))
    top = sorted(loss.items(), key=lambda kv: -kv[1])[:12]
    out["most useful sensors (score lost without)"] = {k: round(v, 3) for k, v in top if v > 0}
    out["sensors that add nothing"] = sum(v <= 0 for v in loss.values())
    return out


def run(tsdb, repo, person=None, days=300, jobs=1, hide=()) -> dict:
    tz = repo.get_setting("timezone", "UTC") or "UTC"
    out = {}
    for p in repo.persons():
        if not p.enabled or (person and p.id != person):
            continue
        data = load(p.id, tsdb, repo, days)
        if data is None:
            out[p.id] = {"note": "no data"}
            continue
        X, *_ , presence, _ = data
        out[p.id] = {"windows": len(X), "columns": X.shape[1],
                     "days": len(np.unique(X.index.tz_convert(tz).date)),
                     "at home": round(float((presence != "away").mean()), 2),
                     "answers": bench_answers(data, tz, jobs),
                     "sensors": bench_sensors(data, repo, tz, jobs, hide)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--person")
    ap.add_argument("--days", type=int, default=300)
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--hide", default="", help="more sensors that give an activity away, "
                    "by name, separated by commas")
    a = ap.parse_args()
    warnings.filterwarnings("ignore")
    from ..adapters.app_db import AppDb
    from ..adapters.influx_store import InfluxStore
    from ..config import settings
    repo = AppDb(settings.db_path)
    conn = repo.get_connection("influx")
    if not conn:
        print("InfluxDB is not connected", file=sys.stderr)
        return 1
    tsdb = InfluxStore(conn["url"], conn["options"].get("org", "hearth"), conn["token"])
    print(json.dumps(run(tsdb, repo, a.person, a.days, a.jobs,
                         [n.strip() for n in a.hide.split(",")]), indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
