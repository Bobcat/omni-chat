"""Check request origins, listener profiles, guest cookies and chat ownership."""

from uuid import UUID

from fastapi import HTTPException, Request, Response
from starlette.requests import HTTPConnection

from app.chats.store import GUEST_AGE_S
from app.config import LOOPBACK_PORT

GUEST_COOKIE = "__Host-omnichat-guest"
PAIR_COOKIE = "__Host-omnichat-paired"


def same_origin(connection: HTTPConnection) -> bool:
    origins = connection.headers.getlist("origin")
    hosts = connection.headers.getlist("host")
    if len(origins) != 1 or len(hosts) != 1:
        return False
    public_origin = getattr(connection.app.state, "public_origin", None)
    if public_origin and hosts[0] == public_origin.removeprefix("https://"):
        # The tunnel terminates TLS. Match the configured origin instead of
        # letting a request header decide what the public scheme or host is.
        return origins[0] == public_origin
    server = connection.scope.get("server")
    if not server:
        return False
    scheme = {"ws": "http", "wss": "https"}.get(connection.url.scheme, connection.url.scheme)
    port = server[1]
    suffix = "" if (scheme, port) in {("http", 80), ("https", 443)} else f":{port}"
    return (hosts[0] in {f"{host}{suffix}" for host in ("127.0.0.1", "localhost", "[::1]")}
            and origins[0] == f"{scheme}://{hosts[0]}")


def require_same_origin(request: Request) -> None:
    if not same_origin(request):
        raise HTTPException(403, "Request origin does not match OmniChat.")
    if "x-temporary-key" in request.headers and not request.url.path.startswith("/api/temporary/"):
        raise HTTPException(403, "Temporary credentials cannot be used for regular chats.")


def on_loopback_listener(request: HTTPConnection) -> bool:
    return (tuple(request.scope.get("server") or ()) == ("127.0.0.1", LOOPBACK_PORT)
            and request.client is not None and request.client.host == "127.0.0.1")


def is_direct_local_request(request: HTTPConnection, *, hostname: str = "127.0.0.1") -> bool:
    scheme = "ws" if request.scope["type"] == "websocket" else "http"
    host = hostname if LOOPBACK_PORT == 80 else f"{hostname}:{LOOPBACK_PORT}"
    return (on_loopback_listener(request)
            and request.url.scheme == scheme and request.headers.getlist("host") == [host]
            and not any(key in {"forwarded", "via", "x-real-ip"} or key.startswith(("x-forwarded-", "cf-"))
                        for key in request.headers))


def public_request(request: HTTPConnection) -> bool:
    origin = getattr(request.app.state, "public_origin", None)
    return bool(origin and on_loopback_listener(request)
                and request.headers.getlist("host") == [origin.removeprefix("https://")]
                and request.headers.getlist("x-forwarded-proto") == ["https"])


def has_operator_access(request: HTTPConnection) -> bool:
    if is_direct_local_request(request):
        return True
    pairing = getattr(request.app.state, "pairing", None)
    return bool(pairing and public_request(request) and pairing.valid(request.cookies.get(PAIR_COOKIE)))


def files_enabled(request: HTTPConnection) -> bool:
    state = request.app.state
    return (getattr(state, "sandbox_pool", None) is not None
            and (is_direct_local_request(request) or (getattr(state, "public_files", False) and public_request(request))))


def file_restriction(request: HTTPConnection) -> str | None:
    if files_enabled(request):
        return None
    return "server" if getattr(request.app.state, "sandbox_pool", None) is None else "profile"


def guest_owner(connection: HTTPConnection) -> str | None:
    return connection.app.state.chat_store.owner(connection.cookies.get(GUEST_COOKIE))


def set_guest_cookie(response: Response, token: str, age: int = GUEST_AGE_S) -> None:
    response.set_cookie(GUEST_COOKIE, token, max_age=age, httponly=True, secure=True, samesite="lax")
    response.headers.setdefault("Cache-Control", "no-store")


def renew_guest(request: Request, response: Response, owner: str) -> None:
    if not request.app.state.chat_store.renew(owner):
        raise HTTPException(404, "Chat not found.")
    set_guest_cookie(response, request.cookies[GUEST_COOKIE])


def owned_chat(connection: HTTPConnection, conversation_id: UUID) -> tuple[str, dict] | None:
    owner = guest_owner(connection)
    if owner is not None:
        chat = connection.app.state.chat_store.get_chat(owner, str(conversation_id))
        if chat is not None:
            return owner, chat
    return None


def require_chat(request: Request, conversation_id: UUID) -> tuple[str, dict]:
    result = owned_chat(request, conversation_id)
    if result is None:
        raise HTTPException(404, "Chat not found.")
    return result


def temporary_public_request(request: Request) -> bool:
    state = request.app.state
    origin = getattr(state, "public_origin", None)
    options = state.temporary.options
    if not origin or options.public_origin != origin or not options.verified_models:
        return False
    return public_request(request)
