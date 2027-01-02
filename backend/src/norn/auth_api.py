"""Sign-in over the API: the middleware that guards /api, and the routes for signing in, the
users, the signed-in devices and the API tokens. See auth.py."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import cookie_parser

from .auth import (
    COOKIE,
    SESSION_DAYS,
    TOKEN_PREFIX,
    Auth,
    Who,
    allowed,
    check_new_password,
    check_password,
    hash_password,
    is_public,
)
from .config import CAMERA_ID, UserConfig

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

    from .hub import Hub

log = logging.getLogger("norn.auth")
RECHECK_SECONDS = 5  # how often a lasting response checks that its access still holds


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=64)
    password: str = Field(max_length=256)


class FirstUserBody(LoginBody):
    pass


class NewUserBody(LoginBody):
    role: Literal["admin", "viewer"] = "viewer"


class UserChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["admin", "viewer"] | None = None
    password: str | None = Field(None, max_length=256)


class PasswordBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current: str = Field(max_length=256)
    password: str = Field(max_length=256)


class TokenBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=60)


def _header(scope: Scope, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return ""


def identify(auth: Auth, hub: Hub, scope: Scope) -> Who | None:
    """The user a request comes from: by its session cookie or an API token."""
    users = hub.config.users
    bearer = _header(scope, b"authorization")
    if bearer.lower().startswith("bearer "):
        secret = bearer[7:].strip()
        token = auth.by_token(secret) if secret.startswith(TOKEN_PREFIX) else None
        user = users.get(token.user) if token else None
        return Who(token.user, user.role, token=token.id) if token and user else None
    # Not http.cookies: it drops everything after a cookie it dislikes, and other apps on the same
    # host (any port) set theirs here too.
    value = cookie_parser(_header(scope, b"cookie")).get(COOKIE)
    if not value:
        return None
    session, renewed = auth.by_session(value)
    user = users.get(session.user) if session else None
    if not (session and user):
        return None
    return Who(session.user, user.role, session=session.id, renew=value if renewed else None)


class AuthMiddleware:
    """Every request to /api needs a signed-in user once users exist (WebSockets too), and the
    user's role must allow it. The web app's files stay open: they show the sign-in page."""

    def __init__(self, app: ASGIApp, auth: Auth, hub: Hub) -> None:
        self.app, self.auth, self.hub = app, auth, hub

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not scope["path"].startswith("/api"):
            return await self.app(scope, receive, send)
        method = "WS" if scope["type"] == "websocket" else scope["method"]
        path = scope["path"].rstrip("/") or "/"
        if "\n" in path or "\r" in path:  # the router ignores one at the end, the rules below don't
            return await _refuse(scope, send, 404, "Not found")
        if self.hub.locked and (method, path) not in (("GET", "/api/health"), ("GET", "/api/auth")):
            return await _refuse(scope, send, 503, "config.yaml can't be read (Norn's log says why)")
        who = identify(self.auth, self.hub, scope) if self.hub.config.users else None
        scope.setdefault("state", {})["who"] = who
        if is_public(method, path):
            return await self.app(scope, receive, send)
        if not self.hub.config.users:
            if scope["type"] == "http":  # sign-in may be turned on meanwhile
                return await self._serve(scope, receive, send, method, path)
            return await self.app(scope, receive, send)
        if who is None or not allowed(who.role, method, path):
            status, detail = (401, "Sign in first") if who is None else (403, "Only an admin may do this")
            return await _refuse(scope, send, status, detail)
        if who and who.renew and scope["type"] == "http":
            send = _with_cookie(send, _cookie_header(who.renew, _https_scope(scope)))
        if scope["type"] == "http":
            return await self._serve(scope, receive, send, method, path)
        await self.app(scope, receive, send)

    async def _serve(self, scope: Scope, receive: Receive, send: Send, method: str, path: str) -> None:
        """A response that lasts (live.mp4, stills) ends soon after the access it began with does.
        (WebSockets: see Auth.watch.)"""
        checked = time.monotonic()
        ended = False

        async def sending(message: dict[str, Any]) -> None:
            nonlocal checked, ended
            now = time.monotonic()
            if message["type"] == "http.response.body" and now - checked > RECHECK_SECONDS:
                checked = now
                if self.hub.config.users:
                    who = identify(self.auth, self.hub, scope)
                    ended = who is None or not allowed(who.role, method, path)
            if ended:
                raise OSError("the access ended")
            await send(message)

        try:
            await self.app(scope, receive, sending)
        except Exception:
            if not ended:
                raise
            # Cut off, on purpose: the server closes the connection of an unfinished response.


async def _refuse(scope: Scope, send: Send, status: int, detail: str) -> None:
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 4000 + status})
        return
    body = json.dumps({"detail": detail}).encode()
    headers = [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _https_scope(scope: Scope) -> bool:
    proto = _header(scope, b"x-forwarded-proto").split(",")[0].strip()
    return scope.get("scheme") in ("https", "wss") or proto == "https"


def _cookie_header(token: str, https: bool) -> bytes:
    """The session cookie (see _set_cookie): HttpOnly, SameSite=Strict, for SESSION_DAYS."""
    secure = "; Secure" if https else ""
    age = SESSION_DAYS * 86400
    return f"{COOKIE}={token}; Max-Age={age}; Path=/; HttpOnly; SameSite=Strict{secure}".encode()


def _with_cookie(send: Send, cookie: bytes) -> Send:
    """Send the response with the session cookie again: it lives as long as the session."""

    async def sending(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            message = {**message, "headers": [*message.get("headers", []), (b"set-cookie", cookie)]}
        await send(message)

    return sending


def who_of(request: Request) -> Who | None:
    return getattr(request.state, "who", None)


def _https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    return request.url.scheme == "https" or proto == "https"


def _set_cookie(request: Request, response: Response, token: str) -> None:
    # Strict: no other site's page can make requests (or open WebSockets) with it; the app's
    # own requests are same-site, so they carry it.
    response.set_cookie(
        COOKIE,
        token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="strict",
        secure=_https(request),
        path="/",
    )


def _session_token(request: Request) -> str | None:
    return request.cookies.get(COOKIE)


def router(auth: Auth, hub: Hub) -> APIRouter:
    api = APIRouter(prefix="/api")

    def me(request: Request) -> Who:
        who = who_of(request)
        if who is None:
            raise HTTPException(401, "Sign in first")
        return who

    def admins() -> list[str]:
        return [n for n, u in hub.config.users.items() if u.role == "admin"]

    def user_json(name: str, user: UserConfig, who: Who | None) -> dict[str, Any]:
        return {
            "name": name,
            "role": user.role,
            "devices": sum(1 for s in auth.sessions.values() if s.user == name),
            "tokens": sum(1 for t in auth.tokens.values() if t.user == name),
            "you": who is not None and who.name == name,
        }

    @api.get("/auth")
    async def status(request: Request) -> dict[str, Any]:
        """Whether sign-in is on, and who is signed in here."""
        who = who_of(request)
        return {
            "enabled": bool(hub.config.users) or hub.locked,
            "user": {"name": who.name, "role": who.role} if who else None,
        }

    @api.post("/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        name = body.name.strip().lower()
        if wait := auth.locked(name):
            raise HTTPException(429, f"Too many tries: wait {int(wait // 60) + 1} min and try again")
        auth.failed(name)  # until it succeeds: guesses sent at once must count before they are checked
        user = hub.config.users.get(name)
        # The hash is checked also for unknown names, so the time doesn't tell which exist.
        ok = await asyncio.to_thread(check_password, body.password, user.password if user else _DUMMY)
        if not (ok and user):
            log.warning("failed sign-in for %r", name)
            raise HTTPException(401, "Wrong name or password")
        auth.succeeded(name)
        _set_cookie(request, response, auth.start_session(name, request.headers.get("user-agent", "")))
        log.info("%s signed in", name)
        return {"name": name, "role": user.role}

    @api.post("/auth/logout", status_code=204)
    async def logout(request: Request, response: Response) -> None:
        if token := _session_token(request):
            auth.end_session(token)
        response.delete_cookie(COOKIE, path="/")

    @api.put("/auth/password", status_code=204)
    async def change_password(body: PasswordBody, request: Request) -> None:
        who = me(request)
        user = hub.config.users[who.name]
        tries = f"{who.name}/password"  # counted apart, so that it can't lock the sign-in
        if wait := auth.locked(tries):
            raise HTTPException(429, f"Too many tries: wait {int(wait // 60) + 1} min and try again")
        auth.failed(tries)
        if not await asyncio.to_thread(check_password, body.current, user.password):
            raise HTTPException(403, "The current password is wrong")
        auth.succeeded(tries)
        await set_password(who.name, body.password, keep=who.session)

    async def set_password(name: str, password: str, keep: str | None) -> None:
        try:
            check_new_password(password)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        user = hub.config.users[name]
        hashed = await asyncio.to_thread(hash_password, password)
        await hub.put_user(name, user.model_copy(update={"password": hashed}))
        auth.end_sessions(name, keep=keep)  # the other devices sign in again

    @api.get("/auth/sessions")
    async def sessions(request: Request) -> list[dict[str, Any]]:
        who = me(request)
        return [
            {
                "id": s.id,
                "device": s.device,
                "created": s.created,
                "seen": s.seen,
                "current": s.id == who.session,
            }
            for s in sorted(auth.sessions.values(), key=lambda s: -s.seen)
            if s.user == who.name
        ]

    @api.delete("/auth/sessions/{session_id}", status_code=204)
    async def end_session(session_id: str, request: Request) -> None:
        who = me(request)
        if not auth.end_sessions(who.name, session_id=session_id):
            raise HTTPException(404, "no such device")

    @api.get("/auth/tokens")
    async def tokens(request: Request) -> list[dict[str, Any]]:
        who = me(request)
        return [
            {"id": t.id, "name": t.name, "created": t.created, "used": t.used}
            for t in auth.tokens.values()
            if t.user == who.name
        ]

    @api.post("/auth/tokens", status_code=201)
    async def new_token(body: TokenBody, request: Request) -> dict[str, Any]:
        who = me(request)
        token, secret = auth.new_token(who.name, body.name)
        # The secret is shown once; Norn keeps only its hash.
        return {"id": token.id, "name": token.name, "created": token.created, "used": None, "token": secret}

    @api.delete("/auth/tokens/{token_id}", status_code=204)
    async def remove_token(token_id: str, request: Request) -> None:
        who = me(request)
        if not auth.remove_token(who.name, token_id):
            raise HTTPException(404, "no such token")

    # Users (admins only: the middleware checks; the first user is open while there is none).
    def valid_name(name: str) -> str:
        name = name.strip().lower()
        if not CAMERA_ID.fullmatch(name) or len(name) > 32:
            raise HTTPException(422, "The name: lowercase letters, digits and dashes, like anna or jo-2")
        return name

    @api.get("/users")
    async def users(request: Request) -> list[dict[str, Any]]:
        who = who_of(request)
        return [user_json(n, u, who) for n, u in hub.config.users.items()]

    @api.post("/users/first", status_code=201)
    async def first_user(body: FirstUserBody, request: Request, response: Response) -> dict[str, Any]:
        """The first user turns sign-in on: an admin, signed in here at once."""
        if hub.config.users:
            raise HTTPException(409, "There are users already: an admin adds more")
        name = valid_name(body.name)
        try:
            check_new_password(body.password)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        hashed = await asyncio.to_thread(hash_password, body.password)
        if not await hub.put_user(name, UserConfig(role="admin", password=hashed), first=True):
            raise HTTPException(409, "There are users already: an admin adds more")
        _set_cookie(request, response, auth.start_session(name, request.headers.get("user-agent", "")))
        auth.kick(lambda who: who is None)  # what was open without sign-in closes: sign in now
        log.info("sign-in is on: %s is the first admin", name)
        return {"name": name, "role": "admin"}

    @api.post("/users", status_code=201)
    async def add_user(body: NewUserBody, request: Request) -> dict[str, Any]:
        name = valid_name(body.name)
        if name in hub.config.users:
            raise HTTPException(409, f"There is a user {name!r} already")
        try:
            check_new_password(body.password)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        user = UserConfig(role=body.role, password=await asyncio.to_thread(hash_password, body.password))
        await hub.put_user(name, user)
        return user_json(name, user, who_of(request))

    @api.put("/users/{name}")
    async def change_user(name: str, body: UserChangeBody, request: Request) -> dict[str, Any]:
        user = hub.config.users.get(name)
        if user is None:
            raise HTTPException(404, f"no user {name!r}")
        if body.role == "viewer" and user.role == "admin" and admins() == [name]:
            raise HTTPException(409, "Norn needs an admin: make someone else an admin first")
        if body.password:  # checked first: a request that fails changes nothing
            try:
                check_new_password(body.password)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        if body.role:
            await hub.put_user(name, user.model_copy(update={"role": body.role}))
        if body.password:
            who = who_of(request)
            await set_password(name, body.password, keep=who.session if who and who.name == name else None)
        return user_json(name, hub.config.users[name], who_of(request))

    @api.delete("/users/{name}", status_code=204)
    async def remove_user(name: str) -> None:
        user = hub.config.users.get(name)
        if user is None:
            raise HTTPException(404, f"no user {name!r}")
        if user.role == "admin" and admins() == [name] and len(hub.config.users) > 1:
            raise HTTPException(409, "Norn needs an admin: make someone else an admin first")
        await hub.remove_user(name)
        auth.forget_user(name)
        # Their phones get no more notifications.
        for device in [d for d in hub.notifier.store.devices.values() if d.user == name]:
            hub.notifier.store.remove(device.id)
        if not hub.config.users:
            log.warning("the last user is gone: sign-in is off, Norn trusts its network again")

    return api


# A hash to check against for unknown names (its password is random and never used).
_DUMMY = hash_password(secrets.token_hex(16))
