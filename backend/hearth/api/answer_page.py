"""The page behind a tap on a question: the answers as big buttons, no app, no
login, no script. Opening it changes nothing; only pressing a button does."""
from __future__ import annotations

from html import escape

from fastapi.responses import HTMLResponse

_STYLE = """
:root{color-scheme:light dark;--bg:#f6f4f1;--card:#fff;--ink:#22201d}
@media(prefers-color-scheme:dark){:root{--bg:#191817;--card:#2a2826;--ink:#f1eeea}}
body{margin:0;min-height:100vh;display:grid;place-content:center;gap:12px;
background:var(--bg);color:var(--ink);font:18px/1.4 system-ui,sans-serif;padding:24px;
box-sizing:border-box}
h1{font-size:24px;margin:0 0 12px;text-align:center}
button{width:min(420px,calc(100vw - 48px));padding:18px;border:0;border-radius:16px;
background:var(--card);color:inherit;font:inherit;font-weight:600}
form{margin:0}"""


def render(heading: str, buttons: list[tuple[str, str]], base: str = "") -> HTMLResponse:
    forms = "".join(
        f'<form method="post" action="{escape(base)}/{escape(c)}">'
        f"<button>{escape(t)}</button></form>" for c, t in buttons)
    return HTMLResponse(
        "<!doctype html><html lang=en><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>Hearth</title><style>{_STYLE}</style>"
        f"<h1>{escape(heading)}</h1>{forms}</html>",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                 "Content-Security-Policy":
                     "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"})
