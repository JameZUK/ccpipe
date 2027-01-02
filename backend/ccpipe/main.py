"""FastAPI app factory.

Most concrete routes live in the ``routes/`` package; this file is the
glue that wires them up alongside middleware, the WebSocket endpoint,
and the lifespan that starts/stops the long-lived background services
(tmux control client, TTS watchdog).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import PlainTextResponse, Response
from starlette.middleware.sessions import SessionMiddleware

from . import tmux
from .auth import (
    SESSION_MAX_AGE_S,
    authorize_websocket,
    behind_tls,
    drop_bootstrap_password_env,
    get_credential,
    load_or_create_secret,
)
from . import drafts
from .settings_patch import patch_keybindings_safe, patch_settings_safe, should_apply
from .tmux_control import CONTROL_SESSION_NAME, control_client
from .tmux_setup import apply_server_defaults
from .tts import tts_service
from .ws import handle_terminal_ws

# Surface our INFO messages in the systemd journal. uvicorn installs
# handlers on its own loggers but not on root, so ccpipe.* messages
# propagate up to root and fall through to lastResort (WARNING). Attach
# our own StreamHandler so anything from ccpipe.* lands in stderr, which
# systemd captures into the journal.
def _configure_ccpipe_logging() -> None:
    import sys
    level = os.environ.get("CCPIPE_LOG_LEVEL", "INFO").upper()
    logger = logging.getLogger("ccpipe")
    logger.setLevel(level)
    if not any(isinstance(h, logging.StreamHandler) for h in logger.handlers):
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        ))
        logger.addHandler(h)
    # Don't propagate to root — uvicorn's handler doesn't filter by
    # logger name and we'd get duplicate lines.
    logger.propagate = False

_configure_ccpipe_logging()

log = logging.getLogger(__name__)


def _warn_if_tls_with_public_bind() -> None:
    """When the operator has set CCPIPE_BEHIND_TLS=1 we expect TLS
    termination at nginx in front of ccpipe. The documented deployment
    binds uvicorn to 0.0.0.0 (nginx is off-host), which means the
    backend HTTP listener is also reachable to the LAN — bypassing
    TLS. Loudly remind the operator to firewall the port so only the
    nginx host can reach it.

    We can't reliably introspect uvicorn's --host from inside the
    process, so the warning fires whenever BEHIND_TLS is on; if the
    operator has already restricted :8080 (iptables, ufw, an internal
    interface bind) the warning is harmless noise."""
    if not behind_tls():
        return
    bar = "─" * 64
    log.warning(bar)
    log.warning("  CCPIPE_BEHIND_TLS=1 — TLS is terminating at the reverse proxy.")
    log.warning("  If uvicorn is bound to 0.0.0.0 or :: (which includes public")
    log.warning("  IPv6), ensure the backend HTTP listener is firewalled to the")
    log.warning("  proxy host only. Otherwise anyone who can route to it hits")
    log.warning("  ccpipe directly over plaintext HTTP and bypasses TLS.")
    log.warning("  ufw (first match wins — the allow must come first; IPV6=yes):")
    log.warning("    ufw allow from <proxy-ipv4> to any port 8080 proto tcp")
    log.warning("    ufw allow from <proxy-ipv6> to any port 8080 proto tcp")
    log.warning("    ufw deny 8080/tcp")
    log.warning("  See docs/deployment.md for an nftables equivalent.")
    log.warning(bar)


def _warn_if_tls_with_open_host_validation() -> None:
    """Under TLS the operator is expected to pin both the Host header
    (``CCPIPE_TRUSTED_HOSTS``) and the WS Origin allowlist
    (``CCPIPE_ALLOWED_ORIGINS``). When either is missing or wildcarded
    the matching defense is silently disabled — TrustedHostMiddleware
    accepts ``Host: anything.attacker.example`` and the WS Origin gate
    falls back to that same Host header. Warn loudly so the operator
    doesn't deploy with a soft gate by accident."""
    if not behind_tls():
        return
    trusted_raw = os.environ.get("CCPIPE_TRUSTED_HOSTS", "").strip()
    trusted = [h.strip() for h in trusted_raw.split(",") if h.strip()]
    open_hosts = (not trusted) or ("*" in trusted)
    open_origins = not os.environ.get("CCPIPE_ALLOWED_ORIGINS", "").strip()
    if not (open_hosts or open_origins):
        return
    bar = "─" * 64
    log.warning(bar)
    log.warning("  CCPIPE_BEHIND_TLS=1 but host/origin validation is OPEN.")
    if open_hosts:
        log.warning("    CCPIPE_TRUSTED_HOSTS=%r → Host header is NOT validated.",
                    trusted_raw or "(unset)")
    if open_origins:
        log.warning("    CCPIPE_ALLOWED_ORIGINS unset → WS upgrades trust the")
        log.warning("    request's Host header verbatim (softer gate).")
    log.warning("  Set both to your public hostname, e.g.:")
    log.warning("    Environment=CCPIPE_TRUSTED_HOSTS=ccpipe.example.com")
    log.warning("    Environment=CCPIPE_ALLOWED_ORIGINS=https://ccpipe.example.com")
    log.warning(bar)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Eagerly resolve (or generate + persist) credentials so the operator
    # can see them in the journal right away rather than on first login.
    get_credential()
    drop_bootstrap_password_env()
    _warn_if_tls_with_public_bind()
    _warn_if_tls_with_open_host_validation()
    # Reset the login throttle on every app launch. Module-level state
    # in routes.auth survives importlib.reload(main); without this, tests
    # that re-import main accumulate hits across runs and trip the global
    # 429 well before they should.
    from .routes.auth import reset_throttle_state
    reset_throttle_state()
    # L1: bound the lifetime of the read-once initial_password.txt
    # sidecar at 1 hour. Operators who follow the journal banner and
    # run `shred -u` immediately are unaffected; this just caps the
    # worst case for those who forget. The task is held for the
    # lifespan and cancelled cleanly on shutdown.
    from .auth import _autodelete_initial_password_sidecar
    _sidecar_task = asyncio.create_task(_autodelete_initial_password_sidecar())
    if should_apply():
        patch_settings_safe()
        patch_keybindings_safe()
    await apply_server_defaults()
    # At boot, start only the most recently used sessions (Settings →
    # Sessions); the rest resume when opened. See lifecycle.py.
    from . import lifecycle, sysstats
    await lifecycle.boot_restore()
    await control_client.start()
    # Resource sampling for the picker / session bar, and the idle-stop loop.
    from .routes import fs_transfer
    from . import archive, attention, claude_update, host, notify, plan_usage, priority
    _background = [asyncio.create_task(sysstats.run()), asyncio.create_task(lifecycle.run()),
                   asyncio.create_task(fs_transfer.sweep_loop()), asyncio.create_task(plan_usage.run()),
                   # What needs you in every session, and push notifications.
                   asyncio.create_task(attention.run()),
                   # Background sessions' CPU share and memory limit.
                   asyncio.create_task(priority.run()),
                   # Sessions whose Claude is older than the installed one.
                   asyncio.create_task(claude_update.run()),
                   # Cold projects to the archive directory, nightly.
                   asyncio.create_task(archive.run()),
                   # Disk space, failed services; empties the scratch trash.
                   asyncio.create_task(host.run())]
    if os.environ.get("CCPIPE_TTS", "off").lower() in ("kokoro", "on", "1", "true"):
        tts_service.set_enabled(True)
        await tts_service.start()
    else:
        tts_service.set_enabled(False)
    try:
        yield
    finally:
        _sidecar_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await _sidecar_task
        sysstats.stop()
        for t in _background:
            t.cancel()
        for t in _background:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        # Stop an archive or restore cleanly: its thread would otherwise keep
        # this process from exiting until systemd kills it.
        with contextlib.suppress(Exception):
            await archive.shutdown()
        await notify.stop()
        await tts_service.stop()
        await control_client.stop()
        # Persist any composer-draft edits still inside the save debounce.
        drafts.flush()


# Disable the OpenAPI surface (/docs, /redoc, /openapi.json) by default
# so an unauthenticated visitor can't enumerate every route, body schema,
# and Pydantic model name — pre-auth knowledge that materially helps an
# attacker map the API. The dev workflow can opt back in with
# CCPIPE_ENABLE_DOCS=1; everything else stays as-is.
_DOCS_ENABLED = os.environ.get("CCPIPE_ENABLE_DOCS", "").strip().lower() in (
    "1", "true", "yes", "on",
)
app = FastAPI(
    title="ccpipe",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

# When behind TLS, harden cookie attrs and pin trusted hosts. The
# CCPIPE_BEHIND_TLS env toggle exists so the default LAN-HTTP path
# isn't broken (Secure-flagged cookies wouldn't survive an HTTP page).
_BEHIND_TLS = behind_tls()
app.add_middleware(
    SessionMiddleware,
    secret_key=load_or_create_secret(),
    # __Host- requires Secure + Path=/; only safe when TLS is in front.
    session_cookie="__Host-ccpipe_session" if _BEHIND_TLS else "ccpipe_session",
    same_site="lax",
    https_only=_BEHIND_TLS,
    # Idle timeout, not an absolute one: auth.touch_session() re-stamps
    # the cookie hourly while it's in use. See SESSION_MAX_AGE_S.
    max_age=SESSION_MAX_AGE_S,
)
if _BEHIND_TLS:
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    allowed = [h.strip() for h in os.environ.get(
        "CCPIPE_TRUSTED_HOSTS", "").split(",") if h.strip()]
    # Fail CLOSED under TLS: an unset or wildcard host list means
    # TrustedHostMiddleware accepts `Host: anything.attacker.example`,
    # which enables Host-header / DNS-rebinding attacks against a
    # TLS-fronted deployment. Rather than silently running wide open
    # (the old `"*"` default), refuse to start so the operator pins the
    # hostname. CCPIPE_ALLOW_WILDCARD_HOST=1 is an explicit escape hatch
    # for the rare operator who really wants the wildcard.
    if (not allowed) or ("*" in allowed):
        if os.environ.get("CCPIPE_ALLOW_WILDCARD_HOST", "").strip().lower() in (
            "1", "true", "yes", "on",
        ):
            allowed = ["*"]
        else:
            raise RuntimeError(
                "CCPIPE_BEHIND_TLS=1 but CCPIPE_TRUSTED_HOSTS is unset or '*'. "
                "Set it to your public hostname (e.g. "
                "CCPIPE_TRUSTED_HOSTS=ccpipe.example.com) so the Host header is "
                "validated, or set CCPIPE_ALLOW_WILDCARD_HOST=1 to opt into the "
                "wildcard explicitly."
            )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed)


# L17: one-shot warning when X-Forwarded-Proto=https arrives but
# CCPIPE_BEHIND_TLS isn't set. Cookies are missing `Secure` in that
# state, and `__Host-` would be rejected by the browser too. Typo'd
# env values (`CCPIPE_BEHIND_TLS=yess`) are the common cause — without
# this nudge the misconfiguration is invisible until someone complains
# logins don't stick.
_https_mismatch_warned = False

@app.middleware("http")
async def _warn_on_tls_misconfig(request: Request, call_next):
    global _https_mismatch_warned
    if (not _BEHIND_TLS) and (not _https_mismatch_warned):
        if request.headers.get("x-forwarded-proto", "").lower() == "https":
            _https_mismatch_warned = True
            log.warning(
                "TLS misconfig: request arrived with X-Forwarded-Proto=https "
                "but CCPIPE_BEHIND_TLS is not set — session cookies are "
                "missing Secure, the __Host- prefix is disabled, and "
                "TrustedHostMiddleware is off. Set CCPIPE_BEHIND_TLS=1 in "
                "the systemd unit if a reverse proxy is terminating TLS."
            )
    return await call_next(request)


# ─── Pre-auth request-body size cap (DoS hardening) ───────────────────────
# FastAPI reads and json.loads-es a route's request body BEFORE that route's
# dependencies (auth / CSRF) run, so without a cap an UNAUTHENTICATED request
# can make the server ingest up to the proxy's client_max_body_size (64 MB)
# and parse it before returning 401 — a pre-auth memory/CPU amplification
# primitive and a slow-body connection-slot exhaustion primitive (pentest
# pass-4 findings #22/#23). Originally only POST /api/auth/login was capped
# (pass-2 #9, a deep-nested-JSON RecursionError→500); that one-off left every
# other body-taking route exposed.
#
# This caps ALL body-taking routes by default and — crucially — counts bytes
# AS THEY STREAM, not just the declared Content-Length, so a chunked or
# Content-Length-spoofed body can't slip past (the old login cap, and the
# obvious "generalise the Content-Length check" fix, are both bypassable that
# way). Routes that legitimately carry large bodies get explicit higher caps;
# `None` exempts a route that streams + caps itself.
_DEFAULT_BODY_CAP = 64 * 1024                          # control-plane JSON
_UPLOAD_PIECE_CAP = 16 * 1024 * 1024                   # = fs_transfer.CHUNK_MAX
_BODY_CAPS: dict[str, int | None] = {
    "/api/auth/login":     4 * 1024,                   # realistic body <500 B
    "/api/fs/write":       4 * 1024 * 1024,            # 1 MiB editor limit + JSON-escape slack
    "/api/fs/upload":      None,                       # streamed + capped by upload_limit_mb
    "/api/debug/snapshot": 512 * 1024,                 # 256 KiB payload cap + envelope slack
}


def _body_cap_for(method: str, path: str) -> int | None:
    if method not in ("POST", "PUT", "PATCH"):
        return None
    if method == "PUT" and path.startswith("/api/fs/uploads/"):
        # One piece of a resumable upload (routes/fs_transfer.py), which
        # also checks it against the upload's declared size.
        return _UPLOAD_PIECE_CAP
    return _BODY_CAPS.get(path, _DEFAULT_BODY_CAP)


async def _send_413(send) -> None:
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [(b"content-type", b"text/plain; charset=utf-8")],
    })
    await send({"type": "http.response.body", "body": b"request body too large"})


class _BodyCapMiddleware:
    """Pure-ASGI middleware enforcing a per-path request-body byte ceiling
    before the route reads the body. Pure ASGI (not BaseHTTPMiddleware) so it
    can wrap `receive` and count streamed bytes reliably."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cap = _body_cap_for(scope.get("method", ""), scope.get("path", ""))
        if cap is None:
            return await self.app(scope, receive, send)
        # Fast path: reject a declared-oversize body before reading anything.
        for name, value in scope.get("headers") or ():
            if name == b"content-length":
                try:
                    if int(value) > cap:
                        return await _send_413(send)
                except ValueError:
                    pass
                break
        # Streaming guard: count actual bytes so chunked / spoofed
        # Content-Length can't bypass the fast path. The body is read before
        # any route emits a response, so raising HTTPException(413) here is
        # rendered cleanly (FastAPI re-raises HTTPException; Starlette's
        # exception handler turns it into the 413 response).
        total = 0

        async def capped_receive():
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > cap:
                    raise HTTPException(status_code=413, detail="request body too large")
            return message

        await self.app(scope, capped_receive, send)


app.add_middleware(_BodyCapMiddleware)


# Belt-and-braces: if a payload ever slips past the size guard (chunked
# encoding, no Content-Length, etc.) and the JSON parser overflows the
# Python recursion limit, surface a clean 400 rather than the default
# unhandled-exception 500. RecursionError isn't expected from anything
# else in the request path.
@app.exception_handler(RecursionError)
async def _recursion_error_handler(_request: Request, _exc: RecursionError):
    log.warning("RecursionError on request — likely a deep-nested JSON DoS attempt")
    return PlainTextResponse(
        "request structure too deep",
        status_code=400,
        headers={"Content-Type": "text/plain"},
    )


# ─── HEAD→GET shim ────────────────────────────────────────────────────────
# Pass-2 review finding #15: FastAPI doesn't auto-pair HEAD with @app.get
# routes — every API endpoint 405'd on HEAD probes from monitoring agents
# and HTTP cache validators. Translate HEAD to GET at the router level,
# then drop the body on the way out per RFC 7231 §4.3.2.
@app.middleware("http")
async def _head_to_get(request: Request, call_next):
    if request.method != "HEAD":
        return await call_next(request)
    request.scope["method"] = "GET"
    response = await call_next(request)
    # Empty out any body so we comply with HEAD semantics regardless
    # of whether the ASGI server also strips one.
    if hasattr(response, "body_iterator"):
        async def _empty():
            if False:
                yield b""  # pragma: no cover — never executed
        response.body_iterator = _empty()
    if hasattr(response, "body"):
        response.body = b""
    # Content-Length should reflect that the body is now empty.
    if "content-length" in response.headers:
        response.headers["content-length"] = "0"
    return response


# Defense-in-depth response headers. Applied to every response.
@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    headers = response.headers
    # Tight CSP; the frontend is single-bundle, ALL fonts are
    # self-hosted under /fonts/ (see @font-face blocks in styles.css —
    # the Google Fonts CDN allowance was dropped when the bundled
    # terminal-font selector landed), and audio data is delivered via
    # WS rather than HTTP.
    headers.setdefault("Content-Security-Policy", (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "img-src 'self' data:; "
        "media-src 'self' blob:; "
        # 'self' in connect-src covers same-origin ws:/wss: under modern
        # CSP3; the wildcard scheme tokens were broader than needed and
        # let a compromised script connect anywhere.
        "connect-src 'self'; "
        # Explicit fallbacks so a single mis-set default-src can't
        # silently widen worker/manifest/object reach. object-src 'none'
        # blocks <object>/<embed>/<applet> outright (no legitimate use
        # in this app), and worker-src/manifest-src lock the
        # AudioWorklet + PWA manifest to same-origin.
        "worker-src 'self'; "
        "manifest-src 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    ))
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("Permissions-Policy",
                       "microphone=(self), camera=(), geolocation=()")
    # Pass-2 review finding #10: cookie-bound JSON responses sent
    # ``Vary: Cookie`` but no Cache-Control, so a misconfigured shared
    # cache could in principle store and replay them. Apply
    # `private, no-store, max-age=0` ONLY to JSON responses — the
    # hashed `/assets/*` bundles are immutable-by-design and need to
    # stay cacheable, and the HTML / icons set their own no-store
    # headers in routes/static.py.
    ctype = headers.get("content-type", "")
    if ctype.startswith("application/json"):
        headers.setdefault("Cache-Control", "private, no-store, max-age=0")
    if _BEHIND_TLS:
        # HSTS preload-ready: 2-year max-age, include subdomains, preload.
        # Single canonical source — the bundled nginx sample no longer
        # emits this so we don't end up with two HSTS headers (browsers
        # honour only the first, dropping a "preload" directive that
        # only appeared on the second was the exact failure mode we hit).
        headers.setdefault(
            "Strict-Transport-Security",
            "max-age=63072000; includeSubDomains; preload",
        )
    return response




@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


# ─── /.well-known/security.txt (RFC 9116) ─────────────────────────────────
# Pass-2 review finding #14: external researchers had no machine-readable
# disclosure target. Point them at the GitHub Security Advisory channel
# we already document in SECURITY.md. Expires is set 1 year out per the
# RFC's MUST; bump it as part of any major SECURITY.md revision.
_SECURITY_TXT = (
    "# ccpipe security contact — see SECURITY.md in the repo for context.\n"
    "Contact: https://github.com/JameZUK/ccpipe/security/advisories/new\n"
    "Policy: https://github.com/JameZUK/ccpipe/blob/main/SECURITY.md\n"
    "Preferred-Languages: en\n"
    "Expires: 2027-05-18T00:00:00Z\n"
)


@app.get("/.well-known/security.txt", include_in_schema=False)
async def security_txt() -> PlainTextResponse:
    return PlainTextResponse(_SECURITY_TXT, media_type="text/plain")


# ─── Route packages ───────────────────────────────────────────────────────
from .routes.auth import router as _auth_router
from .routes.debug import router as _debug_router
from .routes.system import router as _system_router
from .routes.host import router as _host_router
from .routes.scratch import router as _scratch_router
from .routes.archive import router as _archive_router
from .routes.fs import router as _fs_router
from .routes.fs_transfer import router as _fs_transfer_router
from .routes.mic import router as _mic_router
from .routes.notify import router as _notify_router
from .routes.sessions import router as _sessions_router
from .routes.prompts import router as _prompts_router
from .routes.layouts import router as _layouts_router
from .routes.static import mount_static, router as _static_router
from .routes.tts import router as _tts_router

app.include_router(_auth_router)
app.include_router(_tts_router)
app.include_router(_mic_router)
app.include_router(_sessions_router)
app.include_router(_prompts_router)
app.include_router(_notify_router)
app.include_router(_layouts_router)
app.include_router(_fs_router)
app.include_router(_fs_transfer_router)
app.include_router(_debug_router)
app.include_router(_system_router)
app.include_router(_host_router)
app.include_router(_scratch_router)
app.include_router(_archive_router)
app.include_router(_static_router)
mount_static(app)


@app.websocket("/ws")
async def ws(websocket: WebSocket, session: str, skip_history: int = 0,
             mode: str = "", tile: int = 0, reattach: int = 0) -> None:
    # ``skip_history`` is accepted but ignored — we always replay tmux's
    # current pane on every (re)connect so xterm's scrollback can't drift
    # from tmux's during a disconnect window. The frontend ``term.reset()``s
    # on hello so the replay replaces rather than appends. Kept in the
    # signature so a cached pre-fix frontend still negotiates.
    del skip_history
    if not await authorize_websocket(websocket):
        return
    try:
        name = tmux.safe_name(session)
    except ValueError:
        await websocket.close(code=1008, reason="invalid session name")
        return
    # Refuse to attach a user PTY to the hidden control-mode session;
    # tmux would allow it but the resulting client would just shovel
    # control protocol bytes into xterm.
    if name == CONTROL_SESSION_NAME:
        await websocket.close(code=1008, reason="reserved session name")
        return
    # mode=watch: a read-only tile that never resizes the session;
    # tile=1: a secondary tile (no TTS / mic, never creates the session);
    # reattach=1: a reconnect — never creates or resumes the session.
    await handle_terminal_ws(websocket, name, watch=(mode == "watch"), tile=bool(tile),
                             reattach=bool(reattach))


