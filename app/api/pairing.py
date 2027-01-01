"""Pair a browser on the configured HTTPS site from the direct local listener."""

import secrets
from time import monotonic

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.api.access import PAIR_COOKIE, is_direct_local_request, public_request, require_same_origin

router = APIRouter(include_in_schema=False)
SESSION_SECONDS = 30 * 24 * 3600
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; font-src 'self'; "
                               "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
}


class Pairing:
    """One outstanding code. The single OmniChat process owns all sessions."""

    def __init__(self):
        self.code = ""
        self.expires = 0.0
        self.attempts = 0
        self.sessions: dict[str, float] = {}

    def issue(self) -> str:
        self.code = f"{secrets.randbelow(10**12):012d}"
        self.expires = monotonic() + 300
        self.attempts = 5
        return self.code

    def redeem(self, code: bytes) -> str | None:
        if not self.attempts or monotonic() >= self.expires:
            return None
        self.attempts -= 1
        if not secrets.compare_digest(code, self.code.encode()):
            return None
        self.attempts = 0
        self.code = ""
        token = secrets.token_urlsafe(32)
        now = monotonic()
        self.sessions = {key: end for key, end in self.sessions.items() if end > now}
        self.sessions[token] = now + SESSION_SECONDS
        return token

    def valid(self, token: str | None) -> bool:
        return bool(token and self.sessions.get(token, 0) > monotonic())


def _pairing(request: Request) -> Pairing:
    pairing = getattr(request.app.state, "pairing", None)
    if not pairing or request.url.query or not (is_direct_local_request(request) or public_request(request)):
        raise HTTPException(404)
    return pairing


def _page(content: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html>
<html lang="en" data-theme="system"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pair browser · OmniChat</title>
<link rel="stylesheet" href="/assets/pair/app.css">
<link rel="stylesheet" href="/assets/pair/pair.css">
<main><div class="wordmark"><strong>Omni</strong> Chat</div>{content}</main></html>""",
                        status_code=status, headers=HEADERS)


def _local(request: Request, message: str = "") -> HTMLResponse:
    return _page(f"""<h1>Pair a browser</h1>
<p>Open <strong>{request.app.state.public_origin}/pair</strong> on your device.
Only pair a browser you trust. It can switch models, use paid models and fetch web pages.</p>
{message}
<form method="post" action="/pair"><button>Create new code</button></form>
<form method="post" action="/pair/revoke"><button class="secondary">Revoke all pairings</button></form>""")


def _enter(error: bool = False) -> HTMLResponse:
    warning = '<p role="alert">Invalid or expired code. Check the code or create a new one.</p>' if error else ""
    return _page(f"""<h1>Pair this browser</h1>
<p>Enter the 12 digits shown on your computer. This browser will be able to switch models and use paid services.</p>
{warning}
<form method="post" action="/pair"><label for="code">One-time code</label>
<input id="code" name="code" inputmode="numeric" autocomplete="one-time-code"
       required pattern="[0-9]{{12}}" maxlength="12">
<button>Pair browser</button></form>""", 403 if error else 200)


@router.get("/pair")
async def page(request: Request):
    pairing = _pairing(request)
    if is_direct_local_request(request):
        return _local(request)
    if pairing.valid(request.cookies.get(PAIR_COOKIE)):
        return _page("""<h1>This browser is paired</h1>
<p>Access lasts up to 30 days and ends when OmniChat restarts.</p>
<a href="/?dev">Open OmniChat</a>
<form method="post" action="/pair/revoke"><button class="secondary">Unpair this browser</button></form>""")
    return _enter()


@router.post("/pair")
async def pair(request: Request):
    require_same_origin(request)
    pairing = _pairing(request)
    if is_direct_local_request(request):
        code = pairing.issue()
        digits = f"{code[:4]}<span>{code[4:8]}</span>{code[8:]}"
        return _local(request, f"<output>{digits}</output><p>Valid once for 5 minutes.</p>")
    if request.headers.get("content-type", "").partition(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415)
    body = b""
    async for chunk in request.stream():
        if len(body) + len(chunk) > len(b"code=") + 12:
            raise HTTPException(413)
        body += chunk
    field, _, code = body.partition(b"=")
    token = pairing.redeem(code) if field == b"code" else None
    if not token:
        return _enter(error=True)
    pairing.sessions.pop(request.cookies.get(PAIR_COOKIE), None)
    response = RedirectResponse("/?dev", status_code=303, headers=HEADERS)
    response.set_cookie(PAIR_COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="strict")
    return response


@router.post("/pair/revoke")
async def revoke(request: Request):
    require_same_origin(request)
    pairing = _pairing(request)
    if is_direct_local_request(request):
        pairing.attempts = 0
        pairing.code = ""
        pairing.sessions.clear()
        return _local(request, "<p>All codes and pairings have been revoked.</p>")
    pairing.sessions.pop(request.cookies.get(PAIR_COOKIE), None)
    response = RedirectResponse("/", status_code=303, headers=HEADERS)
    response.delete_cookie(PAIR_COOKIE, secure=True, httponly=True, samesite="strict")
    return response
