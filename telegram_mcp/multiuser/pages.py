"""HTML pages: one shared style, no external files, strict CSP."""

from __future__ import annotations

import base64
import html
import json
import re
import secrets
from pathlib import Path
from urllib.parse import quote, urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

_WEB = Path(__file__).parent / "web"
_PARTS = {
    f.stem.upper(): f.read_text("utf-8") for f in _WEB.iterdir() if f.suffix in (".css", ".svg")
}
_PAGES = {f.name: f.read_text("utf-8") for f in _WEB.glob("*.html")}
_ICONS = {
    "/favicon.ico": ((_WEB / "favicon.ico").read_bytes(), "image/x-icon"),
    "/icon.png": ((_WEB / "icon.png").read_bytes(), "image/png"),
}
ICON_PATHS = tuple(_ICONS)

# Pages are written in English with [[marked]] texts; the other languages map those texts.
LANGUAGES = {"en": "English", "uk": "Українська"}
_TEXTS = {"uk": json.loads((_WEB / "uk.json").read_text("utf-8"))}

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def language(request: Request) -> str:
    """What the visitor picked, else the first language of the browser that we have."""
    for picked in (request.query_params.get("lang"), request.cookies.get("lang")):
        if picked in LANGUAGES:
            return picked
    for item in request.headers.get("accept-language", "").split(","):
        code = item.split(";")[0].strip()[:2].lower()
        if code in LANGUAGES:
            return code
    return "en"


def translate(text: str, lang: str) -> str:
    texts = _TEXTS.get(lang, {})
    if text in texts:
        return texts[text]
    number = re.search(r"\d+", text)
    pattern = number and texts.get(text.replace(number[0], "{n}", 1))
    return pattern.replace("{n}", number[0]) if pattern else text


def _switch(lang: str) -> str:
    links = ""
    for code, name in LANGUAGES.items():
        current = ' aria-current="true"' if code == lang else ""
        links += f'<a href="?lang={code}" lang="{code}"{current}>{name}</a>'
    return f'<nav class="langs">{links}</nav>'


def render(request: Request, name: str, status: int = 200, **values: str) -> HTMLResponse:
    lang = language(request)
    nonce = secrets.token_urlsafe(16)
    values |= {"NONCE": nonce, "LANG": lang}
    parts = _PARTS | {"LANGS": _switch(lang)}

    def fill(match: re.Match) -> str:
        key = match[1]
        return parts[key] if key in parts else html.escape(values[key], quote=True)

    csp = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'none'"
    )
    body = re.sub(r"\[\[(.+?)\]\]", lambda m: translate(m[1], lang), _PAGES[name])
    body = re.sub(r"{{(\w+)}}", fill, body)
    response = HTMLResponse(body, status, headers=HEADERS | {"Content-Security-Policy": csp})
    if request.query_params.get("lang") == lang:
        response.set_cookie("lang", lang, max_age=31536000, samesite="lax", httponly=True)
    return response


def notice(request: Request, text: str, status: int) -> HTMLResponse:
    text = translate(text, language(request))
    return render(request, "connect.html", status, NOTICE=text, CLIENT="", HOST="")


def home(request: Request, mcp_url: str) -> HTMLResponse:
    return render(request, "home.html", URL=mcp_url, **install_links(mcp_url))


async def icon(request: Request) -> Response:
    body, kind = _ICONS[request.url.path]
    return Response(body, media_type=kind, headers={"Cache-Control": "public, max-age=86400"})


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
        "CLAUDE_LINK": "https://claude.ai/customize/connectors?" + urlencode(claude),
        "CURSOR_LINK": "cursor://anysphere.cursor-deeplink/mcp/install?"
        + urlencode({"name": "telegram", "config": cursor}),
        "VSCODE_LINK": "https://vscode.dev/redirect?"
        + urlencode({"url": "vscode:mcp/install?" + quote(vscode, safe="")}),
    }
