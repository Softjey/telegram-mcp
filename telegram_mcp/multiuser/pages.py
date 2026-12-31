"""HTML pages: one shared style, no external files, strict CSP."""

from __future__ import annotations

import base64
import html
import json
import re
import secrets
from pathlib import Path
from urllib.parse import quote, urlencode

from starlette.responses import HTMLResponse

_WEB = Path(__file__).parent / "web"
_PARTS = {
    name: (_WEB / file).read_text("utf-8")
    for name, file in (("STYLE", "style.css"), ("WALL", "wall.svg"))
}
_PAGES = {name: (_WEB / name).read_text("utf-8") for name in ("home.html", "connect.html")}

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def render(name: str, status: int = 200, **values: str) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    values["NONCE"] = nonce

    def fill(match: re.Match) -> str:
        key = match[1]
        return _PARTS[key] if key in _PARTS else html.escape(values[key], quote=True)

    csp = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    body = re.sub(r"{{(\w+)}}", fill, _PAGES[name])
    return HTMLResponse(body, status, headers=HEADERS | {"Content-Security-Policy": csp})


def notice(text: str, status: int) -> HTMLResponse:
    return render("connect.html", status, NOTICE=text, CLIENT="", HOST="")


def home(mcp_url: str) -> HTMLResponse:
    return render("home.html", URL=mcp_url, **install_links(mcp_url))


def install_links(mcp_url: str) -> dict[str, str]:
    """Each opens the app's own dialog with this server filled in; the user confirms."""
    claude = {
        "modal": "add-custom-connector",
        "connectorName": "Telegram",
        "connectorUrl": mcp_url,
    }
    cursor = base64.b64encode(json.dumps({"url": mcp_url}, ensure_ascii=False).encode()).decode()
    vscode = json.dumps({"name": "telegram", "type": "http", "url": mcp_url}, ensure_ascii=False)
    return {
        "CLAUDE": "https://claude.ai/customize/connectors?" + urlencode(claude),
        "CURSOR": "cursor://anysphere.cursor-deeplink/mcp/install?"
        + urlencode({"name": "telegram", "config": cursor}),
        "VSCODE": "https://vscode.dev/redirect?"
        + urlencode({"url": "vscode:mcp/install?" + quote(vscode, safe="")}),
    }
