"""API aggregation — thin routes calling exactly one domain/adapter function.
Auth middleware arrives in Phase 2; LAN-only until then (docs/SECURITY.md)."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, Response

log = logging.getLogger(__name__)

SESSION_MAX_AGE = 30 * 86400


def _set_session_cookie(response: Response, request: Request, cookie: str) -> None:
    """Set the session cookie with `secure` derived from the request scheme /
    X-Forwarded-Proto, so HTTPS deployments (behind a reverse proxy) get a
    Secure cookie automatically while plain-HTTP LAN setups still work."""
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    secure = proto == "https" or request.url.scheme == "https"
    response.set_cookie("hearth_session", cookie, httponly=True, samesite="lax",
                        secure=secure, max_age=SESSION_MAX_AGE)


from ..domain.onboarding.advisor import heuristic_bindings
from ..domain.schemas import Activity, Binding, Person, Rule
from ..domain.labeling.active import _is_sleep_like


def build_api_router(deps: dict) -> APIRouter:
    api = APIRouter()
    repo = deps["repo"]

    # ── auth ────────────────────────────────────────────────────────────────
    @api.post("/auth/login")
    def login(body: dict, request: Request, response: Response) -> dict:
        user = repo.verify_login(body.get("email", ""), body.get("password", ""))
        if user is None:
            raise HTTPException(401, "Wrong email or password")
        from .. import security
        if user.totp_enabled:
            code = (body.get("code") or "").strip()
            if not code:
                # password OK, but a second factor is needed — no session yet
                return {"twofa_required": True}
            secret = repo.totp_secret(user.id)
            ok = (bool(secret) and security.verify_totp(secret, code)) \
                or repo.consume_recovery_code(user.id, code)
            if not ok:
                # a wrong code counts toward the lockout, so the 6-digit TOTP /
                # recovery codes can't be brute-forced once the password is known
                repo.note_2fa_failure(user.id)
                raise HTTPException(401, "Invalid authentication code")
        repo.clear_auth_failures(user.id)        # full success → reset counters
        cookie, sha = security.mint_session()
        repo.create_session(user.id, sha)
        _set_session_cookie(response, request, cookie)
        return {"ok": True, "user": {"email": user.email, "name": user.display_name,
                                     "role": user.role}}

    # ── two-factor (TOTP, RFC 6238) ───────────────────────────────────────
    @api.get("/auth/2fa")
    def twofa_status(request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(401, "Not signed in")
        return {"enabled": user.totp_enabled}

    @api.post("/auth/2fa/setup")
    def twofa_setup(request: Request) -> dict:
        """Generate a pending secret + otpauth URI (and a QR if segno is present).
        Not active until /auth/2fa/enable confirms a code."""
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(401, "Not signed in")
        if user.totp_enabled:
            raise HTTPException(409, "Two-factor is already on — disable it first to re-enroll")
        from .. import security
        secret = security.new_totp_secret()
        repo.set_totp_pending(user.id, secret)
        uri = security.totp_uri(secret, user.email)
        qr = None
        try:                                   # optional, pure-python QR
            import base64 as _b64
            import io

            import segno
            buf = io.BytesIO()
            segno.make(uri, error="m").save(buf, kind="svg", scale=4,
                                            dark="#e7eaf0", light="#161a21")
            qr = "data:image/svg+xml;base64," + _b64.b64encode(buf.getvalue()).decode()
        except Exception:
            qr = None
        return {"secret": secret, "uri": uri, "qr": qr}

    @api.post("/auth/2fa/enable")
    def twofa_enable(body: dict, request: Request) -> dict:
        """Confirm enrollment with a live code; returns one-time recovery codes
        (shown ONCE)."""
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(401, "Not signed in")
        from .. import security
        secret = repo.totp_secret(user.id)
        if not secret:
            raise HTTPException(409, "Start setup first")
        if not security.verify_totp(secret, body.get("code", "")):
            raise HTTPException(400, "That code didn't match — check the app and try again")
        codes = security.new_recovery_codes()
        repo.enable_totp(user.id, [security.recovery_sha(c) for c in codes])
        return {"ok": True, "recovery_codes": codes}

    @api.post("/auth/2fa/disable")
    def twofa_disable(body: dict, request: Request) -> dict:
        """Turn off 2FA. Requires the current password (re-auth)."""
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(401, "Not signed in")
        if not repo.check_password(user.id, body.get("password", "")):
            raise HTTPException(403, "Current password is wrong")
        repo.disable_totp(user.id)
        return {"ok": True}

    @api.post("/auth/logout")
    def logout(request: Request, response: Response) -> dict:
        from .. import security
        cookie = request.cookies.get("hearth_session")
        if cookie:
            import hashlib
            repo.delete_session(hashlib.sha256(cookie.encode()).hexdigest())
        response.delete_cookie("hearth_session")
        return {"ok": True}

    @api.get("/auth/me")
    def me(request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(401, "Not signed in")
        return {"email": user.email, "name": user.display_name, "role": user.role}

    @api.post("/auth/password")
    def change_password(body: dict, request: Request, response: Response) -> dict:
        user = getattr(request.state, "user", None)
        if user is None:
            raise HTTPException(401, "Not signed in")
        new_pw = body.get("new") or ""
        if len(new_pw) < 10:
            raise HTTPException(400, "New password must be at least 10 characters")
        if not repo.change_password(user.id, body.get("current") or "", new_pw):
            raise HTTPException(403, "Current password is wrong")
        # every session was revoked — keep THIS browser signed in
        from .. import security
        cookie, sha = security.mint_session()
        repo.create_session(user.id, sha)
        _set_session_cookie(response, request, cookie)
        return {"ok": True}

    @api.post("/auth/reset")
    def reset_password(body: dict) -> dict:
        """Redeem a one-time recovery token (minted by `python -m hearth.recover`)
        and set a new password. Public — the high-entropy single-use token is the
        credential. On success every existing session is revoked."""
        import hashlib
        token = (body.get("token") or "").strip()
        new_pw = body.get("new") or ""
        if len(new_pw) < 10:
            raise HTTPException(400, "New password must be at least 10 characters")
        sha = hashlib.sha256(token.encode()).hexdigest()
        if not token or not repo.reset_password_with_token(sha, new_pw):
            raise HTTPException(400, "Invalid or expired recovery token")
        return {"ok": True}

    @api.post("/auth/forgot")
    def forgot_password(body: dict) -> dict:
        """Email a one-time recovery link to a known account. Always returns ok —
        never reveal whether an address has an account (enumeration guard). Needs
        SMTP configured; the CLI (`python -m hearth.recover`) remains the fallback
        when email isn't set up."""
        from html import escape

        from ..security import mint_reset_token, valid_email
        email = (body.get("email") or "").strip().lower()
        sender = deps.get("email")
        user = repo.user_by_email(email) if (email and valid_email(email)) else None
        # rate-limit: at most one recovery mail per user per cooldown, so /forgot
        # can't be used to flood an inbox or burn the SMTP quota.
        if (user and sender is not None and sender.configured()
                and not repo.recent_reset_token(user.id, within_min=15)):
            token, sha = mint_reset_token()
            repo.create_reset_token(user.id, sha, hours=1)
            base = (repo.get_setting("hearth_base_url") or "").rstrip("/")
            link = f"{base}/reset?token={token}" if base else None
            name = escape(user.display_name or "there")
            html = (f"<p>Hi {name},</p>"
                    "<p>Someone asked to reset your Hearth password. This link is valid "
                    "for one hour and can be used once:</p>"
                    + (f'<p><a href="{link}">{link}</a></p>' if link else "")
                    + f"<p>Or open <b>/reset</b> in Hearth and paste this token:</p>"
                      f"<p><code>{token}</code></p>"
                    "<p>If you didn't request this, ignore this email — your password "
                    "stays unchanged.</p>")
            text = (f"Reset your Hearth password (valid 1 hour, single use).\n"
                    + (f"{link}\n\n" if link else "")
                    + f"Or open /reset and paste this token:\n{token}\n")
            sender.send(user.email, "Reset your Hearth password", html, text)
        return {"ok": True}

    @api.get("/health")
    def health() -> dict:
        import os
        return {"status": "ok", "time": datetime.now(timezone.utc).isoformat(),
                "tsdb": deps.get("tsdb") is not None,
                "ha": deps.get("events") is not None,
                "build": os.getenv("HEARTH_BUILD_SHA", "dev"),
                "needs_setup": repo.user_count() == 0}

    # ── connections ────────────────────────────────────────────────────────
    @api.post("/connections/{kind}")
    def set_connection(kind: str, body: dict) -> dict:
        if kind not in ("ha", "influx", "mqtt", "llm"):
            raise HTTPException(400, "unknown connection kind")
        url = body.get("url", "")
        if url and kind in ("ha", "influx", "llm"):
            from ..urlguard import url_block_reason
            reason = url_block_reason(url)
            if reason:
                raise HTTPException(400, reason)
        repo.set_connection(kind, url, body.get("token", ""), body.get("options"))
        return {"ok": True, "note": "restart-free reconnect lands in Phase 2; "
                                    "restart the container to apply for now"}

    @api.get("/connections/{kind}")
    def get_connection(kind: str) -> dict:
        conn = repo.get_connection(kind)
        if conn is None:
            return {"configured": False}
        from .. import security
        out = {"configured": True, "url": conn["url"], "options": conn["options"],
               "token_masked": security.mask(conn["token"]) if conn["token"] else None}
        if kind == "llm":
            out["status"] = repo.get_setting("llm.status")
            out["activity"] = repo.get_setting("llm.activity")
            out["usage"] = repo.get_setting("llm.usage")
        return out

    @api.post("/llm/usage/reset")
    def reset_llm_usage() -> dict:
        repo.set_setting("llm.usage", None)
        return {"ok": True}

    @api.post("/llm/retry")
    async def retry_llm() -> dict:
        """Re-run sensor mapping after the user tops up / fixes their AI key.
        Seed mapping silently degrades to the basic rules when the LLM call
        fails (401/402/429); this re-queues it so the now-working key remaps at
        full quality. Runs in-process when the HA event adapter is live (no
        restart); otherwise it applies on the next boot, same path as seeding."""
        if repo.get_connection("llm") is None:
            raise HTTPException(409, "No AI key configured")
        # preserve any members from an in-flight seed; a bare re-map needs none.
        repo.set_setting("seed.pending", repo.get_setting("seed.pending") or {"members": []})
        # asking for an LLM remap IS the approval — without this, seed recomputes
        # use_llm=False (a previous successful run cleared triage.approved) and
        # the "retry" silently re-runs heuristics + re-raises the approval gate.
        repo.set_setting("triage.approved", True)
        events = deps.get("events")
        if events is None:
            return {"ok": True, "restart": True,
                    "note": "restart the container to remap: docker compose restart hearth"}
        import asyncio

        from ..domain.onboarding.seed import run_seed
        asyncio.create_task(run_seed(repo, events))
        return {"ok": True, "restart": False}

    # ── feature power mode (conservative vs full whitelist) ────────────────
    @api.get("/feature-power")
    def get_feature_power() -> dict:
        from ..domain.features.transforms import WHITELIST_MODES, active_mode
        return {"mode": active_mode(repo), "modes": list(WHITELIST_MODES)}

    @api.post("/feature-power")
    def set_feature_power(body: dict) -> dict:
        from ..domain.features.transforms import set_feature_power_mode
        try:
            mode = set_feature_power_mode(repo, str(body.get("mode", "")))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"ok": True, "mode": mode}

    # ── model family selector (random_forest | gradient_boosting | logistic) ─
    @api.get("/model-family")
    def get_model_family() -> dict:
        from ..domain.training.estimators import KNOWN_FAMILIES
        from ..domain.training.trainer import load_training_config
        return {"family": load_training_config(repo).model_family,
                "families": list(KNOWN_FAMILIES)}

    @api.post("/model-family")
    def set_model_family_ep(body: dict) -> dict:
        from ..domain.training.trainer import set_model_family
        try:
            fam = set_model_family(repo, str(body.get("family", "")))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"ok": True, "family": fam,
                "note": "applies on the next training run"}

    # ── editable LLM system prompts (Settings → AI prompts) ────────────────
    @api.get("/prompts")
    def list_prompts_ep() -> dict:
        from ..domain.prompts import list_prompts
        return {"prompts": list_prompts(repo)}

    @api.post("/prompts")
    def set_prompt_ep(body: dict) -> dict:
        """Override a system prompt, or reset it to the default (body
        {key, reset:true}). Editing changes how the AI assistant behaves on the
        next analysis; the JSON output contract lives in the text, so a reckless
        edit can break a pass — every prompt has a one-click reset."""
        from ..domain.prompts import PROMPT_DEFS, reset_override, set_override
        key = body.get("key")
        if key not in PROMPT_DEFS:
            raise HTTPException(404, "unknown prompt")
        if body.get("reset"):
            reset_override(repo, key)
            return {"ok": True, "reset": True}
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HTTPException(400, "text required (non-empty)")
        if len(text) > 20_000:
            raise HTTPException(400, "prompt too long (max 20000 chars)")
        set_override(repo, key, text)
        return {"ok": True}

    # ── training look-back window (how far back each run learns) ───────────
    @api.get("/training-window")
    def get_training_window() -> dict:
        from ..domain.training.trainer import load_training_config
        return {"weeks": load_training_config(repo).train_weeks}

    @api.post("/training-window")
    def set_training_window(body: dict) -> dict:
        from ..domain.training.trainer import set_train_weeks
        try:
            weeks = set_train_weeks(repo, body.get("weeks"))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"ok": True, "weeks": weeks,
                "note": "applies on the next training run; 0 = all retained history"}

    # ── entity triage (coarse funnel stage): clusters + relevant shortlist ──
    @api.get("/entity-triage")
    def get_entity_triage() -> dict:
        tr = repo.get_setting("entity_triage") or {
            "by": None, "total": 0, "kept_count": 0, "kept": [], "clusters": []}
        # strip per-cluster membership (kept server-side for re-scoping) — the UI
        # only needs labels + counts; it toggles by label.
        clusters = [{k: v for k, v in c.items() if k != "entities"}
                    for c in tr.get("clusters", [])]
        return {**tr, "clusters": clusters,
                "awaiting": bool(repo.get_setting("triage.awaiting")),
                "has_llm": repo.get_connection("llm") is not None}

    @api.post("/triage/preview")
    async def triage_preview(body: dict) -> dict:
        """Run the coarse triage DURING the wizard (pre-auth), with the AI key the
        user just entered but hasn't saved yet — so 'Scanning your home' can show
        the clusters + let them pick before setup completes. Stores entity_triage
        (survives the setup restart) and returns clusters (membership stripped)."""
        inventory = body.get("inventory") or []
        llm = body.get("llm") or {}
        key = llm.get("key")
        advisor = None
        if key:
            # SSRF guard: llm.url comes straight from the (pre-auth, SETUP_ONLY)
            # request body and gets POSTed to — same gate as /ha/test etc.
            _guard_url(llm.get("url") or "https://openrouter.ai/api/v1")
            class _AdHocRepo:                       # lend the unsaved key to the advisor
                def __init__(self, real):
                    self._real = real
                    self._llm = {"url": llm.get("url") or "https://openrouter.ai/api/v1",
                                 "token": key,
                                 "options": {"model": llm.get("model") or "openai/gpt-4o-mini"}}
                def get_connection(self, kind):
                    return self._llm if kind == "llm" else self._real.get_connection(kind)
                def get_setting(self, k, d=None): return self._real.get_setting(k, d)
                def set_setting(self, k, v): return self._real.set_setting(k, v)
                def persons(self): return self._real.persons()
            from ..adapters.openrouter_llm import OpenRouterAdvisor
            advisor = OpenRouterAdvisor(_AdHocRepo(repo))
        from ..domain.onboarding.triage import triage_entities
        res = await triage_entities(repo, inventory, advisor,
                                    devices=body.get("devices") or [],
                                    integrations=body.get("integrations") or [])
        clusters = [{k: v for k, v in c.items() if k != "entities"}
                    for c in res.get("clusters", [])]
        return {**res, "clusters": clusters, "has_llm": bool(key)}

    @api.post("/ideas/suggest")
    async def ideas_suggest(body: dict) -> dict:
        """Bespoke automation ideas from the user's sensor categories. Lazy +
        cached (runs once; pass refresh=true to regenerate). Accepts the wizard's
        unsaved LLM key (body.llm) so it works mid-onboarding, else the saved
        connection. Returns {ideas: []} without a key — the static/heuristic
        ideas stand alone."""
        cached = repo.get_setting("ideas.suggested")
        if cached and not body.get("refresh"):
            return {"ideas": cached, "cached": True}
        llm = body.get("llm") or {}
        key = llm.get("key")
        from ..adapters.openrouter_llm import OpenRouterAdvisor
        from ..domain.onboarding.ideas import suggest_ideas
        if key:
            _guard_url(llm.get("url") or "https://openrouter.ai/api/v1")   # SSRF
            class _AdHocRepo:
                def __init__(self, real):
                    self._real, self._llm = real, {
                        "url": llm.get("url") or "https://openrouter.ai/api/v1", "token": key,
                        "options": {"model": llm.get("model") or "openai/gpt-4o-mini"}}
                def get_connection(self, kind):
                    return self._llm if kind == "llm" else self._real.get_connection(kind)
                def get_setting(self, k, d=None): return self._real.get_setting(k, d)
                def set_setting(self, k, v): return self._real.set_setting(k, v)
            advisor = OpenRouterAdvisor(_AdHocRepo(repo))
        elif repo.get_connection("llm") is not None:
            advisor = OpenRouterAdvisor(repo)
        else:
            return {"ideas": []}
        ideas = await suggest_ideas(advisor, body.get("categories") or [])
        if ideas:
            repo.set_setting("ideas.suggested", ideas)
        return {"ideas": ideas, "cached": False}

    @api.post("/entity-triage/approve")
    async def approve_entity_triage(body: dict) -> dict:
        """Approve the keep-set (optionally with whole clusters toggled off) and
        run the expensive AI mapping pass on it — the 'don't spend without a yes'
        gate. Re-seeds with the LLM enabled, then re-warm-starts. Needs a key."""
        if repo.get_connection("llm") is None:
            raise HTTPException(409, "No AI key configured")
        tr = repo.get_setting("entity_triage")
        if not tr:
            raise HTTPException(409, "No triage to approve yet")
        from ..domain.onboarding.triage import keepset_from
        excluded = set(body.get("excluded_labels") or [])
        included = set(body.get("included_labels") or [])
        kept = keepset_from(tr, excluded, included)
        kept_set = set(kept)
        tr["kept"] = kept
        tr["kept_count"] = len(kept)
        for c in tr.get("clusters", []):
            c["kept"] = sum(1 for e in c.get("entities", []) if e in kept_set)
        repo.set_setting("entity_triage", tr)
        repo.set_setting("triage.approved", True)
        repo.set_setting("triage.awaiting", False)
        # re-run mapping (LLM now enabled) then re-warm-start on the new bindings
        repo.set_setting("seed.pending", {"members": []})
        influx = repo.get_connection("influx") or {}
        src = (influx.get("options") or {}).get("source_bucket")
        repo.set_setting("fasttrack.pending",
                         {"source_bucket": src} if src else {"source": "recorder", "days": 10})
        events = deps.get("events")
        if events is None:
            return {"ok": True, "restart": True,
                    "note": "restart the container to apply: docker compose restart hearth"}
        import asyncio

        async def _refine() -> None:
            from ..domain.fasttrack import run_fast_track
            from ..domain.onboarding.seed import run_seed
            await run_seed(repo, events)
            if deps.get("tsdb"):
                await run_fast_track(repo, deps["tsdb"], deps["models"],
                                     deps.get("notifier"), events)
        asyncio.create_task(_refine())
        return {"ok": True, "restart": False, "kept_count": len(kept)}

    # ── recent logs (Logs page) — session-only, never in integration scope ──
    @api.get("/logs")
    def get_logs(level: str = "INFO", limit: int = 500,
                 since_seq: int | None = None) -> dict:
        buf = deps.get("log_buffer")
        if buf is None:
            return {"records": [], "levels": ["DEBUG", "INFO", "WARNING", "ERROR"]}
        min_level = logging.getLevelName(level.upper())
        if not isinstance(min_level, int):
            min_level = logging.INFO
        records = buf.records(min_level=min_level, limit=max(1, min(limit, 2000)),
                              since_seq=since_seq)
        return {"records": records,
                "levels": ["DEBUG", "INFO", "WARNING", "ERROR"]}

    # ── per-person two-way controls (override + questions opt-out) ──────────
    # Read/written by BOTH output channels: the MQTT switch/select and the HA
    # integration's switch/select, so behaviour is identical for every user.
    @api.get("/controls")
    def get_controls() -> dict:
        from ..domain.controls import active_override, questions_disabled
        return {"activities": [a.slug for a in repo.activities()],
                "persons": {p.id: {"override": active_override(repo, p.id) or "auto",
                                   "questions": not questions_disabled(repo, p.id)}
                            for p in repo.persons()}}

    @api.post("/persons/{person_id}/override")
    def set_person_override(person_id: str, body: dict) -> dict:
        from ..domain.controls import set_override
        slug = set_override(repo, person_id, str(body.get("activity", "")),
                            {a.slug for a in repo.activities()})
        return {"ok": True, "override": slug or "auto"}

    @api.post("/persons/{person_id}/questions")
    def set_person_questions(person_id: str, body: dict) -> dict:
        from ..domain.controls import set_questions_optout
        on = bool(body.get("enabled", True))
        set_questions_optout(repo, person_id, not on)
        return {"ok": True, "questions": on}

    # ── output policy: abstain / "unknown" state ──────────────────────────
    @api.get("/output-policy")
    def get_output_policy() -> dict:
        from ..domain.inference.output import load_output_policy
        pol = load_output_policy(repo)
        return {"abstain_enabled": pol.abstain_enabled,
                "abstain_threshold": pol.abstain_threshold}

    @api.post("/output-policy")
    def set_output_policy(body: dict) -> dict:
        cur = repo.get_setting("output.policy") or {}
        if not isinstance(cur, dict):
            cur = {}
        if "abstain_enabled" in body:
            cur["abstain_enabled"] = bool(body["abstain_enabled"])
        if "abstain_threshold" in body:
            try:
                t = float(body["abstain_threshold"])
            except (TypeError, ValueError):
                raise HTTPException(400, "abstain_threshold must be a number 0..1")
            if not 0.0 <= t <= 1.0:
                raise HTTPException(400, "abstain_threshold must be between 0 and 1")
            cur["abstain_threshold"] = t
        repo.set_setting("output.policy", cur)
        from ..domain.inference.output import load_output_policy
        pol = load_output_policy(repo)
        return {"ok": True, "abstain_enabled": pol.abstain_enabled,
                "abstain_threshold": pol.abstain_threshold}

    # ── advanced training knobs (model_levers.md "advanced" tier) ─────────
    _ADV_BOUNDS = {  # field: (min, max) — guards a bad value from breaking training
        "promotion_margin": (0.0, 0.2),
        "recency_half_life_days": (1.0, 365.0),
        "val_days": (1.0, 60.0),
        "tune_every_days": (1.0, 365.0),
        "min_confirmed_for_validated": (1.0, 500.0),
    }

    @api.get("/settings/training-config")
    def get_training_config() -> dict:
        from dataclasses import asdict
        from ..domain.training.trainer import load_training_config
        cfg = asdict(load_training_config(repo))
        return {"config": cfg, "editable": sorted(_ADV_BOUNDS),
                "bounds": _ADV_BOUNDS}

    @api.post("/settings/training-config")
    def set_training_config(body: dict) -> dict:
        cur = repo.get_setting("training.config") or {}
        if not isinstance(cur, dict):
            cur = {}
        for k, v in body.items():
            if k not in _ADV_BOUNDS:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a number")
            lo, hi = _ADV_BOUNDS[k]
            if not lo <= fv <= hi:
                raise HTTPException(400, f"{k} must be between {lo} and {hi}")
            cur[k] = int(fv) if k in ("val_days", "tune_every_days",
                                      "min_confirmed_for_validated") else fv
        repo.set_setting("training.config", cur)
        from dataclasses import asdict
        from ..domain.training.trainer import load_training_config
        return {"ok": True, "config": asdict(load_training_config(repo))}

    # ── advanced asking policy (model_levers.md G6; ε-explore + thresholds) ─
    _ASK_BOUNDS = {
        "ask_threshold": (0.0, 1.0),
        "margin_threshold": (0.0, 1.0),
        "epsilon": (0.0, 0.5),
        "cooldown_min": (0.0, 720.0),
        "repeat_min": (0.0, 1440.0),
        "expire_hours": (1.0, 168.0),
        "max_buttons": (3.0, 10.0),
    }
    _ASK_INT = {"cooldown_min", "repeat_min", "expire_hours", "max_buttons"}

    @api.get("/settings/asking-policy")
    def get_asking_policy() -> dict:
        from dataclasses import asdict
        from ..domain.labeling.active import load_asking_policy
        return {"policy": asdict(load_asking_policy(repo)), "bounds": _ASK_BOUNDS}

    @api.post("/settings/asking-policy")
    def set_asking_policy(body: dict) -> dict:
        cur = repo.get_setting("asking.policy") or {}
        if not isinstance(cur, dict):
            cur = {}
        for k, v in body.items():
            if k not in _ASK_BOUNDS:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a number")
            lo, hi = _ASK_BOUNDS[k]
            if not lo <= fv <= hi:
                raise HTTPException(400, f"{k} must be between {lo} and {hi}")
            cur[k] = int(fv) if k in _ASK_INT else fv
        repo.set_setting("asking.policy", cur)
        from dataclasses import asdict
        from ..domain.labeling.active import load_asking_policy
        return {"ok": True, "policy": asdict(load_asking_policy(repo))}

    # ── aggregate-stats consent (privacy lever for the AI assistant) ───────
    @api.get("/stats-consent")
    def get_stats_consent() -> dict:
        from ..domain.onboarding.inventory import stats_consent, stats_consent_decided
        return {"share_stats": stats_consent(repo), "decided": stats_consent_decided(repo)}

    @api.post("/stats-consent")
    def set_stats_consent_ep(body: dict) -> dict:
        from ..domain.onboarding.inventory import set_stats_consent
        if "share" not in body:
            raise HTTPException(400, "missing 'share' (true/false)")
        try:
            share = set_stats_consent(repo, body["share"])
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"ok": True, "share_stats": share}

    # ── newly-discovered sensors awaiting approval (detect-then-ask) ───────
    @api.get("/sensors/pending")
    def list_pending_sensors() -> dict:
        return {"pending": repo.get_setting("discovery.pending") or []}

    @api.post("/sensors/pending/approve")
    async def approve_pending(body: dict) -> dict:
        import asyncio
        from ..domain.onboarding.integrate import integrate
        from ..domain.onboarding.inventory_sync import approve_pending_sensors
        pending = repo.get_setting("discovery.pending") or []
        req_ids = body.get("entity_ids")
        approved_ids = (list(req_ids) if req_ids
                        else [p["entity_id"] for p in pending if isinstance(p, dict)])
        added = approve_pending_sensors(repo, req_ids)
        do_bg = bool(added and body.get("retrain", True))
        if do_bg:
            advisor = None
            try:
                if repo.get_connection("llm"):
                    from ..adapters.openrouter_llm import OpenRouterAdvisor
                    advisor = OpenRouterAdvisor(repo)
            except Exception:
                advisor = None
            # fire-and-forget: scoped re-analysis + retrain; the buddy narrates
            asyncio.create_task(integrate(
                repo, approved_ids=approved_ids, advisor=advisor,
                events=deps.get("events"), tsdb=deps.get("tsdb"),
                store=deps.get("models")))
        return {"ok": True, "added": added, "integrating": do_bg,
                "pending": len(repo.get_setting("discovery.pending") or [])}

    @api.post("/sensors/pending/dismiss")
    def dismiss_pending(body: dict) -> dict:
        from ..domain.onboarding.inventory_sync import dismiss_pending_sensors
        remaining = dismiss_pending_sensors(repo, body.get("entity_ids"))
        return {"ok": True, "pending": remaining}

    # ── the active feature spec (AI's design work, for transparency) ───────
    @api.get("/feature-spec")
    def get_feature_spec() -> dict:
        from ..domain.features.spec_builder import load_active_spec
        spec = load_active_spec(repo)
        if spec is None:
            raw = repo.get_setting("feature_spec")
            return {"active": False,
                    "created_by": raw.get("created_by") if isinstance(raw, dict) else None}
        d = spec.model_dump(mode="json")
        return {"active": True, "spec_version": d["spec_version"],
                "created_by": d["created_by"], "llm_model": d.get("llm_model"),
                "selections": d["selections"], "features": d["features"]}

    # ── pre-run cost estimate for an AI feature-spec analysis ──────────────
    @api.post("/feature-spec/estimate")
    def feature_spec_estimate(body: dict) -> dict:
        from ..domain.features.transforms import active_mode
        from ..domain.onboarding.feature_architect import estimate_spec_cost
        n = body.get("entity_count")
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            raise HTTPException(400, "entity_count (non-negative int) required")
        mode = body.get("mode") or active_mode(repo)
        model = body.get("model")
        if not model:
            conn = repo.get_connection("llm") or {}
            model = (conn.get("options") or {}).get("model")
        return estimate_spec_cost(n, mode=mode, model=model, repo=repo)

    # ── setup completion: persist EVERYTHING the wizard collected ──────────
    TAXONOMY_PRESETS = {
        "minimal": [("sleeping", "Sleeping", "sleeping"), ("away", "Away", "out of the house"),
                     ("home", "Home", "just at home")],
        "standard": [("sleeping", "Sleeping", "sleeping"), ("away", "Away", "out of the house"),
                      ("home", "Home", "just at home"), ("cooking", "Cooking", "cooking"),
                      ("eating", "Eating", "eating"), ("movie", "Movie", "watching something"),
                      ("working", "Working", "working")],
        "custom": [],
    }

    @api.post("/setup/complete")
    async def setup_complete(body: dict, request: Request, response: Response) -> dict:
        """One-shot: create admin, save connections/household/taxonomy/bindings,
        mark fast-track, then restart to apply (docker restarts the container)."""
        import asyncio
        import os
        import re as _re

        from ..domain.onboarding.advisor import heuristic_bindings
        from ..domain.schemas import Activity, Binding, Person, Role, User

        if repo.user_count() > 0:
            raise HTTPException(409, "Setup already completed")

        for required in ("account", "ha", "influx"):
            if not isinstance(body.get(required), dict):
                raise HTTPException(400, f"missing '{required}'")
        acct = body["account"]
        if len(acct.get("password") or "") < 10:
            raise HTTPException(400, "Password missing or too short — go back "
                                      "to step 1 and re-enter it (resuming the "
                                      "wizard never restores passwords).")
        repo.create_user(User(email=acct["email"], display_name=acct["name"],
                              role="admin"), acct["password"])

        ha = body["ha"]
        repo.set_connection("ha", ha["url"].rstrip("/"), ha["token"])

        # home timezone from HA config (probe), fallback UTC
        from ..adapters.ha_probe import probe
        info = await probe(ha["url"], ha["token"])
        repo.set_setting("timezone", info.get("timezone") or "UTC")
        if body.get("appBaseUrl"):
            repo.set_setting("hearth_base_url", str(body["appBaseUrl"]).rstrip("/"))

        influx = body["influx"]
        if influx.get("mode") == "external":
            repo.set_connection("influx", influx["url"].rstrip("/"), influx["token"],
                                {"org": influx["org"] or "homelab", "mode": "external",
                                 "source_bucket": influx.get("sourceBucket") or None})
        else:
            from ..config import settings as cfg
            repo.set_connection("influx", cfg.influx_url, cfg.influx_token,
                                {"org": cfg.influx_org, "mode": "bundled"})

        if body.get("llmKey"):
            repo.set_connection("llm", "https://openrouter.ai/api/v1", body["llmKey"],
                                {"model": body.get("llmModel") or "openai/gpt-4o-mini"})

        # AI data-sharing consent (metadata-only vs +aggregate stats) is asked on
        # the AI-assist wizard step now, because it shapes the feature-spec pass.
        if "shareStats" in body:
            from ..domain.onboarding.inventory import set_stats_consent
            try:
                set_stats_consent(repo, bool(body["shareStats"]))
            except ValueError:
                pass

        # The wizard already ran the coarse triage ('Scanning your home') and the
        # user picked which groups to keep. entity_triage is already stored (it
        # survives this restart); apply the selection and pre-approve so seeding
        # skips re-triaging and goes straight to mapping — no second ask.
        tr = repo.get_setting("entity_triage")
        if tr:
            from ..domain.onboarding.triage import keepset_from
            sel = body.get("triage") or {}
            kept = keepset_from(tr, set(sel.get("excluded_labels") or []),
                                set(sel.get("included_labels") or []))
            kset = set(kept)
            tr["kept"] = kept
            tr["kept_count"] = len(kept)
            for c in tr.get("clusters", []):
                c["kept"] = sum(1 for e in c.get("entities", []) if e in kset)
            repo.set_setting("entity_triage", tr)
            repo.set_setting("triage.approved", True)
            repo.set_setting("triage.awaiting", False)

        if body.get("modelFamily"):
            from ..domain.training.trainer import set_model_family
            try:
                set_model_family(repo, str(body["modelFamily"]))
            except ValueError:
                pass  # unknown family from a stale client → keep the default

        def _slug(name: str) -> str:
            return _re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "member"

        for m in body.get("members", []):
            repo.save_person(Person(id=_slug(m["name"]), name=m["name"],
                                    avatar=m.get("avatar"),
                                    email=(m.get("email") or "").strip() or None,
                                    newsletter=bool(m.get("newsletter", False)),
                                    ha_person_entity=m.get("personEntity") or None,
                                    notify_service=m.get("notifyService") or None,
                                    has_device=bool(m.get("hasDevice", True)),
                                    notify_system=bool(m.get("notifySystem", False)),
                                    ask_budget_per_day=int(m.get("askBudget", 8))))

        for slug, name, phrase in TAXONOMY_PRESETS.get(body.get("taxonomyPreset", "standard"), []):
            repo.save_activity(Activity(slug=slug, name=name, phrase=phrase,
                                        silent=_is_sleep_like(slug)))
        from ..domain.labeling.taxonomy import ensure_hierarchy
        ensure_hierarchy(repo)   # cooking/eating/movie/working → children of home
        repo.set_setting("default_activity", "home")

        # SLOW work (inventory, LLM mapping, rules) is deferred to the next
        # boot (domain/onboarding/seed.py) so this request answers in
        # milliseconds and the auto-login cookie reliably reaches the browser.
        repo.set_setting("seed.pending", {"members": body.get("members", [])})

        # treat the install build as already seen, so the buddy's "what's new"
        # only ever fires for a LATER update, never on first boot.
        from ..domain.whatsnew import mark_seen
        mark_seen(repo)

        # Warm start: an external bucket (HA→Influx) gives the longest history;
        # otherwise pull ~10 days from HA's own recorder via the history API, so
        # EVERY home gets a provisional model on day one — no integration needed.
        if influx.get("mode") == "external" and influx.get("sourceBucket"):
            repo.set_setting("fasttrack.pending",
                             {"source_bucket": influx["sourceBucket"]})
        else:
            repo.set_setting("fasttrack.pending", {"source": "recorder", "days": 10})

        # sign the new admin in right away (session survives the restart)
        from .. import security
        user = repo.verify_login(acct["email"], acct["password"])
        if user is not None:
            cookie, sha = security.mint_session()
            repo.create_session(user.id, sha)
            _set_session_cookie(response, request, cookie)

        # restart to (re)build adapters with the saved connections
        if os.getenv("HEARTH_NO_RESTART") != "1":
            asyncio.get_running_loop().call_later(1.0, os._exit, 0)
        # warm start always runs now (external bucket or HA recorder)
        return {"ok": True, "restarting": True, "fasttrack": True}

    def _guard_url(url: str) -> None:
        from ..urlguard import url_block_reason
        reason = url_block_reason(url)
        if reason:
            raise HTTPException(400, reason)

    @api.post("/ha/test")
    async def ha_test(body: dict) -> dict:
        """Staged wizard check; body {url, token}. Read-only, saves nothing."""
        from ..adapters.ha_probe import probe
        _guard_url(body.get("url", ""))
        return await probe(body.get("url", ""), body.get("token", ""))

    @api.post("/ha/inventory")
    async def ha_inventory(body: dict) -> dict:
        """Pre-save inventory scan: full metadata + heuristic suggestions count.

        Tries the WebSocket registry first (entities carry device_id /
        config_entry_id, plus the device + integration catalogs) so triage can
        reason in the HA hierarchy; falls back to a REST /api/states scan when WS
        isn't reachable (older setups, restricted tokens)."""
        from ..adapters.ha_probe import rest_inventory
        url, token = body.get("url", ""), body.get("token", "")
        _guard_url(url)
        devices: list[dict] = []
        integrations: list[dict] = []
        inventory: list[dict] = []
        try:
            from ..adapters.ha_websocket import HaWebSocketSource

            class _AdHocHa:
                def get_connection(self, kind):
                    return {"url": url, "token": token} if kind == "ha" else None
            tree = await HaWebSocketSource(_AdHocHa()).discover_all()
            inventory = tree.get("entities") or []
            devices = tree.get("devices") or []
            integrations = tree.get("integrations") or []
        except Exception:
            log.info("WS inventory unavailable — REST fallback", exc_info=True)
        if not inventory:
            inventory = await rest_inventory(url, token)
        suggested = heuristic_bindings(inventory)
        return {"count": len(inventory),
                "bindable": len(suggested),
                "domains": len({e["domain"] for e in inventory}),
                "inventory": inventory,
                "devices": devices,
                "integrations": integrations}

    @api.post("/influx/inspect")
    def influx_inspect(body: dict) -> dict:
        """Staged wizard check; body {url, org, token} OR {mode: "bundled"}
        (server fills in its own env credentials). Read-only, saves nothing."""
        from ..adapters.influx_store import inspect_influx
        if body.get("mode") == "bundled":
            from ..config import settings as cfg
            return inspect_influx(cfg.influx_url, cfg.influx_org, cfg.influx_token)
        _guard_url(body.get("url", ""))
        return inspect_influx(body.get("url", ""), body.get("org", ""),
                              body.get("token", ""))

    @api.post("/influx/ui-password")
    def influx_ui_password(body: dict) -> dict:
        """Set the bundled InfluxDB web-UI password for the 'hearth' user, via the
        admin token Hearth already holds — so a UI-only install (which never sees
        .env) can log into the database to browse raw data. Hearth does NOT store
        this password; the user picks it and can reset it again here anytime."""
        pw = body.get("password") or ""
        if len(pw) < 8:
            raise HTTPException(400, "password must be at least 8 characters")
        conn = repo.get_connection("influx")
        if conn and conn.get("token"):
            url, token = conn["url"], conn["token"]
        else:                                   # bundled/env-only install (no saved conn)
            from ..config import settings as cfg
            if not cfg.influx_token:
                raise HTTPException(409, "InfluxDB isn't configured")
            url, token = cfg.influx_url, cfg.influx_token
        username = body.get("username") or "hearth"
        from ..adapters.influx_store import set_ui_password
        try:
            set_ui_password(url, token, username, pw)
        except Exception as exc:
            log.warning("influx ui-password set failed: %s", exc)
            raise HTTPException(502, "Couldn't set the password — check the logs")
        return {"ok": True, "username": username}

    # ── persons ────────────────────────────────────────────────────────────
    @api.get("/persons")
    def persons() -> list[Person]:
        return repo.persons()

    @api.post("/persons")
    def save_person(p: Person) -> Person:
        if getattr(p, "email", None):
            from ..security import valid_email
            if not valid_email(p.email):
                raise HTTPException(400, "that doesn't look like a valid email address")
        return repo.save_person(p)

    @api.post("/persons/{person_id}/avatar")
    def upload_avatar(person_id: str, body: dict) -> dict:
        """Accept a data-URL image (base64), store it under the uploads dir, and
        point the person's avatar at it. JSON, so no multipart dependency."""
        import base64
        import re
        import time
        person = next((p for p in repo.persons() if p.id == person_id), None)
        if person is None:
            raise HTTPException(404, "unknown person")
        m = re.match(r"data:image/(png|jpeg|jpg|webp|gif);base64,(.+)$",
                     (body.get("image") or "").strip(), re.S)
        if not m:
            raise HTTPException(400, "expected a PNG/JPEG/WebP/GIF data URL")
        ext = "jpg" if m.group(1) == "jpeg" else m.group(1)
        try:
            raw = base64.b64decode(m.group(2), validate=True)
        except Exception:
            raise HTTPException(400, "invalid base64 image")
        if len(raw) > 4 * 1024 * 1024:
            raise HTTPException(413, "image too large (max 4 MB)")
        uploads = deps["uploads_dir"]
        safe = re.sub(r"[^a-z0-9_-]", "", person_id.lower()) or "person"
        for old in uploads.glob(f"{safe}.*"):
            old.unlink(missing_ok=True)
        (uploads / f"{safe}.{ext}").write_bytes(raw)
        person.avatar = f"upload:/uploads/{safe}.{ext}?v={int(time.time())}"
        repo.save_person(person)
        return {"avatar": person.avatar}

    @api.get("/notify/mute")
    async def notify_mute_get() -> dict:
        """The push-mute entity (vacation/guest mode) + whether it's muting NOW."""
        from ..adapters.ha_rest import MUTE_SETTING, ha_entity_state
        entity = repo.get_setting(MUTE_SETTING) or ""
        state = await ha_entity_state(repo, entity) if entity else None
        return {"entity": entity, "state": state,
                "muted": (state or "").lower() == "on"}

    @api.post("/notify/mute")
    async def notify_mute_set(body: dict) -> dict:
        """Set (or clear, with empty) the HA entity that mutes all phone pushes
        while it reads 'on'. Predictions, questions and the Inbox keep working —
        only the pushes stop."""
        from ..adapters.ha_rest import MUTE_SETTING, ha_entity_state
        entity = (body.get("entity") or "").strip()
        if entity and "." not in entity:
            raise HTTPException(400, "that doesn't look like an HA entity id")
        repo.set_setting(MUTE_SETTING, entity)
        state = await ha_entity_state(repo, entity) if entity else None
        if entity and state is None:
            # saved, but be honest that Hearth can't read it right now
            return {"ok": True, "entity": entity, "state": None, "muted": False,
                    "warning": "saved, but I can't read that entity from Home "
                               "Assistant right now — check the id"}
        return {"ok": True, "entity": entity, "state": state,
                "muted": (state or "").lower() == "on"}

    @api.post("/persons/{person_id}/forget")
    async def forget_person_ep(person_id: str, body: dict | None = None) -> dict:
        """Remove & forget a member who's left — a genuine erasure of everything
        that's theirs, keeping the rest of the household's data. `keep_sensors`
        (default false) leaves their bindings in place (e.g. a shared device that
        was mis-assigned to them). The people who remain are retrained in the
        background so their models stop leaning on the person who's gone."""
        import asyncio
        tsdb = deps.get("tsdb")
        from ..domain.people import forget_person
        res = forget_person(repo, tsdb, person_id,
                            drop_bindings=not (body or {}).get("keep_sensors", False))
        if not res.get("ok"):
            raise HTTPException(404, "unknown person")
        store = deps.get("models")

        async def _refresh(pid: str) -> None:
            try:
                from ..domain.training.trainer import train_person
                await asyncio.to_thread(train_person, pid, tsdb, repo, store)
            except Exception:
                log.exception("post-forget retrain failed for %s", pid)

        if tsdb is not None and store is not None:
            for pid in res.get("retrain", []):
                asyncio.create_task(_refresh(pid))
        return res

    @api.get("/persons/orphans")
    def person_orphans() -> dict:
        """Identities with stored history but no current person — reclaimable via
        relink (e.g. after a rename+reseed left the old name's data behind)."""
        from ..domain.people import orphaned_identities
        return {"orphans": orphaned_identities(repo, deps.get("tsdb"))}

    @api.post("/persons/{person_id}/relink")
    async def relink_person_ep(person_id: str, body: dict) -> dict:
        """Reclaim orphaned history: re-key this person onto a previous identity
        `old_id`. No time-series is moved. Then retrain them on the recovered data."""
        import asyncio
        old_id = (body or {}).get("old_id", "")
        from ..domain.people import relink_person
        res = relink_person(repo, person_id, old_id)
        if not res.get("ok"):
            raise HTTPException(400, res.get("reason", "relink failed"))
        tsdb, store = deps.get("tsdb"), deps.get("models")
        if tsdb is not None and store is not None:
            async def _refresh() -> None:
                try:
                    from ..domain.training.trainer import train_person
                    await asyncio.to_thread(train_person, res["id"], tsdb, repo, store)
                except Exception:
                    log.exception("post-relink retrain failed for %s", res.get("id"))
            asyncio.create_task(_refresh())
        return res

    # ── bindings ───────────────────────────────────────────────────────────
    @api.get("/bindings")
    def bindings() -> list[Binding]:
        return repo.bindings()

    @api.post("/bindings")
    def save_binding(b: Binding) -> Binding:
        return repo.save_binding(b)

    @api.delete("/bindings/{binding_id}")
    def delete_binding(binding_id: int) -> dict:
        repo.delete_binding(binding_id)
        return {"ok": True}

    @api.post("/bindings/prune-empty")
    def prune_empty() -> dict:
        """Disable bindings that have NO observations in the last 7 days — empty
        feature columns that only add noise. Person bindings are kept. Reversible
        on this page once the sensor produces data."""
        from ..domain.schemas import Role
        tsdb = deps.get("tsdb")
        if tsdb is None:
            raise HTTPException(409, "Connect InfluxDB first")
        names = [b.name for b in repo.bindings() if b.enabled]
        counts = tsdb.raw_event_counts(names, days=7)
        pruned = []
        for b in repo.bindings():
            if (b.enabled and b.role != Role.PERSON
                    and counts.get(b.name, 0) == 0):
                b.enabled = False
                repo.save_binding(b)
                pruned.append(b.name)
        return {"disabled": len(pruned), "names": pruned}

    @api.post("/bindings/cleanup")
    def bindings_cleanup() -> dict:
        """Prune seeded bindings the improved heuristics would no longer
        suggest: device_tracker noise + diagnostics blocklist. Person bindings
        for household members (person.*) are always kept."""
        from ..domain.features.person_scope import binding_owner
        from ..domain.onboarding.advisor import is_bindable
        removed, owned = [], 0
        persons_now = repo.persons()
        for b in repo.bindings():
            if b.entity_id.split(".")[0] == "person":
                continue
            if not is_bindable(b.entity_id, b.role):
                repo.delete_binding(b.id)
                removed.append(b.entity_id)
                continue
            if not b.person_id:
                owner = binding_owner(b, persons_now)
                if owner:
                    b.person_id = owner
                    repo.save_binding(b)
                    owned += 1
        return {"removed": len(removed), "entities": removed,
                "owners_assigned": owned}

    @api.post("/ha/sync")
    async def ha_sync() -> dict:
        """Rescan Home Assistant: add new sensors, update rooms from areas.
        Uses the LLM for new entities when a key is configured."""
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        from ..domain.onboarding.inventory_sync import sync_inventory
        return await sync_inventory(repo, events,
                                    use_llm=repo.get_connection("llm") is not None)

    @api.get("/ha/entities")
    async def ha_entities() -> dict:
        """The FULL Home Assistant entity list (for the 'Add sensor' search). Each
        item is flagged with whether it's already bound (and to what role/member),
        whether it's a genuine home/away tracker, and the heuristic suggested role.
        Returns counts so the UI can show 'discovered / bound / available'."""
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        from ..domain.onboarding.advisor import is_person_tracker, suggest_role
        inv = await events.discover_entities()
        by_id = {b.entity_id: b for b in repo.bindings()}
        persons = {p.id: p.name for p in repo.persons()}
        out, n_disabled = [], 0
        for e in inv:
            if e.get("disabled"):
                n_disabled += 1
                continue
            eid = e["entity_id"]
            role = suggest_role(e)
            b = by_id.get(eid)
            out.append({"entity_id": eid, "domain": e.get("domain"),
                        "friendly_name": e.get("friendly_name"), "area": e.get("area"),
                        "state": e.get("state"),
                        "suggested_role": role.value if role else None,
                        "is_tracker": is_person_tracker(eid, e.get("friendly_name") or ""),
                        "bound": b is not None,
                        "bound_role": b.role.value if b else None,
                        "bound_person": persons.get(b.person_id) if b and b.person_id else None})
        return {"entities": out, "total": len(inv), "disabled": n_disabled,
                "bound": len(by_id), "available": sum(1 for e in out if not e["bound"])}

    @api.get("/sensors/unassigned")
    async def sensors_unassigned() -> dict:
        """Entities Hearth left unbound but that look RELEVANT (diagnostics/noise
        hidden), ranked so the easy wins — ones with a heuristic guess — come first.
        The 'review the long tail' surface for sensor coverage."""
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        from ..domain.onboarding.advisor import is_noise, suggest_role
        inv = await events.discover_entities()
        bound = {b.entity_id for b in repo.bindings()}
        items, noise = [], 0
        for e in inv:
            if e.get("disabled") or e["entity_id"] in bound:
                continue
            if is_noise(e):
                noise += 1
                continue
            role = suggest_role(e)
            items.append({"entity_id": e["entity_id"], "domain": e.get("domain"),
                          "friendly_name": e.get("friendly_name"), "area": e.get("area"),
                          "device_class": e.get("device_class"), "state": e.get("state"),
                          "suggested_role": role.value if role else None})
        items.sort(key=lambda it: (it["suggested_role"] is not None,
                                   bool(it["device_class"]), bool(it["area"])), reverse=True)
        return {"unassigned": items, "count": len(items), "noise_hidden": noise,
                "has_llm": repo.get_connection("llm") is not None}

    @api.post("/sensors/assign")
    def sensors_assign(body: dict) -> dict:
        """Bind one entity to a role the user (or AI) chose — the manual/override
        path, so it works even for entities the heuristic skipped."""
        from ..domain.features.person_scope import binding_owner
        from ..domain.onboarding.advisor import _slugify, is_bindable
        from ..domain.schemas import Role
        eid = (body.get("entity_id") or "").strip()
        role_s = (body.get("role") or "").strip()
        if not eid or not role_s:
            raise HTTPException(400, "entity_id and role required")
        try:
            role = Role(role_s)
        except Exception:
            raise HTTPException(400, f"unknown role {role_s}")
        if not is_bindable(eid, role, override=True):
            raise HTTPException(400, "this entity can't back that role (stateless or blocked)")
        name = _slugify(eid)
        taken = {b.name for b in repo.bindings()}
        while name in taken:
            name += "_2"
        b = Binding(entity_id=eid, role=role, name=name, room=body.get("area"), enabled=True)
        b.person_id = binding_owner(b, repo.persons())
        repo.save_binding(b)
        return {"ok": True, "name": name, "role": role.value}

    @api.post("/sensors/unassigned/suggest")
    async def sensors_unassigned_suggest() -> dict:
        """Ask the AI to propose roles for just the unassigned entities (scoped, so
        it's cheap). Returns suggestions the user accepts one tap at a time."""
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        if repo.get_connection("llm") is None:
            raise HTTPException(409, "Add an AI key in Settings → Connections")
        from ..adapters.openrouter_llm import OpenRouterAdvisor
        from ..domain.onboarding.advisor import is_noise
        inv = await events.discover_entities()
        bound = {b.entity_id for b in repo.bindings()}
        targets = [e for e in inv if not e.get("disabled")
                   and e["entity_id"] not in bound and not is_noise(e)]
        try:
            props = await OpenRouterAdvisor(repo).propose_bindings(targets, repo.persons())
        except Exception:
            log.exception("scoped AI suggestion failed")
            raise HTTPException(502, "AI suggestion failed — check the logs")
        return {"suggestions": [{"entity_id": b.entity_id, "role": b.role.value}
                                for b in props]}

    @api.get("/hierarchy/pending")
    def hierarchy_pending() -> dict:
        """New devices Hearth spotted and is offering to integrate (device_watch)."""
        return {"pending": repo.get_setting("ha.pending_nodes") or []}

    @api.post("/hierarchy/scan")
    async def hierarchy_scan() -> dict:
        """Scan HA now for newly-added devices (also runs daily)."""
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        from ..domain.onboarding.device_watch import scan_new_nodes
        return await scan_new_nodes(repo, events)

    async def _decide_node(nid: str, decision: str) -> dict:
        """Shared core of the new-device answer — called by the Sensors page
        (POST /hierarchy/decide) AND by the notification's Yes/No buttons
        (via /feedback/action). Idempotent: an already-decided node no-ops."""
        pending = repo.get_setting("ha.pending_nodes") or []
        node = next((p for p in pending if p.get("id") == nid), None)
        if node is None:
            return {"ok": True, "note": "already decided"}
        from ..domain.advisories import clear_advisory
        from ..domain.events import record_event
        from ..domain.hierarchy import set_decision
        bound = 0
        if decision == "skip":
            set_decision(repo, "device", nid, "skip")
        else:
            set_decision(repo, "device", nid, "keep")
            events = deps.get("events")
            inv = (await events.discover_entities()) if events else []
            by_id = {e["entity_id"]: e for e in inv}
            from ..domain.features.person_scope import binding_owner
            from ..domain.onboarding.advisor import _slugify, is_bindable, suggest_role
            taken = {b.name for b in repo.bindings()}
            have = {b.entity_id for b in repo.bindings()}
            newly: list[str] = []
            unplaced: list[dict] = []
            for eid in node.get("entities", []):
                e = by_id.get(eid)
                if not e or eid in have:
                    continue
                role = suggest_role(e)
                if role is None or not is_bindable(eid, role):
                    unplaced.append(e)           # heuristics can't name this one
                    continue
                name = _slugify(eid)
                while name in taken:
                    name += "_2"
                taken.add(name)
                b = Binding(entity_id=eid, role=role, name=name, room=e.get("area"), enabled=True)
                b.person_id = binding_owner(b, repo.persons())
                repo.save_binding(b)
                newly.append(eid)
                bound += 1
            # Entities the heuristics couldn't place (a toothbrush, an exotic
            # BLE gadget) get the same LLM look onboarding would have given
            # them — saying Yes to the device IS the consent. Without this,
            # "integrate" on novel hardware added 0 sensors and did nothing.
            llm_bound = 0
            if unplaced and repo.get_connection("llm"):
                try:
                    from ..adapters.openrouter_llm import OpenRouterAdvisor
                    for b in await OpenRouterAdvisor(repo).propose_bindings(
                            unplaced, repo.persons()):
                        if b.entity_id in have or b.entity_id in newly:
                            continue
                        while b.name in taken:
                            b.name += "_2"
                        taken.add(b.name)
                        b.person_id = b.person_id or binding_owner(b, repo.persons())
                        repo.save_binding(b)
                        newly.append(b.entity_id)
                        llm_bound += 1
                        bound += 1
                except Exception:
                    log.exception("new-device LLM binding pass failed — "
                                  "heuristic bindings only")
            # scoped re-analysis + retrain over the new entities, exactly like
            # the Sensors-page approve flow (feature architect designs their
            # features; ensure_history absorbs the feature-set change).
            if newly and deps.get("tsdb") is not None:
                import asyncio

                from ..domain.onboarding.integrate import integrate
                advisor = None
                if repo.get_connection("llm"):
                    from ..adapters.openrouter_llm import OpenRouterAdvisor
                    advisor = OpenRouterAdvisor(repo)
                asyncio.create_task(integrate(
                    repo, approved_ids=list(newly), advisor=advisor,
                    events=events, tsdb=deps.get("tsdb"),
                    store=deps.get("models")))
        repo.set_setting("ha.pending_nodes", [p for p in pending if p.get("id") != nid])
        clear_advisory(repo, f"newnode:{nid}")
        name = node.get("name") or nid
        detail = f"{bound} sensor(s) added" if bound else ""
        if decision != "skip" and bound:
            if llm_bound:
                detail += f" ({llm_bound} recognised by the AI)"
            detail += " — analyzing + retraining."
        record_event(repo, "device_" + ("integrated" if decision == "integrate" else "skipped"),
                     f"{'Integrated' if decision == 'integrate' else 'Skipped'} {name}",
                     detail)
        return {"ok": True, "decision": decision, "bound": bound, "name": name}

    @api.post("/hierarchy/decide")
    async def hierarchy_decide(body: dict) -> dict:
        """Answer a new-device offer: integrate (bind its useful entities + it folds
        into the next retrain) or skip (remembered, not re-asked)."""
        nid = (body.get("id") or "").strip()
        decision = (body.get("decision") or "").strip()
        if not nid or decision not in ("integrate", "skip"):
            raise HTTPException(400, "id and decision (integrate|skip) required")
        return await _decide_node(nid, decision)

    @api.get("/hierarchy")
    async def hierarchy_tree() -> dict:
        """The live integration → device → entity tree with a relevance verdict at
        every level — the spine the Sensors page renders. Entities with no device are
        returned under `orphans`."""
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        from ..domain.hierarchy import (device_relevance, integration_relevance,
                                        load_decisions, relevance_of)
        tree = await events.discover_all()
        integrations, devices, entities = tree["integrations"], tree["devices"], tree["entities"]
        integ_by = {i["entry_id"]: i for i in integrations if i.get("entry_id")}
        dev_by = {d["id"]: d for d in devices if d.get("id")}
        dec = load_decisions(repo)
        bound = {b.entity_id for b in repo.bindings()}

        dev_ents: dict = {}
        orphans = []
        for e in entities:
            if e.get("disabled"):
                continue
            rel, level, reason = relevance_of(e, dev_by, integ_by, dec)
            item = {"entity_id": e["entity_id"], "name": e.get("friendly_name") or e["entity_id"],
                    "relevance": rel, "level": level, "reason": reason,
                    "bound": e["entity_id"] in bound, "area": e.get("area")}
            did = e.get("device_id")
            if did in dev_by:
                dev_ents.setdefault(did, []).append(item)
            else:
                orphans.append(item)

        integ_devs: dict = {}
        for did, d in dev_by.items():
            ents = dev_ents.get(did)
            if not ents:
                continue
            drel = dec["device"].get(did) or device_relevance(d)
            ce = (d.get("config_entries") or [None])[0]
            integ_devs.setdefault(ce, []).append({
                "id": did, "name": d.get("name") or d.get("model") or did,
                "manufacturer": d.get("manufacturer"), "model": d.get("model"),
                "area": d.get("area"), "relevance": drel,
                "keep_n": sum(1 for x in ents if x["relevance"] == "keep"), "entities": ents})

        out = []
        for eid, i in integ_by.items():
            devs = integ_devs.get(eid)
            if not devs:
                continue
            irel = dec["integration"].get(eid) or integration_relevance(i.get("domain"))
            out.append({"entry_id": eid, "domain": i.get("domain"),
                        "title": i.get("title") or i.get("domain"), "relevance": irel,
                        "keep_n": sum(d["keep_n"] for d in devs),
                        "devices": sorted(devs, key=lambda d: -d["keep_n"])})
        out.sort(key=lambda x: -x["keep_n"])
        return {"integrations": out, "orphans": orphans,
                "pending": repo.get_setting("ha.pending_nodes") or []}

    @api.post("/hierarchy/relevance")
    def hierarchy_relevance(body: dict) -> dict:
        """Override relevance at any level (integration|device|entity) — the inline
        keep/skip on the Sensors tree."""
        from ..domain.hierarchy import set_decision
        level = (body.get("level") or "").strip()
        node_id = (body.get("id") or "").strip()
        rel = (body.get("relevance") or "").strip()
        if level not in ("integration", "device", "entity") or not node_id \
                or rel not in ("keep", "skip", "unsure"):
            raise HTTPException(400, "level, id, relevance required")
        set_decision(repo, level, node_id, rel)
        return {"ok": True}

    @api.post("/household/relink")
    async def relink_persons() -> dict:
        """Re-link every member to their home/away entity — LLM match (messy
        names → the right member) with a name fallback. Fixes a member whose
        person.* was missed at setup, without re-running the wizard."""
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        from ..domain.onboarding.advisor import is_person_tracker
        from ..domain.onboarding.person_link import (ensure_member_persons,
                                                      repair_person_bindings)
        # first heal any numeric distance/proximity entity wrongly given the
        # PERSON role (and its inverted away rule), then (re)link real trackers.
        repaired = repair_person_bindings(repo)
        inv = [e for e in await events.discover_entities() if not e.get("disabled")]
        candidates = sum(1 for e in inv
                         if is_person_tracker(e["entity_id"], e.get("friendly_name") or ""))
        matches = {}
        if repo.get_connection("llm"):
            try:
                from ..adapters.openrouter_llm import OpenRouterAdvisor
                matches = await OpenRouterAdvisor(repo).match_person_entities(repo.persons(), inv)
            except Exception:
                log.exception("relink: LLM match failed — name fallback only")
        linked = ensure_member_persons(repo, inv, matches)
        # who's still without a live link, so the UI can guide a manual pick
        unlinked = [p.name for p in repo.persons()
                    if not any(b.role.value == "person" and b.person_id == p.id
                               for b in repo.bindings())]
        return {"linked": linked, "candidates": candidates, "unlinked": unlinked, **repaired}

    @api.get("/buddy")
    def buddy() -> dict:
        """Current phase for the ember buddy (every page) + first-run timeline.
        Pure read; degrades to a neutral 'waiting' state on any error."""
        from ..domain.buddy import buddy_state
        try:
            return buddy_state(repo, deps.get("tsdb"))
        except Exception:
            log.exception("buddy_state failed")
            return {"phase": "live", "tone": "live", "title": "Watching & predicting",
                    "detail": "", "progress": None, "cta": None}

    @api.get("/buddy/insight")
    def buddy_insight(person: str | None = None) -> dict:
        """Plain-language model-health summary (UX10): honest accuracy, whether
        confidence is trustworthy, drift, and the weakest slice — for the buddy
        to explain and the UI to show."""
        from ..domain.insight import model_insight
        pid = person or next((p.id for p in repo.persons()), None)
        if not pid:
            return {"summary": "No household members yet.", "facts": {}}
        return model_insight(pid, repo)

    @api.get("/capability")
    def capability(person: str | None = None) -> dict:
        """Honest per-activity verdict: what the model can and can't actually do,
        with remedies. Aggregates the metrics we already compute + coverage gaps."""
        from ..domain.capability import assess_capability
        from ..domain.coverage.advisor import gaps_from_home
        pid = person or next((p.id for p in repo.persons()), None)
        if not pid:
            return {"person_id": None, "has_model": False, "activities": [],
                    "overall": "No household members yet.", "reliable": [], "needs_help": []}
        record = next((m for m in repo.models(pid)
                       if m.promoted and m.node == "root"), None)
        acts = repo.activities()
        name_of = {a.slug: a.name for a in acts}
        rep = assess_capability(pid, acts, record.metrics if record else None,
                                gaps_from_home(repo), name_of=lambda s: name_of.get(s, s))
        return rep.model_dump(mode="json")

    @api.get("/advisories")
    def advisories_list() -> dict:
        """Active standing advisories + the event timeline, for the Activity page."""
        from ..domain.advisories import active_advisories
        from ..domain.events import list_events
        return {"advisories": active_advisories(repo), "events": list_events(repo)}

    @api.post("/advisories/dismiss")
    def advisories_dismiss(kind: str, days: int = 14) -> dict:
        """Snooze an advisory for `days` (the buddy 'Dismiss' action)."""
        from ..domain.advisories import dismiss_advisory
        dismiss_advisory(repo, kind, days=days)
        return {"ok": True, "kind": kind}

    @api.get("/host")
    def host(request: Request) -> dict:
        """The address Home Assistant should use to reach Hearth (wizard step 10).
        Prefers the LAN IP the installer detected on the host (HEARTH_HOST_IP) —
        correct even when the admin is browsing from the box itself on localhost —
        and otherwise falls back to the address the browser used to get here."""
        import os

        from ..config import settings
        ip = (os.getenv("HEARTH_HOST_IP") or "").strip()
        if ip:
            return {"url": f"http://{ip}:{settings.port}", "ip": ip, "source": "host"}
        host_hdr = request.headers.get("host") or f"localhost:{settings.port}"
        scheme = request.url.scheme or "http"
        return {"url": f"{scheme}://{host_hdr}",
                "ip": host_hdr.split(":")[0], "source": "request"}

    @api.get("/flow")
    def flow() -> dict:
        """Live pipeline map (nodes + edges + this instance's numbers) for the
        animated data-flow diagram. Pure read; never throws."""
        from ..domain.flow import flow_state
        try:
            return flow_state(repo, deps.get("tsdb"))
        except Exception:
            log.exception("flow_state failed")
            return {"phase": "live", "tone": "live", "nodes": {}, "edges": {}}

    @api.get("/methodology")
    def methodology() -> dict:
        """Live numbers that personalise the Methodology page (docs/METHODOLOGY.md).
        Best-effort; every field degrades to null so the page always renders."""
        from ..domain.methodology import build_methodology
        return build_methodology(repo, deps.get("tsdb"))

    @api.post("/rooms/tidy")
    async def rooms_tidy() -> dict:
        """Merge duplicate rooms: fold case/separator variants deterministically,
        then (if an LLM key is set) fold semantic duplicates too."""
        from ..domain.onboarding.rooms import (
            apply_room_mapping, tidy_rooms_deterministic)
        det = tidy_rooms_deterministic(repo)
        merged_llm = 0
        if repo.get_connection("llm") and len(det["rooms"]) > 1:
            try:
                from ..adapters.openrouter_llm import OpenRouterAdvisor
                mapping = await OpenRouterAdvisor(repo).propose_room_canon(det["rooms"])
                merged_llm = apply_room_mapping(repo, mapping)
            except Exception:
                pass
        rooms_now = sorted({b.room for b in repo.bindings() if b.room})
        return {"changed": det["changed"] + merged_llm, "rooms": rooms_now}

    @api.get("/bindings/health")
    def bindings_health(hours: int = 168) -> dict:
        """Per-binding signal health over a selectable window (1h / 24h / 7d via
        ?hours=), plus the training class balance. Answers 'is this sensor
        actually a feature?' — a binding whose feature columns never vary is dead
        weight the model ignores, and a class with 0 windows can never be
        predicted (no examples to learn). The sparkline reflects the window;
        obs/per_day stay a stable 7-day rate."""
        tsdb = deps.get("tsdb")
        if tsdb is None:
            return {"bindings": [], "classes": {}, "note": "InfluxDB not connected"}
        from datetime import datetime, timedelta, timezone
        from ..domain.features.registry import recipe_for
        hours = max(1, min(int(hours), 168 * 4))   # clamp 1h .. 4w
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        persons = [p for p in repo.persons() if p.enabled]
        bindings = repo.bindings()

        # Sparkline = the raw signal over the selected window. Always dense and
        # window-reactive (the feature store is sparse + churns on feature-set
        # version bumps); the raw trace IS the model's per-window input.
        traces = tsdb.raw_traces([b.name for b in bindings], start, end, buckets=60)
        BINARY_ROLES = {"presence", "door", "focus", "media"}

        def _norm(vals):
            if not vals:
                return []
            lo, hi = min(vals), max(vals)
            rng = hi - lo
            return [round((v - lo) / rng, 3) if rng > 1e-9 else 0.0 for v in vals]

        counts = tsdb.raw_event_counts([b.name for b in bindings], days=7)
        # live heartbeat for the coverage map — who fired in the last 15 min
        recent = tsdb.recent_active_names(15) if hasattr(tsdb, "recent_active_names") else set()
        from ..domain.features.evidence import binding_tiers
        tiers = binding_tiers(bindings)
        # per-binding model reliance: max over promoted models of the summed
        # importance of that binding's feature columns (0 if no model yet)
        imp_by_col: dict = {}
        for m in repo.models():
            if not m.promoted:
                continue
            for col, v in (m.metrics.get("importance_all") or {}).items():
                imp_by_col[col] = max(imp_by_col.get(col, 0.0), float(v))

        from ..domain.onboarding.inventory import heuristic_reliability
        # device context (cached from onboarding / the hierarchy scan) so the
        # coverage map can group a multi-sensor device's dots and drop pure
        # diagnostics — loaded once, not per binding.
        from ..domain.hierarchy import load_device_catalog
        _dev_cat = load_device_catalog(repo)
        _ent_dev = repo.get_setting("ha.entity_device") or {}

        def _device_of(entity_id: str):
            d = _dev_cat.get(_ent_dev.get(entity_id))
            if not d:
                return None, None
            name, model = d.get("name"), d.get("model")
            label = (f"{name} — {model}" if name and model
                     and model.lower() not in name.lower() else name or model)
            return _ent_dev.get(entity_id), label

        import re as _re
        _DIAG = _re.compile(r"battery|rssi|link.?quality|signal|firmware|_update\b|"
                            r"last_seen|uptime|restart")

        def _is_diagnostic(b) -> bool:
            return b.role.value == "battery" or bool(
                _DIAG.search(f"{b.entity_id} {b.name}".lower()))

        out = []
        for b in bindings:
            trace = traces.get(b.name, [])
            n_obs = counts.get(b.name, 0)
            if trace:
                status = "constant" if max(trace) - min(trace) < 1e-9 else "alive"
            elif n_obs > 0:
                # Reporting, but string-valued (person home/away, media title…):
                # raw_traces is numeric-only, so there's no sparkline — yet the
                # sensor is genuinely live. It must NOT read as "no_data": that's
                # exactly what stranded the household presence banner forever
                # (person.* state is a string, never a number).
                status = "alive"
            else:
                status = "no_data"
            # deterministic reliability verdict (no LLM needed). The clear
            # statuses map directly; an alive-but-rarely-changing sensor goes
            # through the shared heuristic on its 7-day change rate.
            if status == "no_data":
                reliability, rel_reason = "unusable", "no recent data"
            elif status == "constant":
                reliability, rel_reason = "unusable", "value never changes"
            else:
                reliability, rel_reason = heuristic_reliability(
                    {"distinct_values": 2, "flatline_frac": 0.0,
                     "changes_per_day": round(n_obs / 7, 2)})
            kind = "binary" if b.role.value in BINARY_ROLES else "numeric"
            suffixes = recipe_for(b.role).suffixes
            feature = f"{b.name}_{suffixes[0]}" if suffixes else b.name
            model_use = round(sum(v for c, v in imp_by_col.items()
                                  if c == b.name or c.startswith(b.name + "_")), 4)
            out.append({"id": b.id, "name": b.name, "role": b.role.value,
                        "entity_id": b.entity_id, "enabled": b.enabled,
                        "status": status,
                        "reliability": reliability, "reliability_reason": rel_reason,
                        "spark": _norm(trace) if status == "alive" else [],
                        "kind": kind,
                        "obs": int(counts.get(b.name, 0)),
                        "per_day": round(counts.get(b.name, 0) / 7, 1),
                        "feature": feature, "model_use": model_use,
                        "room": b.room, "tier": tiers.get(b.name, 2),
                        "recent": b.name in recent,
                        **dict(zip(("device_id", "device"), _device_of(b.entity_id))),
                        "diagnostic": _is_diagnostic(b)})
        # class balance from confirmed + bootstrap labels (stable 7-day window)
        classes: dict[str, int] = {}
        label_start = end - timedelta(days=7)
        for p in persons:
            for ev in tsdb.read_labels(p.id, label_start, end):
                classes[ev.label] = classes.get(ev.label, 0) + 1
        # presence health: does each member have a LIVE home/away (person) binding?
        # Without it the away rule can't fire for them — the biggest early-accuracy
        # lever. status comes from the per-binding 'out' we just built.
        status_by_name = {o["name"]: o["status"] for o in out}
        members = []
        for p in persons:
            mine = [b for b in bindings if b.role.value == "person" and b.person_id == p.id]
            # A person who simply hasn't left the house in the window reads as
            # "constant" (home_frac flat at 1.0) — that's valid presence data, not
            # a fault. Only true "no_data" means we've never seen their state.
            # Person state arrives live over the WebSocket, never via any integration.
            alive = any(status_by_name.get(b.name) in ("alive", "constant") for b in mine)
            members.append({"id": p.id, "name": p.name, "has_person": bool(mine),
                            "person_alive": alive})
        return {"bindings": out, "classes": classes, "hours": hours, "members": members,
                "rooms_known": repo.get_setting("ha.areas") or []}

    @api.get("/bindings/coactivation")
    def bindings_coactivation(hours: int = 168) -> dict:
        """Group live sensors by how they FIRE TOGETHER, not by their room label
        — surfaces functional zones (a morning route, a hob+extractor pair) the
        config can't express. Backs the Sensor coverage map's 'By behaviour'
        lens. Layout coords (0..1) come from an MDS embedding of the
        co-activation distance, so clusters drawn near each other really do
        behave alike. Empty clusters → frontend keeps the room grouping."""
        tsdb = deps.get("tsdb")
        if tsdb is None:
            return {"clusters": [], "assign": {}, "note": "InfluxDB not connected"}
        from datetime import datetime, timedelta, timezone

        from ..domain.discovery.coactivation import cluster_sensors
        hours = max(1, min(int(hours), 168 * 4))   # clamp 1h .. 4w
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=hours)
        bindings = [b for b in repo.bindings() if b.enabled]
        raw = tsdb.read_raw(bindings, start, end)
        return cluster_sensors(raw)

    @api.get("/bindings/leadlag")
    def bindings_leadlag(hours: int = 336) -> dict:
        """The home's temporal WIRING — which sensor reliably precedes another and
        by how long (bathroom → bedroom light ~2 min). Lagged cross-correlation of
        per-minute activity. Cached (~6h) since it's a wide, slow-changing read."""
        tsdb = deps.get("tsdb")
        if tsdb is None:
            return {"edges": [], "note": "InfluxDB not connected"}
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        at = repo.get_setting("discovery.leadlag.at")
        cached = repo.get_setting("discovery.leadlag")
        fresh = at and (now - datetime.fromisoformat(at)) < timedelta(hours=6)
        if cached is not None and fresh:
            edges = cached
        else:
            from ..domain.discovery.leadlag import lead_lag_edges
            hrs = max(24, min(int(hours), 168 * 4))
            raw = tsdb.read_raw([b for b in repo.bindings() if b.enabled],
                                now - timedelta(hours=hrs), now)
            edges = lead_lag_edges(raw)
            repo.set_setting("discovery.leadlag", edges)
            repo.set_setting("discovery.leadlag.at", now.isoformat())
        from ..domain.hierarchy import device_label_for
        by = {b.name: b for b in repo.bindings()}

        def _lbl(name: str) -> dict:
            b = by.get(name)
            if b is None:
                return {"name": name}
            return {"name": name, "entity_id": b.entity_id, "room": b.room,
                    "device": device_label_for(repo, b.entity_id)}
        out = [{**e, "from_label": _lbl(e["from"]), "to_label": _lbl(e["to"])} for e in edges]
        from ..domain.markers import suggest_markers_from_leadlag
        suggestions = [{**s, "from_label": _lbl(s["from"]), "to_label": _lbl(s["to"])}
                       for s in suggest_markers_from_leadlag(repo, edges)]
        return {"edges": out, "suggested_markers": suggestions}

    @api.get("/audit/bindings")
    def audit_bindings_ep(refresh: bool = False) -> dict:
        """The binding auto-audit's findings: places where the model leans on a
        device's AMBIENT entity while a direct sibling sits unused. refresh=true
        re-runs detection against the promoted models' importances."""
        from ..domain.binding_audit import run_binding_audit
        if refresh:
            findings = run_binding_audit(repo)
        else:
            findings = repo.get_setting("audit.findings")
            if findings is None:
                findings = run_binding_audit(repo)
        return {"findings": findings or []}

    @api.post("/audit/bindings/apply")
    async def audit_apply(body: dict) -> dict:
        """Apply ONE approved finding (bind the sibling / stop training on the
        ambient one), then retrain in the background — the promotion gate only
        keeps the new model if the fix actually helped."""
        import asyncio
        from ..domain.binding_audit import apply_finding
        findings = repo.get_setting("audit.findings") or []
        finding = next((f for f in findings
                        if f.get("binding_id") == body.get("binding_id")
                        and f.get("kind") == body.get("kind")), None)
        if finding is None:
            raise HTTPException(404, "no such finding (already applied?)")
        res = apply_finding(repo, finding, candidate=body.get("candidate"))
        if not res.get("ok"):
            raise HTTPException(409, res.get("reason", "could not apply"))
        tsdb, store = deps.get("tsdb"), deps.get("models")
        if body.get("retrain", True) and tsdb is not None and store is not None:
            async def _refresh() -> None:
                from ..domain.training.trainer import train_person
                for p in repo.persons():
                    if not p.enabled:
                        continue
                    try:
                        await asyncio.to_thread(train_person, p.id, tsdb, repo, store)
                    except Exception:
                        log.exception("post-audit retrain failed for %s", p.id)
            asyncio.create_task(_refresh())
            res["retraining"] = True
        return res

    @api.get("/bindings/suggest")
    async def suggest() -> list[Binding]:
        events = deps.get("events")
        if events is None:
            raise HTTPException(409, "Connect Home Assistant first")
        inventory = await events.discover_entities()
        return heuristic_bindings([e for e in inventory if not e["disabled"]])

    # ── predictions (dashboard history) ────────────────────────────────────
    @api.get("/predictions")
    def predictions(person: str | None = None, hours: int = 24) -> dict:
        tsdb = deps.get("tsdb")
        if tsdb is None:
            return {"persons": {}, "note": "InfluxDB not connected"}
        from datetime import datetime, timedelta, timezone
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=max(1, min(hours, 24 * 30)))
        # `person` is interpolated into a Flux query downstream and is reachable
        # by an integration-scope bearer token — only ever query KNOWN person
        # ids (defence in depth alongside read_predictions' own escaping).
        known = {p.id for p in repo.persons() if p.enabled}
        if person is not None and person not in known:
            raise HTTPException(404, "no such person")
        targets = [person] if person else sorted(known)
        # Merged activities alias their history (trainer.py) but stored predictions
        # keep the pre-merge slug, so remap at read time — covers past cells AND
        # live predictions from a model not yet retrained. Chain is pre-resolved.
        aliases = repo.get_setting("activity.aliases") or {}
        return {"persons": {pid: _alias_predictions(tsdb.read_predictions(pid, start, end), aliases)
                            for pid in targets}}

    def _alias_predictions(preds: list[dict], aliases: dict) -> list[dict]:
        if not aliases:
            return preds
        a = lambda s: aliases.get(s, s)
        for p in preds:
            p["predicted"] = a(p["predicted"])
            p["smoothed"] = a(p["smoothed"])
            if p.get("parent"):
                p["parent"] = a(p["parent"])
            probs = p.get("probs")
            if probs:
                merged: dict[str, float] = {}
                for k, v in probs.items():           # collapse collided keys
                    merged[a(k)] = merged.get(a(k), 0.0) + v
                p["probs"] = merged
        return preds

    @api.post("/fasttrack/rerun")
    def fasttrack_rerun() -> dict:
        """Re-run the import->features->train pipeline (e.g. after recipe or
        binding changes). Takes effect on next container start."""
        influx = repo.get_connection("influx") or {}
        source = (influx.get("options") or {}).get("source_bucket")
        if not source:
            raise HTTPException(409, "No source bucket configured")
        repo.set_setting("fasttrack.pending", {"source_bucket": source})
        return {"ok": True, "note": "restart the container to start the rerun: "
                                    "docker compose restart hearth"}

    # ── history import (wizard "import history" action) ───────────────────
    @api.post("/import/history")
    def import_history_ep(body: dict) -> dict:
        tsdb = deps.get("tsdb")
        if tsdb is None:
            raise HTTPException(409, "Connect InfluxDB first")
        from datetime import datetime, timedelta, timezone

        from ..adapters.influx_import import (
            earliest_source_time, import_history, retention_floor)
        bucket = body.get("source_bucket")
        if not bucket:
            raise HTTPException(400, "missing 'source_bucket'")
        days = int(body.get("days", 60))   # 0 = import the full recorded history
        end = datetime.now(timezone.utc)
        if days <= 0:
            start = earliest_source_time(tsdb, bucket) or end - timedelta(days=90)
        else:
            start = end - timedelta(days=days)
        # hearth_raw only retains ~90 days — older points are rejected (422), so
        # clamp instead of asking for history that can never be stored.
        start = max(start, retention_floor(repo, end))
        results = import_history(tsdb, bucket, repo.bindings(), start, end)
        return {"imported": results, "span_days": max(1, (end - start).days)}

    # ── activities & rules (taxonomy) ──────────────────────────────────────
    @api.get("/activities")
    def activities() -> list[Activity]:
        return repo.activities()

    @api.post("/activities")
    def save_activity(a: Activity) -> Activity:
        return repo.save_activity(a)

    @api.post("/activities/merge")
    def merge_activities(body: dict) -> dict:
        """Fold `from_slug` into `into_slug`: reassign its children, migrate its
        rules/markers, alias its history so past + future labels count as the
        target, then drop the duplicate. Aliases are applied at training time
        (trainer), so no Influx rewrite is needed."""
        frm = (body.get("from_slug") or "").strip()
        into = (body.get("into_slug") or "").strip()
        if not frm or not into or frm == into:
            raise HTTPException(400, "from_slug and into_slug required and must differ")
        by = {a.slug: a for a in repo.activities()}
        if frm not in by or into not in by:
            raise HTTPException(404, "activity not found")
        src, dst = by[frm], by[into]
        for a in repo.activities():                       # reparent children
            if a.parent_id == src.id:
                a.parent_id = dst.id
                repo.save_activity(a)
        for r in repo.rules():                            # migrate rules
            if r.activity_slug == frm:
                r.activity_slug = into
                repo.save_rule(r)
        from ..domain.markers import load_markers, save_markers
        mks, changed = repo_markers_remap(repo, load_markers, frm, into)
        if changed:
            save_markers(repo, mks)
        aliases = repo.get_setting("activity.aliases") or {}
        aliases = {k: (into if v == frm else v) for k, v in aliases.items()}  # rechain
        aliases[frm] = into
        repo.set_setting("activity.aliases", aliases)
        repo.delete_activity(frm)
        from ..domain.events import record_event
        record_event(repo, "activity_merged", f"Merged “{src.name}” into “{dst.name}”",
                     "past and future labels now count as one.")
        return {"ok": True, "merged": frm, "into": into}

    def repo_markers_remap(repo, load_markers, frm, into):
        mks = load_markers(repo)
        changed = False
        for m in mks:
            if m.to_state == frm:
                m.to_state = into; changed = True
            if m.from_state == frm:
                m.from_state = into; changed = True
        return mks, changed

    @api.post("/activities/delete")
    def delete_activity_ep(body: dict) -> dict:
        """Remove an activity. Children move up to top level; its rules are
        disabled. Labels for a class that no longer exists are simply ignored at
        training — use merge instead if you want to keep the data."""
        slug = (body.get("slug") or "").strip()
        by = {a.slug: a for a in repo.activities()}
        if not slug or slug not in by:
            raise HTTPException(404, "activity not found")
        node = by[slug]
        for a in repo.activities():
            if a.parent_id == node.id:
                a.parent_id = None
                repo.save_activity(a)
        for r in repo.rules():
            if r.activity_slug == slug and r.enabled:
                r.enabled = False
                repo.save_rule(r)
        repo.delete_activity(slug)
        from ..domain.events import record_event
        record_event(repo, "activity_deleted", f"Deleted activity “{node.name}”", "")
        return {"ok": True, "deleted": slug}

    @api.post("/rules/regenerate")
    def regenerate_rules(body: dict | None = None) -> dict:
        """Regenerate starter rules from current bindings. Replaces previous
        auto-generated rules; user-edited ones (changed predicate/priority)
        are simply replaced too in v1 — the Activities page is the editor."""
        from ..domain.labeling.starter_rules import starter_rules
        existing = repo.rules()
        for r in existing:
            if r.origin == "user" and r.id is not None:
                # v1: regenerate replaces all; refine when Activities UI lands
                pass
        rules = starter_rules(repo.bindings(), repo.activities())
        saved = [repo.save_rule(r) for r in rules]
        return {"generated": len(saved),
                "rules": [{"activity": r.activity_slug, "person": r.person_id,
                           "predicate": r.predicate} for r in saved]}

    @api.get("/rules")
    def rules() -> list[Rule]:
        return repo.rules()

    @api.post("/rules")
    def save_rule(r: Rule) -> Rule:
        return repo.save_rule(r)

    # ── models (registry + actions) ────────────────────────────────────────
    @api.get("/models")
    def models(person: str | None = None) -> list:
        return repo.models(person)

    @api.post("/models/train")
    def train_now(body: dict) -> dict:
        tsdb = deps.get("tsdb")
        if tsdb is None:
            raise HTTPException(409, "Connect InfluxDB first")
        from ..domain.training.trainer import train_person
        person_id = body.get("person_id")
        if not person_id:
            raise HTTPException(400, "missing 'person_id'")
        # no 'weeks' in body → use the configured training window (Settings → Model)
        weeks = int(body["weeks"]) if body.get("weeks") is not None else None
        record = train_person(person_id, tsdb, repo, deps["models"],
                              weeks=weeks,
                              force=bool(body.get("force", False)))
        if record is None:
            return {"trained": False, "reason": "not enough data or one class only"}
        # fresh model → immediately re-audit what it leans on, so a wrong-sensor
        # reliance surfaces as a finding right when the user is looking
        audit_findings = 0
        if record.promoted:
            try:
                from ..domain.binding_audit import run_binding_audit
                audit_findings = len(run_binding_audit(repo))
            except Exception:
                log.exception("post-train binding audit failed")
        return {"trained": True, "version": record.version,
                "promoted": record.promoted, "metrics": record.metrics,
                "audit_findings": audit_findings}

    @api.get("/models/cadence")
    def models_cadence() -> dict:
        """Per-person adaptive training cadence: daily while improving, easing to
        weekly once the promotion gate keeps saying 'no better'."""
        from ..domain.training.cadence import cadence_for
        return {p.id: cadence_for(repo, p.id)
                for p in repo.persons() if p.enabled}

    @api.post("/models/{model_id}/promote")
    def promote(model_id: int) -> dict:
        if not repo.promote_model(model_id):
            raise HTTPException(404, "unknown model")
        return {"ok": True}

    @api.post("/models/rollback")
    def rollback_ep(body: dict) -> dict:
        from ..domain.training.trainer import rollback
        if not body.get("person_id"):
            raise HTTPException(400, "missing 'person_id'")
        record = rollback(body["person_id"], repo)
        if record is None:
            raise HTTPException(409, "nothing to roll back to")
        return {"ok": True, "version": record.version}

    @api.get("/models/gate")
    def models_gate(person: str) -> dict:
        """Version diff + promotion-gate explanation (UX9): the newest candidate
        vs the live model, with the deltas and WHY the gate decided as it did."""
        from ..domain.training.trainer import load_training_config, promotion_explain
        roots = sorted((m for m in repo.models(person) if m.node == "root"),
                       key=lambda m: -(m.id or 0))
        live = next((m for m in roots if m.promoted), None)
        candidate = next((m for m in roots if m is not live), None)
        if live is None or candidate is None:
            return {}
        margin = load_training_config(repo).promotion_margin
        keys = ["accuracy_gold", "accuracy_confirmed", "accuracy_bootstrap", "auc_macro"]
        deltas = {k: {"candidate": candidate.metrics.get(k), "live": live.metrics.get(k)}
                  for k in keys}
        return {"live": live.version, "candidate": candidate.version,
                "deltas": deltas, "gate": promotion_explain(candidate, live, margin)}

    # ── labels: bulk range + question skip ────────────────────────────────
    @api.post("/labels/bulk")
    def labels_bulk(body: dict) -> dict:
        """body: {person_id, start, end (ISO), activity}

        A manual correction is the user's ground truth, so it does two things:
        (1) stores a CONFIRMED training label the next model learns from, and
        (2) overwrites the displayed prediction for each window so the dashboard
        reflects the correction at once (Influx last-write-wins on the window
        timestamp; model_version='correction' marks it user-set, not model
        output). This is why a corrected heatmap cell repaints immediately."""
        tsdb = deps.get("tsdb")
        if tsdb is None:
            raise HTTPException(409, "Connect InfluxDB first")
        from datetime import datetime

        from ..domain.labeling.bulk import bulk_label_events
        from ..domain.schemas import Prediction
        missing = [k for k in ("person_id", "start", "end", "activity") if not body.get(k)]
        if missing:
            raise HTTPException(400, f"missing {', '.join(missing)}")
        activity = body["activity"]
        try:
            start_dt = datetime.fromisoformat(body["start"])
            end_dt = datetime.fromisoformat(body["end"])
        except (ValueError, TypeError):
            raise HTTPException(400, "start/end must be ISO datetimes")
        events = bulk_label_events(
            body["person_id"],
            start_dt,
            end_dt,
            activity,
            source=body.get("source", "bulk"))
        for ev in events:
            tsdb.write_label(ev)
            tsdb.write_prediction(Prediction(
                person_id=ev.person_id, window_ts=ev.window_ts,
                model_version="correction", predicted=activity, smoothed=activity,
                confidence=1.0, probabilities={activity: 1.0}))
        # The live lanes also write predictions at 5-min stamps between the 30-min
        # grid points. The heatmap colours an hour by MAJORITY vote across its
        # rows, so grid-stamp corrections alone get outvoted ~12:2 wherever the
        # model had already predicted — the cell looked uncorrectable. Overwrite
        # every existing row in the range at ITS OWN timestamp (same series →
        # fields merge in place) so the whole hour votes for the correction.
        overwritten = 0
        try:
            for row in tsdb.read_predictions(body["person_id"], start_dt, end_dt):
                if row.get("model_version") == "correction":
                    continue
                ts = datetime.fromisoformat(row["time"])
                tsdb.write_prediction(Prediction(
                    person_id=body["person_id"], window_ts=ts,
                    model_version="correction", predicted=activity,
                    smoothed=activity, confidence=1.0,
                    probabilities={activity: 1.0}))
                overwritten += 1
        except Exception:
            log.exception("bulk label: off-grid prediction overwrite failed")
        return {"labeled_windows": len(events), "overwritten": overwritten}

    @api.post("/inbox/{question_id}/skip")
    def skip(question_id: int) -> dict:
        repo.skip_question(question_id)
        return {"ok": True}

    # ── pattern discovery: cluster → name → labels ─────────────────────────
    @api.get("/clusters")
    def clusters(status: str | None = None, person: str | None = None) -> list:
        return repo.clusters(status=status, person_id=person)

    @api.get("/clusters/{cluster_id}/evidence")
    def cluster_evidence(cluster_id: int) -> dict:
        """Deterministic 'what is this' card: plain-English signature, when/where
        it happens, weekday cadence, what sits before/after it, and which named
        activity it resembles. Pure code — works with no AI key."""
        card = repo.get_cluster(cluster_id)
        if card is None:
            raise HTTPException(404, "no such pattern")
        from ..domain.discovery.evidence import build_evidence
        return build_evidence(card, repo, deps.get("tsdb"))

    @api.post("/discovery/run")
    async def discovery_run(body: dict | None = None) -> dict:
        tsdb = deps.get("tsdb")
        if tsdb is None:
            raise HTTPException(409, "Connect InfluxDB first")
        import asyncio

        from ..domain.discovery.clustering import run_discovery
        days = int((body or {}).get("days", 30))
        cards = await asyncio.to_thread(run_discovery, tsdb, repo, days)
        # optional: ask the LLM for tap-to-accept name candidates per pattern,
        # fed the same deterministic evidence card the UI shows
        if repo.get_connection("llm"):
            from ..adapters.openrouter_llm import OpenRouterAdvisor
            from ..domain.discovery.evidence import build_evidence
            adv = OpenRouterAdvisor(repo)
            acts = repo.activities()
            for c in cards:
                try:
                    ev = build_evidence(c, repo, tsdb)
                    from ..domain.labeling.dedupe import dedupe_suggestions
                    c.suggestions = dedupe_suggestions(
                        await adv.suggest_cluster_names(c, ev, acts), acts,
                        [p.name for p in repo.persons()])
                    c.suggested_slug = next(
                        (s["slug"] for s in c.suggestions if s.get("slug")), None)
                    if c.suggestions:
                        repo.save_cluster(c)
                except Exception:
                    pass
        return {"found": len(cards),
                "persons": sorted({c.person_id for c in cards})}

    @api.post("/clusters/{cluster_id}/suggest")
    async def suggest_cluster(cluster_id: int) -> dict:
        """(Re)generate LLM name suggestions for one pattern, on demand — lets a
        user ask for help on a specific card (e.g. discovery ran before a key
        was added). No-op without an LLM connection."""
        card = repo.get_cluster(cluster_id)
        if card is None:
            raise HTTPException(404, "no such pattern")
        if not repo.get_connection("llm"):
            return {"suggestions": [], "has_llm": False}
        from ..adapters.openrouter_llm import OpenRouterAdvisor
        from ..domain.discovery.evidence import build_evidence
        ev = build_evidence(card, repo, deps.get("tsdb"))
        from ..domain.labeling.dedupe import dedupe_suggestions
        acts = repo.activities()
        card.suggestions = dedupe_suggestions(
            await OpenRouterAdvisor(repo).suggest_cluster_names(card, ev, acts),
            acts, [p.name for p in repo.persons()])
        card.suggested_slug = next(
            (s["slug"] for s in card.suggestions if s.get("slug")), None)
        repo.save_cluster(card)
        return {"suggestions": card.suggestions, "has_llm": True}

    @api.post("/clusters/{cluster_id}/name")
    def name_cluster(cluster_id: int, body: dict) -> dict:
        """Name a pattern: pick an existing activity slug OR a new name.
        Emits provenance=discovered labels for every member window — the
        next training run learns from them (confirmed labels still outrank)."""
        tsdb = deps.get("tsdb")
        card = repo.get_cluster(cluster_id)
        if card is None:
            raise HTTPException(404, "no such pattern")
        if tsdb is None:
            raise HTTPException(409, "Connect InfluxDB first")
        slug = (body.get("activity_slug") or "").strip()
        merged_into = None
        if not slug and body.get("name"):
            import re as _re
            name = str(body["name"]).strip()
            # Guard against duplicating an existing activity (esp. the reserved
            # coarse states): "Alex out of the house" must fold into `away`, never
            # mint a synonym. Deterministic, so it holds even when the AI slips.
            from ..domain.labeling.dedupe import canonical_activity
            existing = repo.activities()
            dup = canonical_activity(name, existing, [p.name for p in repo.persons()])
            if dup:
                slug, merged_into = dup, dup
            else:
                slug = _re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
                if not slug:
                    raise HTTPException(400, "name needed")
                if slug not in {a.slug for a in existing}:
                    repo.save_activity(Activity(slug=slug, name=name))
        if not slug:
            raise HTTPException(400, "activity_slug or name required")

        from ..domain.schemas import LabelEvent, Provenance
        for ts in card.example_windows:
            tsdb.write_label(LabelEvent(
                person_id=card.person_id, window_ts=ts, label=slug,
                provenance=Provenance.DISCOVERED, source=f"cluster:{card.id}"))
        card.status, card.named_activity_slug = "named", slug
        repo.save_cluster(card)
        # draft a rule from the signature (disabled until you switch it on in
        # Activities — auto-enabling a crude threshold rule could poison labels)
        from ..domain.labeling.rules import draft_rule_from_signature
        rule = draft_rule_from_signature(card.signature, slug)
        rule.person_id = card.person_id or None
        rule = repo.save_rule(rule)
        return {"ok": True, "activity": slug, "merged_into": merged_into,
                "labeled_windows": len(card.example_windows),
                "drafted_rule_id": rule.id}

    @api.post("/clusters/{cluster_id}/marker")
    def cluster_marker(cluster_id: int, body: dict) -> dict:
        """Classify a discovered pattern as a TRANSITION MARKER, not an activity:
        it marks moving from one state to another (asleep → home). No discovered
        labels are emitted — the marker is bound to the cluster's dominant signal
        and feeds the predictor's transition prior instead of the softmax."""
        card = repo.get_cluster(cluster_id)
        if card is None:
            raise HTTPException(404, "no such pattern")
        to_state = (body.get("to_state") or "").strip()
        if not to_state:
            raise HTTPException(400, "to_state required")
        if not card.signature:
            raise HTTPException(400, "this pattern has no signal to bind a marker to")
        import re as _re

        from ..domain.markers import (Marker, binding_from_feature, load_markers,
                                      save_markers)
        name = (body.get("name") or "transition").strip()
        slug = _re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or f"marker_{cluster_id}"
        binding = binding_from_feature(card.signature[0][0])
        m = Marker(slug=slug, name=name, to_state=to_state,
                   from_state=(body.get("from_state") or None), binding_name=binding,
                   person_id=card.person_id or None, source="discovery", cluster_id=card.id)
        save_markers(repo, [x for x in load_markers(repo) if x.slug != slug] + [m])
        card.status, card.named_activity_slug = "named", None
        repo.save_cluster(card)
        from ..domain.events import record_event
        record_event(repo, "marker_created",
                     f"Learned a transition: {name}",
                     f"marks {m.from_state or 'any'} → {to_state} (from {binding})")
        return {"ok": True, "marker": m.model_dump(mode="json"), "binding": binding}

    @api.post("/clusters/{cluster_id}/merge")
    def merge_cluster(cluster_id: int, body: dict) -> dict:
        """This pattern is the same as that one — fold it in."""
        from ..domain.discovery.clustering import merge_clusters
        source = repo.get_cluster(cluster_id)
        target = repo.get_cluster(int(body.get("into", 0)))
        if source is None or target is None:
            raise HTTPException(404, "no such pattern")
        if source.id == target.id:
            raise HTTPException(400, "cannot merge a pattern into itself")
        source, target = merge_clusters(source, target)
        repo.save_cluster(source)
        repo.save_cluster(target)
        return {"ok": True, "into": target.id, "n_windows": target.n_windows}

    @api.post("/clusters/{cluster_id}/dismiss")
    def dismiss_cluster(cluster_id: int) -> dict:
        card = repo.get_cluster(cluster_id)
        if card is None:
            raise HTTPException(404, "no such pattern")
        card.status = "dismissed"
        repo.save_cluster(card)
        return {"ok": True}

    # ── api tokens (for the HA integration) ────────────────────────────────
    @api.post("/tokens")
    def create_token(body: dict | None = None) -> dict:
        name = (body or {}).get("name") or "Home Assistant"
        return {"token": repo.create_api_token(name), "note": "shown once"}

    @api.get("/tokens")
    def list_tokens() -> list[dict]:
        return repo.api_tokens()

    @api.delete("/tokens/{token_id}")
    def revoke_token(token_id: int) -> dict:
        repo.revoke_api_token(token_id)
        return {"ok": True}

    def _moment(q):
        from ..domain.labeling.board import moment_of
        return moment_of(repo, q)

    async def _questions_changed(person_id: str) -> None:
        """Show the new list on HA right away, not at the next tick."""
        publish = getattr(deps.get("notifier"), "publish_questions", None)
        if publish is not None:
            try:
                await publish(person_id)
            except Exception:
                log.exception("publishing open questions failed")

    # ── feedback: notification action taps, forwarded by the HA integration ─
    @api.post("/feedback/action")
    async def _feedback_action(body: dict) -> dict:
        out = await feedback_action(body)
        q = _question_of(body)
        if q is not None:
            await _questions_changed(q.person_id)
        return out

    def _question_of(body: dict):
        parts = str(body.get("action", "")).split("_", 2)
        return repo.get_question(int(parts[1])) \
            if len(parts) == 3 and parts[1].isdigit() else None

    async def feedback_action(body: dict, push: bool = True) -> dict:
        """body: {"action": "HEARTH_<qid>_<idx|activity|more|skip>", "device": "..."}
        — sent by the Hearth integration's event-bus listener. No automations
        involved.

        A numeric idx or an activity's slug is a concrete answer (records the
        label). "skip" closes the question without one. The "more" token
        is the No/Other escape: it supersedes this question and pushes a FOLLOW-UP
        notification with the next batch of options, repeating until one is picked."""
        action = str(body.get("action", ""))
        # ── new-device offer: "HEARTH_DEV_<device_id>_yes|no" — the notification's
        # Yes/No buttons decide without opening Hearth (same core as the UI path).
        if action.startswith("HEARTH_DEV_"):
            rest = action[len("HEARTH_DEV_"):]
            nid, _, verdict = rest.rpartition("_")
            if not nid or verdict not in ("yes", "no"):
                raise HTTPException(400, "malformed device action")
            return await _decide_node(nid, "integrate" if verdict == "yes" else "skip")
        parts = action.split("_", 2)            # a slug may hold underscores itself
        if len(parts) != 3 or parts[0] != "HEARTH":
            raise HTTPException(400, "not a hearth action")
        try:
            qid = int(parts[1])
        except ValueError:
            raise HTTPException(400, "malformed action id")
        q = repo.get_question(qid)
        if q is None:
            raise HTTPException(404, "unknown question")
        # The dashboard names an activity (or the person's own words): that is a
        # deliberate choice, so it may also correct an answer. A button on an old
        # notification only has a number and may not.
        from ..domain.labeling.own_words import PREFIX, activity_for
        if parts[2].startswith(PREFIX):
            parts[2] = activity_for(repo, parts[2][len(PREFIX):]) or ""
        named = parts[2] in {a.slug for a in repo.activities()}
        if named and q.status == "answered":
            if q.answer == parts[2]:
                return {"ok": True, "note": "already answered"}
        # "expired" only means it left the inbox. The notification can still be on
        # the phone and says which moment it is about: a late answer is an answer.
        elif q.status not in ("open", "expired") and not (
                named and not repo.has_followup(qid)):
            return {"ok": True, "note": "already answered"}

        # ── escape: "No" / "Other" → send the next batch as a follow-up ──────
        if parts[2] == "more":
            from ..domain.labeling.phrasing import next_batch
            from ..domain.schemas import Question
            activities = repo.activities()
            probs = q.probabilities or {q.predicted: q.confidence}
            from ..domain.labeling.active import load_asking_policy
            batch, _has_more = next_batch(probs, activities, q.asked,
                                          load_asking_policy(repo).max_buttons)
            repo.supersede_question(qid)
            if not batch:
                return {"ok": True, "note": "no further options"}
            child = repo.save_question(Question(
                person_id=q.person_id, window_ts=q.window_ts, predicted=q.predicted,
                confidence=q.confidence, probabilities=probs, alternatives=batch,
                asked=list(q.asked) + batch, parent_id=qid, channel=q.channel,
                ask_reason=q.ask_reason))  # follow-up keeps the parent's gold status
            child.created_at = _moment(q)      # the message names this moment
            notifier = deps.get("notifier")
            person = next((p for p in repo.persons() if p.id == q.person_id), None)
            if push and notifier is not None and person is not None:
                try:
                    await notifier.ask(child, person)
                except Exception:
                    log.exception("follow-up notification failed (stays in inbox)")
            return {"ok": True, "followup": child.id, "options": batch}

        from ..domain.labeling.board import SKIP
        if parts[2] == SKIP:
            repo.supersede_question(qid)
            return {"ok": True, "note": "skipped"}

        # ── concrete answer ─────────────────────────────────────────────────
        if parts[2].isdigit():
            idx = int(parts[2])
            if idx >= len(q.alternatives):
                raise HTTPException(400, "option index out of range")
            answer_slug = q.alternatives[idx]
        elif named:
            answer_slug = parts[2]
        else:
            raise HTTPException(400, "unknown answer")
        repo.answer_question(qid, answer_slug)
        tsdb = deps.get("tsdb")
        if tsdb is not None:
            from ..domain.schemas import LabelEvent, Provenance
            tsdb.write_label(LabelEvent(person_id=q.person_id, window_ts=q.window_ts,
                                        label=answer_slug, provenance=Provenance.CONFIRMED,
                                        source="notification", at=_moment(q),
                                        gold=q.ask_reason == "explore"))
        return {"ok": True, "answer": answer_slug}

    # ── answer page: what a tap on a question opens (no login, one question) ─
    def _answerable(qid: int, key: str):
        from ..security import verify_answer_key
        q = repo.get_question(qid) if verify_answer_key(qid, key) else None
        if q is None:
            raise HTTPException(404, "unknown question")
        return q

    @api.get("/answer/{qid}/{key}")
    def answer_page(qid: int, key: str):
        from ..domain.labeling.phrasing import (button_titles, clock,
                                                is_home_question, option_universe)
        from .answer_page import render
        q = _answerable(qid, key)
        activities = repo.activities()
        if q.status not in ("open", "expired"):
            return render("Thanks, that's noted.", [])
        titles = button_titles(q.alternatives, activities,
                               home_question=is_home_question(q.asked, q.alternatives))
        buttons = [(str(i), t) for i, t in enumerate(titles)]
        probs = q.probabilities or {q.predicted: q.confidence}
        if [s for s in option_universe(probs, activities) if s not in set(q.asked)]:
            buttons.append(("more", "Something else"))
        at = clock(_moment(q), repo.get_setting("timezone", "UTC") or "UTC")
        return render(f"What were you doing at {at}?", buttons, f"/api/answer/{qid}/{key}")

    @api.post("/answer/{qid}/{key}/{choice}")
    async def answer_page_choice(qid: int, key: str, choice: str):
        from fastapi.responses import RedirectResponse

        from ..security import answer_key
        _answerable(qid, key)
        out = await feedback_action({"action": f"HEARTH_{qid}_{choice}"}, push=False)
        nxt = out.get("followup") or qid
        return RedirectResponse(f"/api/answer/{nxt}/{answer_key(nxt)}", status_code=303)

    # ── journey (cold-start dashboard) ─────────────────────────────────────
    @api.get("/journey")
    def journey() -> dict:
        from datetime import datetime, timezone
        tsdb = deps.get("tsdb")
        first = tsdb.first_raw_time() if tsdb else None
        days = ((datetime.now(timezone.utc) - first).total_seconds() / 86400) if first else 0.0
        return {
            "recording_since": first.isoformat() if first else None,
            "days": round(days, 1),
            "events_24h": tsdb.count_raw_events(24) if tsdb else 0,
            "sensors_bound": len([b for b in repo.bindings() if b.enabled]),
            "seed": repo.get_setting("seed.status"),
            "fasttrack": repo.get_setting("fasttrack.status"),
            "milestones": {
                "recording": bool(repo.get_setting("milestone.recording_started")),
                "patterns": bool(repo.get_setting("milestone.patterns_found")),
                "model": bool(repo.get_setting("milestone.model_live")),
            },
        }

    # ── drift (feature/regime-change monitor, audit F5) ───────────────────
    @api.get("/drift")
    def drift(person: str | None = None) -> dict:
        """Latest per-person drift report (computed daily by the scheduler).
        {person_id: {psi, drifted, max_psi, trend, ...}}."""
        people = [person] if person else [p.id for p in repo.persons()]
        return {pid: repo.get_setting(f"drift.{pid}") for pid in people
                if repo.get_setting(f"drift.{pid}")}

    @api.post("/drift/run")
    def drift_run() -> dict:
        """Recompute drift now (don't wait for the daily job)."""
        tsdb = deps.get("tsdb")
        if tsdb is None:
            raise HTTPException(503, "no time-series store")
        from ..domain.training.drift import run_drift_check
        return {"reports": run_drift_check(tsdb, repo, deps.get("models"))}

    @api.post("/predict/probe")
    def predict_probe(body: dict) -> dict:
        """What-If probe (UX8): score an (optionally edited) feature row through
        the live model. body: {person_id, window_ts?, overrides?:{feat:value}}."""
        tsdb = deps.get("tsdb")
        store = deps.get("models")
        if tsdb is None or store is None:
            raise HTTPException(503, "model store unavailable")
        pid = body.get("person_id")
        if not pid:
            raise HTTPException(400, "missing 'person_id'")
        from ..domain.inference.whatif import probe_window
        return probe_window(pid, tsdb, repo, store,
                            body.get("window_ts"), body.get("overrides") or {})

    @api.get("/drift/auto-retrain")
    def drift_auto_retrain_get() -> dict:
        return {"enabled": bool(repo.get_setting("drift.auto_retrain", False))}

    @api.post("/drift/auto-retrain")
    def drift_auto_retrain_set(body: dict) -> dict:
        """Opt in to an automatic retrain when severe drift is detected (F5)."""
        enabled = bool(body.get("enabled"))
        repo.set_setting("drift.auto_retrain", enabled)
        return {"enabled": enabled}

    # ── inbox (dashboard "needs you" preview + Inbox page) ────────────────
    @api.get("/inbox")
    def inbox(person: str | None = None) -> list:
        return [{**q.model_dump(mode="json"), "moment": _moment(q).isoformat()}
                for q in repo.open_questions(person)]

    @api.post("/inbox/{question_id}/answer")
    def answer(question_id: int, body: dict) -> dict:
        ans = body.get("answer")
        if not ans:
            raise HTTPException(400, "missing 'answer'")
        # a label nobody defined would teach the model an activity that isn't there
        if ans not in {a.slug for a in repo.activities()}:
            raise HTTPException(400, "unknown activity")
        q = repo.answer_question(question_id, ans)
        if q is None:
            raise HTTPException(404, "unknown question")
        tsdb = deps.get("tsdb")
        if tsdb is not None:
            from ..domain.schemas import LabelEvent, Provenance
            tsdb.write_label(LabelEvent(person_id=q.person_id, window_ts=q.window_ts,
                                        label=ans, provenance=Provenance.CONFIRMED,
                                        source="inbox", at=_moment(q), gold=q.ask_reason == "explore"))
        return {"ok": True}

    # ── in-app updates (host updater writes status; we write the trigger) ──
    @api.get("/system/update")
    def update_status() -> dict:
        import json as _json
        import os
        from pathlib import Path
        shared = Path(os.getenv("HEARTH_SHARED_DIR", "/shared"))
        out = {"build": os.getenv("HEARTH_BUILD_SHA", "dev"),
               "updater": False, "behind": 0}
        status_file = shared / "update_status.json"
        if status_file.is_file():
            try:
                out.update(_json.loads(status_file.read_text()))
                out["updater"] = True
            except Exception:
                pass
        out["pending"] = (shared / "update_requested").is_file()
        return out

    @api.post("/system/update")
    def request_update() -> dict:
        import os
        from pathlib import Path
        shared = Path(os.getenv("HEARTH_SHARED_DIR", "/shared"))
        if not (shared / "update_status.json").is_file():
            raise HTTPException(409, "Host updater not installed — run "
                                     "bash install.sh once on the host")
        (shared / "update_requested").touch()
        return {"ok": True, "note": "the host updater picks this up within a "
                                    "minute; Hearth rebuilds and restarts"}

    @api.post("/system/whats-new/seen")
    def whats_new_seen() -> dict:
        """Acknowledge the 'what's new' the buddy showed after an update —
        marks this build seen so it stops announcing."""
        from ..domain.whatsnew import mark_seen
        mark_seen(repo)
        return {"ok": True}

    @api.post("/system/restart")
    def restart_app() -> dict:
        """Restart the container so newly-saved connections (HA / InfluxDB) take
        effect — those are wired at startup. Relies on the compose restart
        policy (unless-stopped): we exit, Docker brings us straight back."""
        import os
        import threading
        threading.Timer(0.6, lambda: os._exit(0)).start()
        return {"ok": True, "note": "restarting — back in a few seconds"}

    @api.post("/system/reset")
    def factory_reset(body: dict, response: Response) -> dict:
        """Wipe configuration so the app re-enters first-run setup. With
        wipe_data=true, also erase all recorded sensor history, features and
        models. Destructive and irreversible — the UI gates it behind a typed
        confirmation."""
        wipe_data = bool(body.get("wipe_data"))
        if wipe_data:
            tsdb = deps.get("tsdb")
            if tsdb is not None and hasattr(tsdb, "wipe_all"):
                try:
                    tsdb.wipe_all()
                except Exception:
                    log.exception("reset: time-series wipe failed")
            import shutil
            mdir = getattr(deps.get("models"), "models_dir", None)
            if mdir is not None:
                shutil.rmtree(mdir, ignore_errors=True)
        uploads = deps.get("uploads_dir")
        if uploads is not None:
            for f in uploads.glob("*"):
                try:
                    f.unlink()
                except Exception:
                    pass
        repo.factory_reset()                          # clears users → needs_setup
        response.delete_cookie("hearth_session")       # current session is gone
        return {"ok": True, "wiped_data": wipe_data}

    # ── system ─────────────────────────────────────────────────────────────
    # ── model settings (small allowlist; values validated) ────────────────
    _SETTING_CHOICES = {"time_granularity": {"coarse", "full", "none"}}

    @api.get("/settings/model")
    def get_model_settings() -> dict:
        return {"time_granularity": repo.get_setting("time_granularity", "coarse")}

    @api.post("/settings/model")
    def set_model_settings(body: dict) -> dict:
        for key, choices in _SETTING_CHOICES.items():
            if key in body:
                if body[key] not in choices:
                    raise HTTPException(400, f"{key} must be one of {sorted(choices)}")
                repo.set_setting(key, body[key])
        return {"ok": True, "note": "takes effect on the next training run "
                                    "(feature schema changed — retrain to apply)"}

    # ── raw-signal retention (features + ml are kept forever) ─────────────
    @api.get("/settings/retention")
    def get_retention() -> dict:
        from ..adapters.influx_store import DEFAULT_RAW_RETENTION_DAYS
        days = repo.get_setting("retention.days", DEFAULT_RAW_RETENTION_DAYS)
        if not isinstance(days, int):
            days = DEFAULT_RAW_RETENTION_DAYS
        return {"days": days, "default": DEFAULT_RAW_RETENTION_DAYS}

    @api.post("/settings/retention")
    def set_retention_ep(body: dict) -> dict:
        """Set how long RAW signal is kept. Features (the model corpus) and
        predictions/labels are ALWAYS kept forever — this knob bounds raw only,
        since raw is just the source features are built from and the look-back
        for the live views. days=0 keeps raw forever too; otherwise 1..3650
        (10y). Applied to the live InfluxDB buckets at once, else on restart."""
        raw = body.get("days")
        try:
            days = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "days must be an integer (0 = keep forever)")
        if days != 0 and not (1 <= days <= 3650):
            raise HTTPException(400, "days must be 0 (forever) or between 1 and 3650")
        repo.set_setting("retention.days", days)
        tsdb = deps.get("tsdb")
        applied = False
        if tsdb is not None and hasattr(tsdb, "set_retention"):
            try:
                tsdb.set_retention(days)
                applied = True
            except Exception:
                log.exception("retention update failed")
        return {"ok": True, "days": days, "applied": applied,
                "note": None if applied else
                        "saved — applies when InfluxDB is connected (restart to apply now)"}

    # ── outbound email (SMTP relay — newsletter + auth recovery) ──────────
    @api.get("/settings/email")
    def get_email() -> dict:
        """Current SMTP config, password masked. Never returns the secret."""
        from ..security import mask
        conn = repo.get_connection("smtp")
        if not conn:
            return {"configured": False, "host": "", "port": 587, "username": "",
                    "from": "", "from_name": "Hearth", "tls": "starttls"}
        o = conn.get("options") or {}
        return {"configured": True, "host": conn["url"], "port": int(o.get("port", 587)),
                "username": o.get("username", ""), "from": o.get("from", ""),
                "from_name": o.get("from_name", "Hearth"), "tls": o.get("tls", "starttls"),
                "password": mask(conn.get("token", ""))}

    @api.post("/settings/email")
    def set_email(body: dict) -> dict:
        """Save SMTP relay creds (password encrypted at rest). Leave password
        blank to keep the existing one. host/username/from required when setting up."""
        host = (body.get("host") or "").strip()
        if not host:
            raise HTTPException(400, "host is required (e.g. smtp.gmail.com)")
        existing = repo.get_connection("smtp")
        password = body.get("password") or (existing.get("token") if existing else "")
        if not password:
            raise HTTPException(400, "password (app-password) is required")
        tls = body.get("tls", "starttls")
        if tls not in ("starttls", "ssl", "none"):
            raise HTTPException(400, "tls must be starttls, ssl or none")
        username = (body.get("username") or "").strip()
        options = {"port": int(body.get("port", 587)), "username": username,
                   "from": (body.get("from") or username).strip(),
                   "from_name": (body.get("from_name") or "Hearth").strip(), "tls": tls}
        repo.set_connection("smtp", host, password, options)
        return {"ok": True}

    @api.post("/settings/email/test")
    def test_email(body: dict) -> dict:
        """Send a test message to prove the relay works before relying on it."""
        sender = deps.get("email")
        if sender is None or not sender.configured():
            raise HTTPException(409, "Configure SMTP first")
        to = (body.get("to") or "").strip()
        from ..security import valid_email
        if not to or not valid_email(to):
            raise HTTPException(400, "a valid 'to' address is required")
        ok = sender.send(to, "Hearth test email",
                         "<p>Your Hearth email relay works. 🕯️</p>",
                         "Your Hearth email relay works.")
        if not ok:
            raise HTTPException(502, "Send failed — check host/port/credentials and logs")
        return {"ok": True}

    # ── weekly habits newsletter (detail tier + preview + send-now) ───────
    @api.get("/settings/newsletter")
    def get_newsletter() -> dict:
        from ..domain.behaviour.newsletter import DETAIL_LEVELS
        from ..domain.behaviour.newsletter_service import current_detail
        recipients = [{"id": p.id, "name": p.name} for p in repo.persons()
                      if getattr(p, "enabled", True) and getattr(p, "newsletter", False)
                      and getattr(p, "email", None)]
        return {"detail": current_detail(repo), "levels": list(DETAIL_LEVELS),
                "email_ready": bool(deps.get("email") and deps["email"].configured()),
                "recipients": recipients}

    @api.post("/settings/newsletter")
    def set_newsletter(body: dict) -> dict:
        from ..domain.behaviour.newsletter import DETAIL_LEVELS
        detail = body.get("detail")
        if detail not in DETAIL_LEVELS:
            raise HTTPException(400, f"detail must be one of {DETAIL_LEVELS}")
        repo.set_setting("newsletter.detail", detail)
        return {"ok": True, "detail": detail}

    @api.get("/newsletter/preview")
    def preview_newsletter(person: str | None = None, detail: str | None = None) -> Response:
        """Rendered HTML for the Settings live preview. No LLM intro (fast +
        deterministic); the real weekly send adds the AI recap."""
        from ..domain.behaviour.newsletter_service import build_for_person, current_detail
        people = repo.persons()
        p = next((x for x in people if x.id == person), None) or (people[0] if people else None)
        if p is None:
            return Response(content="<p style='font:14px sans-serif;padding:20px'>No household members yet.</p>",
                            media_type="text/html")
        _, html, _ = build_for_person(repo, deps.get("tsdb"), p, detail or current_detail(repo))
        return Response(content=html, media_type="text/html")

    @api.post("/newsletter/send")
    async def send_newsletter(body: dict) -> dict:
        """Send now. {person:<id>} sends to that member (test/manual); omit to
        run the full weekly send to all opted-in members."""
        from ..domain.behaviour.newsletter_service import (build_async,
                                                           current_detail, send_weekly)
        sender = deps.get("email")
        if sender is None or not sender.configured():
            raise HTTPException(409, "Configure SMTP first")
        pid = body.get("person")
        if not pid:
            return await send_weekly(deps)
        p = next((x for x in repo.persons() if x.id == pid), None)
        if p is None:
            raise HTTPException(404, "Unknown member")
        if not getattr(p, "email", None):
            raise HTTPException(400, "That member has no email address")
        subject, html, text = await build_async(repo, deps.get("tsdb"), p,
                                                current_detail(repo), with_llm=True)
        import asyncio
        ok = await asyncio.to_thread(sender.send, p.email, subject, html, text)
        if not ok:
            raise HTTPException(502, "Send failed — check logs")
        return {"ok": True, "sent_to": p.email}

    @api.get("/system/status")
    def status() -> dict:
        return {"bindings": len(repo.bindings()),
                "persons": len(repo.persons()),
                "tsdb": deps.get("tsdb") is not None,
                "ha": deps.get("events") is not None}

    return api
