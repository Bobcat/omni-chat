"""Serve one fixed document on a separate local site. Never receive the preview content here."""

from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Host, Route, Router

from app.api.access import is_direct_local_request
from app.config import LOOPBACK_PORT

HOST = "preview.localhost"
PORT = "" if LOOPBACK_PORT == 80 else f":{LOOPBACK_PORT}"
ORIGIN = f"http://{HOST}{PORT}"
OWNER = f"http://127.0.0.1{PORT}"


def enabled(request: Request) -> bool:
    return getattr(request.app.state, "html_preview", False) and getattr(request.app.state, "sandbox_pool", None) is not None


async def wrapper(request: Request) -> Response:
    if (not enabled(request) or not is_direct_local_request(request, hostname=HOST)
            or request.headers.getlist("sec-fetch-dest") != ["iframe"] or request.url.query):
        return Response(status_code=404)
    return HTMLResponse(PAGE, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            f"frame-ancestors {OWNER}; default-src 'none'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; "
            "frame-src 'none'; connect-src 'none'; object-src 'none'; worker-src 'none'"
        ),
        # Chromium 158 needs a group name to notify ReportingObserver. No upload endpoint.
        "Connection-Allowlist": "();report-to=omnichat-preview",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-DNS-Prefetch-Control": "off",
        "Permissions-Policy": (
            "camera=(), microphone=(), geolocation=(), display-capture=(), usb=(), serial=(), "
            "bluetooth=(), payment=(), fullscreen=(), clipboard-read=(), clipboard-write=()"
        ),
    })


PAGE = Path(__file__).with_suffix(".html").read_text(encoding="utf-8").replace("{{OWNER}}", OWNER)
site = Host(HOST, Router([Route("/", wrapper)], redirect_slashes=False))
