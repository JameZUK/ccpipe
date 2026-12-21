"""Authentication routes.

Login is a single request carrying any of ``{username, password, code,
passkey}``. Every factor given is verified; the login succeeds when the
ones that verified cover an allowed sign-in combination
(``auth.effective_signin``: password + code by default, passkey alone
once one is registered, or whatever the user chose in Settings). Any
failure returns the same uniform 401, so a response never reveals that
the password alone was right. The UI shows a separate code step but
still sends one request; accounts without TOTP leave the code blank.

The one exception is after a **passkey** has verified: if the account
wants more (passkey + password, say), the reply says what's still
needed and parks the passkey in a one-use ticket for 5 minutes. That
reveals nothing to anyone who doesn't hold the passkey.

Sessions: see auth.start_session / touch_session / revoke_session (30-day
idle timeout, server-side revocation on logout, "sign out everywhere").

A per-IP + global sliding-window rate limit fronts the login endpoint
so a brute-force across the LAN gets one budget per source AND a
distributed flood is capped overall. See ``_login_throttle_ok``.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import math
from collections import deque
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from .. import passkeys
from ..auth import (
    CODE,
    PASSKEY,
    PASSWORD,
    SIGNIN_CHOICES,
    AuthDep,
    AuthStatus,
    CsrfDep,
    LoginBody,
    SameOriginDep,
    add_passkey,
    bump_credential_version,
    client_bucket,
    combo_usable,
    effective_signin,
    get_credential,
    remove_passkey,
    set_signin,
    signin_needs,
    signin_satisfied,
    is_auth_enabled,
    is_session_authed,
    revoke_session,
    session_username,
    start_session,
    touch_session,
    set_totp_secret,
    totp_enrolled,
    totp_generate_secret,
    totp_provisioning_uri,
    totp_verify,
    update_credential_async,
    verify_credential_async,
)

log = logging.getLogger(__name__)
router = APIRouter()

# A wrong password, code or passkey is answered this much later: guessing
# through one connection is slow, on top of the per-client limit.
FAIL_DELAY_S = 1.0


@router.get("/api/auth/status", response_model=AuthStatus)
async def auth_status(request: Request) -> AuthStatus:
    authed = is_session_authed(request.session)
    if authed:
        # Page loads hit this first; keep the login's idle window sliding.
        touch_session(request.session)
    # Don't leak account-level security state (e.g. whether TOTP is
    # enrolled) to unauthenticated callers — that hands an attacker
    # writing automation a target/skip signal for free. Surface
    # otp_enrolled only once we've established the session is real.
    return AuthStatus(
        required=is_auth_enabled(),
        authenticated=authed,
        username=session_username(request.session) if authed else None,
        otp_enrolled=totp_enrolled() if authed else False,
    )


# Per-client-IP credential-check rate limiter. Per-IP rather than global
# so a distributed brute-force across the LAN gets one attempt budget per
# source, and a legitimate user retrying their password doesn't lock out
# the whole tenant. Bucket = 5 attempts per minute, window slides.
#
# Shared between /api/auth/login AND the four authenticated re-verify
# endpoints (/credentials, /totp/enroll, /totp/confirm, /totp/disable).
# Without sharing, an attacker holding a stolen session cookie could use
# the re-verify endpoints to brute-force the current password at unmetered
# rate, bypassing the /login budget entirely (review H2).
_LOGIN_BUCKET_MAX = 5
_LOGIN_BUCKET_WINDOW_S = 60.0
# deque, not list — popleft() is O(1) where list.pop(0) is O(n).
# Under sustained burst within the window the list version was
# quadratic in bucket length per call.
_login_attempts: dict[str, deque[float]] = {}

# Global ceiling that complements the per-IP bucket. The per-IP limit
# alone is bypassed when ccpipe sits behind nginx (the documented
# deployment), where request.client.host is always the loopback /
# nginx IP, so all clients share one IP-bucket. A global cap caps the
# absolute rate while still letting a legit user retry.
#
# L8: previously 30/min — low enough that any unauthenticated attacker
# generating 30 failed logins/minute locked the legit operator out.
# Raised to 300/min so the cap only catches sustained floods (5/s
# sustained for a minute), not opportunistic probes. The per-IP bucket
# (5/min) does the brute-force protection; this is purely a DoS guard.
_GLOBAL_LOGIN_MAX = 300
_GLOBAL_LOGIN_WINDOW_S = 60.0
_global_login_attempts: deque[float] = deque()


def reset_throttle_state() -> None:
    """For tests + lifespan startup: drop any per-IP and global login
    attempt history. Without this, importlib.reload(ccpipe.main) doesn't
    reset the throttle (this module is cached in sys.modules), so a
    test suite that issues > _GLOBAL_LOGIN_MAX logins trips a 429."""
    _login_attempts.clear()
    _global_login_attempts.clear()


_last_full_sweep = 0.0


def _login_throttle_ok(ip: str) -> bool:
    global _last_full_sweep
    now = time.monotonic()
    # Sweep stale entries BEFORE the throttle decision so a sustained
    # flood that always trips the limit doesn't leak entries forever.
    # Previously the GC sat at the bottom of the function, gated on
    # the success path — under attack we'd return False well before
    # reaching it and the per-IP dict grew with each distinct source.
    cutoff = now - _LOGIN_BUCKET_WINDOW_S
    # Wall-clock-gated full sweep: once we cross the 256-key threshold,
    # walking the whole dict every login call becomes the new
    # bottleneck — at 10k keys that's a 10k iteration per request.
    # Cap to one full sweep per second; bursty floods still get GC'd
    # within their own window without the per-call overhead.
    if len(_login_attempts) > 256 and now - _last_full_sweep > 1.0:
        _last_full_sweep = now
        for k in list(_login_attempts.keys()):
            b = _login_attempts[k]
            while b and b[0] < cutoff:
                b.popleft()
            if not b:
                _login_attempts.pop(k, None)
    # ── Global window ──
    g_cutoff = now - _GLOBAL_LOGIN_WINDOW_S
    while _global_login_attempts and _global_login_attempts[0] < g_cutoff:
        _global_login_attempts.popleft()
    if len(_global_login_attempts) >= _GLOBAL_LOGIN_MAX:
        return False
    # ── Per-IP window ──
    bucket = _login_attempts.setdefault(ip, deque())
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= _LOGIN_BUCKET_MAX:
        # (dead-code branch removed: bucket cannot be empty if we
        # just checked it >= _LOGIN_BUCKET_MAX which is > 0)
        return False
    bucket.append(now)
    _global_login_attempts.append(now)
    return True


async def _enforce_throttle(request: Request, endpoint: str) -> None:
    """Trip the shared credential-check throttle. Used by /login and by
    the four authenticated re-verify endpoints (H2). Raises 429 with a
    1-second async penalty when the bucket is full.

    ``endpoint`` is logged only — the bucket is keyed by client IP, not
    by endpoint, so an attacker can't farm a fresh budget by rotating
    through /credentials → /totp/enroll → /totp/confirm → /totp/disable
    after burning the /login bucket."""
    # An IPv6 client is counted by its /64 (auth.client_bucket).
    client_ip = client_bucket(request)
    if not _login_throttle_ok(client_ip):
        log.warning("cred-check throttle tripped for ip=%s endpoint=%s "
                     "(per-IP %d/%ds + global %d/%ds)",
                     client_ip, endpoint,
                     _LOGIN_BUCKET_MAX, int(_LOGIN_BUCKET_WINDOW_S),
                     _GLOBAL_LOGIN_MAX, int(_GLOBAL_LOGIN_WINDOW_S))
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=429,
                            detail="too many attempts; try again in a minute",
                            headers={"Retry-After": str(int(_LOGIN_BUCKET_WINDOW_S))})


def _reject_non_finite_json_const(name: str) -> float:
    """``parse_constant`` callback for stdlib json. Refuses NaN /
    Infinity / -Infinity which RFC 8259 forbids but stdlib accepts
    by default. Closes pass-3 #17."""
    raise ValueError(f"non-finite JSON literal: {name}")


def _reject_non_finite_json_float(s: str) -> float:
    """``parse_float`` callback for stdlib json. Catches the
    `1e1000` → inf overflow path that bypasses parse_constant."""
    f = float(s)
    if not math.isfinite(f):
        raise ValueError(f"non-finite number: {s}")
    return f


@router.post("/api/auth/login", response_model=AuthStatus, dependencies=[CsrfDep])
async def auth_login(request: Request) -> AuthStatus:
    # `request.client.host` reflects whatever uvicorn resolved as the
    # peer. With `--proxy-headers --forwarded-allow-ips=<nginx-ip>` it's
    # the real client; without those flags it's the immediate TCP peer
    # (usually nginx itself), which collapses the per-IP throttle into
    # a global one. See docs/deployment.md for the recommended drop-in.
    # ── Rate-limit BEFORE body parsing.
    # Pass-3 review finding #18: the previous code put the throttle
    # check after FastAPI's automatic ``body: LoginBody`` parsing, so
    # any payload that crashed the parser (NaN / Infinity / overflow /
    # lone surrogates per #17, the deep-nest class per pass-2 #9)
    # returned a 5xx without ever counting toward the attacker's
    # attempt budget. Throttling first means every login POST —
    # successful, 401'd, or 400'd as malformed — costs the source
    # exactly one bucket slot (the same shared bucket as the re-verify
    # endpoints; see _enforce_throttle).
    await _enforce_throttle(request, "login")

    # ── Parse + validate body manually.
    # Pass-3 review finding #17: FastAPI's automatic ``body: LoginBody``
    # parameter delegates to stdlib json.loads, which accepts non-RFC
    # JSON literals (NaN, ±Infinity) and float overflow (1e1000 → inf).
    # Pydantic then crashed downstream and the response was 500. We
    # parse with strict callbacks here (parse_constant rejects NaN/Inf,
    # parse_float catches overflow) and treat any failure as 400 — same
    # semantic class as "wrong credentials" from the attacker's POV.
    try:
        raw = await request.body()
        data = (
            json.loads(
                raw,
                parse_constant=_reject_non_finite_json_const,
                parse_float=_reject_non_finite_json_float,
            )
            if raw else {}
        )
        body = LoginBody.model_validate(data)
        # Reject lone surrogates / other non-encodable UTF-16 codepoints
        # before they reach verify_credential's .encode() call, which
        # would otherwise raise UnicodeEncodeError → 500.
        body.username.encode("utf-8")
        body.password.encode("utf-8")
        if body.code is not None:
            body.code.encode("utf-8")
    except (ValueError, TypeError, UnicodeError, ValidationError):
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=400, detail="invalid request")

    # Verify every factor given. Any one failing fails the whole login
    # with the uniform 401 below, so no response says which part was
    # right. Argon2 runs on a worker thread (H3) so its 50–200 ms doesn't
    # freeze every PTY / WS / TTS consumer while a login is in flight.
    verified: set[str] = set()
    failed = False
    # A passkey proven in an earlier step of this sign-in (one use).
    held, key_id = passkeys.redeem(request.session.pop(PENDING_KEY, None))
    verified |= held
    if body.passkey is not None:
        # Off the loop: it writes the credentials file (counter + time)
        # under the lock a password change holds through argon2.
        proven = await asyncio.to_thread(passkeys.verify_login, request, body.passkey)
        if proven:
            verified.add(PASSKEY)
            key_id = proven
        else:
            failed = True
    cred = get_credential()
    if body.password:
        # After a passkey the account is known, so that step's form asks
        # only for the password.
        user = body.username or (cred.username if PASSKEY in verified else "")
        if await verify_credential_async(user, body.password):
            verified.add(PASSWORD)
        else:
            failed = True
    code = (body.code or "").strip()
    if code and cred.totp_secret:
        # A code is only checked when TOTP is enrolled (the login page
        # always shows the step; accounts without it leave it blank).
        if totp_verify(code):
            verified.add(CODE)
        else:
            failed = True

    cred = get_credential()
    if not failed and signin_satisfied(verified, cred):
        start_session(request.session, cred)
        return AuthStatus(
            required=True,
            authenticated=True,
            username=cred.username,
            otp_enrolled=bool(cred.totp_secret),
        )
    if not failed and PASSKEY in verified:
        request.session[PENDING_KEY] = passkeys.hold(verified, key_id)
        return AuthStatus(required=True, authenticated=False,
                          need=signin_needs(verified, cred))
    await asyncio.sleep(FAIL_DELAY_S)
    raise HTTPException(status_code=401, detail="invalid credentials")


@router.post("/api/auth/logout", response_model=AuthStatus, dependencies=[CsrfDep])
async def auth_logout(request: Request) -> AuthStatus:
    # Clearing the cookie only affects this browser; revoking the sid also
    # kills any copy of it, and closes this login's open terminal sockets.
    revoke_session(request.session)
    request.session.clear()
    from ..ws import close_stale_ws_sockets
    await close_stale_ws_sockets("signed out")
    return AuthStatus(required=True, authenticated=False, username=None)


@router.post("/api/auth/logout-all", response_model=AuthStatus,
             dependencies=[AuthDep, CsrfDep])
async def auth_logout_all(request: Request) -> AuthStatus:
    """Sign out everywhere: invalidates every session, on every device,
    without changing the password or TOTP secret."""
    ok, msg = bump_credential_version()
    if not ok:
        raise HTTPException(status_code=500, detail=msg)
    request.session.clear()
    from ..ws import close_stale_ws_sockets
    await close_stale_ws_sockets("signed out everywhere")
    # A lost device mustn't go on receiving Claude's questions as
    # notifications either. Each device turns push back on after it signs in.
    from .. import notify
    try:
        dropped = await asyncio.to_thread(notify.unsubscribe_all)
        if dropped:
            log.info("signed out everywhere: forgot %d push device(s)", dropped)
    except OSError as exc:
        log.error("signed out everywhere, but push devices couldn't be forgotten: %s", exc)
    return AuthStatus(required=True, authenticated=False, username=None)


# ─── Passkeys and sign-in methods ──────────────────────────────────────

# Session key holding a passkeys.hold() ticket between sign-in steps.
PENDING_KEY = "login_pending"


class Reauth(BaseModel):
    """Changes to how the account signs in re-check the password (and the
    code when TOTP is enrolled), as for a password change (H1): a stolen
    session alone can't add its own passkey or loosen the sign-in."""
    currentPassword: str
    code: str | None = None


class PasskeyRegisterBody(BaseModel):
    name: str = ""
    credential: dict


class PasskeyDeleteBody(Reauth):
    id: str


class SigninBody(Reauth):
    methods: list[list[str]]


async def _reverify(request: Request, body: Reauth, endpoint: str) -> None:
    await _enforce_throttle(request, endpoint)
    cred = get_credential()
    if not await verify_credential_async(cred.username, body.currentPassword):
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=401, detail="current password is wrong")
    if cred.totp_secret:
        code = (body.code or "").strip()
        if not (code and totp_verify(code)):
            await asyncio.sleep(FAIL_DELAY_S)
            raise HTTPException(status_code=401, detail="invalid code")


def _signin_state(request: Request) -> dict:
    cred = get_credential()
    try:
        here: str | None = passkeys.relying_party(request, passkeys.page_origin(request))[0]
    except passkeys.PasskeyError:
        here = None
    on = set(effective_signin(cred))
    return {
        "otp_enrolled": bool(cred.totp_secret),
        # The host passkeys are made for here; None = they can't be.
        "rp_id": here,
        "passkeys": [{"id": k.id, "name": k.name, "created": k.created,
                      "last_used": k.last_used, "rp_id": k.rp_id,
                      "backed_up": k.backed_up} for k in cred.passkeys],
        "methods": [{"factors": list(c), "enabled": c in on,
                     "usable": combo_usable(c, cred)} for c in SIGNIN_CHOICES],
    }


@router.get("/api/auth/signin", dependencies=[AuthDep, SameOriginDep])
async def signin_state(request: Request) -> dict:
    """Passkeys and the allowed sign-in combinations (Settings → Account)."""
    return _signin_state(request)


@router.post("/api/auth/signin", dependencies=[AuthDep, CsrfDep])
async def signin_update(body: SigninBody, request: Request) -> dict:
    await _reverify(request, body, "signin")
    ok, msg = await asyncio.to_thread(set_signin, body.methods)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return _signin_state(request)


@router.post("/api/auth/passkey/options", dependencies=[CsrfDep])
async def passkey_login_options(request: Request) -> dict:
    """Sign-in options with a fresh one-use challenge. Pre-auth, and
    reveals nothing: no credential list, the same for every caller."""
    try:
        return passkeys.login_options(request)
    except passkeys.PasskeyError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@router.post("/api/auth/passkey/register/options", dependencies=[AuthDep, CsrfDep])
async def passkey_register_options(body: Reauth, request: Request) -> dict:
    await _reverify(request, body, "passkey_register")
    try:
        # Off the loop: the first one saves the account's WebAuthn user id.
        return await asyncio.to_thread(
            passkeys.registration_options, request, request.session.get("sid"))
    except passkeys.PasskeyError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@router.post("/api/auth/passkey/register", dependencies=[AuthDep, CsrfDep])
async def passkey_register(body: PasskeyRegisterBody, request: Request) -> dict:
    """Finish a registration begun by /register/options in this session
    (the challenge is bound to it), so no second password check."""
    try:
        key = passkeys.finish_registration(
            request, request.session.get("sid"), body.credential, body.name)
    except passkeys.PasskeyError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    ok, msg = await asyncio.to_thread(add_passkey, key)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    log.info("passkey %r registered for %s", key.name, key.rp_id)
    return _signin_state(request)


@router.post("/api/auth/passkey/delete", dependencies=[AuthDep, CsrfDep])
async def passkey_delete(body: PasskeyDeleteBody, request: Request) -> dict:
    await _reverify(request, body, "passkey_delete")
    ok, msg = await asyncio.to_thread(remove_passkey, body.id)
    if not ok:
        raise HTTPException(status_code=404, detail=msg)
    return _signin_state(request)


# ─── TOTP (two-factor) enrollment ──────────────────────────────────────

class TotpEnrollBody(BaseModel):
    currentPassword: str


class TotpConfirmBody(BaseModel):
    # currentPassword is required so a session-stealer (XSS, shared
    # device) can't enrol their own TOTP and lock the legitimate user
    # out — without it, AuthDep alone gates this endpoint, and the
    # caller picks both the secret and the code that "verifies" it.
    currentPassword: str
    secret: str
    code: str


class TotpDisableBody(BaseModel):
    currentPassword: str
    code: str


@router.post("/api/auth/totp/enroll", dependencies=[AuthDep, CsrfDep])
async def totp_enroll(body: TotpEnrollBody, request: Request) -> dict[str, str]:
    """Generate a fresh TOTP secret and return it along with the
    otpauth:// provisioning URI for QR rendering. The secret is NOT
    persisted yet — the client must round-trip it back through
    /api/auth/totp/confirm with a working code first, which proves the
    user actually scanned the QR and their authenticator is in sync."""
    await _enforce_throttle(request, "totp_enroll")
    cred = get_credential()
    if not await verify_credential_async(cred.username, body.currentPassword):
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=401, detail="current password is wrong")
    secret = totp_generate_secret()
    uri = totp_provisioning_uri(secret, cred.username)
    # Render the QR server-side so the TOTP secret never leaves this
    # process — a third-party QR API would necessarily see the
    # otpauth:// URI (which embeds the secret).
    import qrcode
    from qrcode.image.svg import SvgPathImage
    img = qrcode.QRCode(border=2, box_size=10)
    img.add_data(uri)
    img.make(fit=True)
    svg = img.make_image(image_factory=SvgPathImage)
    buf = io.BytesIO()
    svg.save(buf)
    qr_svg = buf.getvalue().decode("utf-8")
    # Strip a possible XML prolog so the SVG renders cleanly via innerHTML.
    if qr_svg.startswith("<?xml"):
        qr_svg = qr_svg.split("?>", 1)[-1].lstrip()
    return {"secret": secret, "otpauth_uri": uri, "qr_svg": qr_svg}


@router.post("/api/auth/totp/confirm", dependencies=[AuthDep, CsrfDep])
async def totp_confirm_endpoint(body: TotpConfirmBody, request: Request) -> dict[str, bool]:
    """Validate a 6-digit code against the provided candidate secret
    BEFORE persisting it — if the user's authenticator app drifted or
    they scanned the wrong QR, we want to fail loudly here instead of
    locking them out on the next login.

    Also re-verifies the current password: without this, an attacker
    holding only a session cookie could persist a TOTP secret of their
    choosing and lock the legitimate user out.
    """
    import pyotp
    await _enforce_throttle(request, "totp_confirm")
    cred = get_credential()
    if not await verify_credential_async(cred.username, body.currentPassword):
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=401, detail="current password is wrong")
    secret = (body.secret or "").strip()
    code = (body.code or "").strip()
    if not secret or len(secret) < 16 or len(secret) > 64:
        raise HTTPException(status_code=400, detail="invalid secret")
    if not code.isdigit() or len(code) not in (6, 7, 8):
        raise HTTPException(status_code=400, detail="invalid code")
    try:
        ok = pyotp.TOTP(secret).verify(code, valid_window=1)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid secret")
    if not ok:
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=401, detail="code did not verify")
    saved, msg = set_totp_secret(secret)
    if not saved:
        raise HTTPException(status_code=500, detail=msg)
    # M2: set_totp_secret bumps cred_version, invalidating existing
    # sessions. Kick stale WS now so they don't sit on a stale auth
    # waiting for the next inbound frame to be re-evaluated.
    from ..ws import close_stale_ws_sockets
    await close_stale_ws_sockets("totp enrolled")
    return {"enrolled": True}


@router.post("/api/auth/totp/disable", dependencies=[AuthDep, CsrfDep])
async def totp_disable_endpoint(body: TotpDisableBody, request: Request) -> dict[str, bool]:
    """Disable TOTP. Requires BOTH the current password AND a valid
    current code, so a stolen session cookie alone can't unenroll
    two-factor protection (which would then let the attacker keep
    using the stolen password indefinitely)."""
    cred = get_credential()
    if not cred.totp_secret:
        return {"enrolled": False}
    await _enforce_throttle(request, "totp_disable")
    if not await verify_credential_async(cred.username, body.currentPassword):
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=401, detail="current password is wrong")
    if not totp_verify(body.code):
        await asyncio.sleep(FAIL_DELAY_S)
        raise HTTPException(status_code=401, detail="invalid code")
    saved, msg = set_totp_secret(None)
    if not saved:
        raise HTTPException(status_code=500, detail=msg)
    # M2: as above — set_totp_secret bumps cred_version, so kick stale WS.
    from ..ws import close_stale_ws_sockets
    await close_stale_ws_sockets("totp disabled")
    return {"enrolled": False}


class ChangeCredentialBody(BaseModel):
    currentPassword: str
    newUsername: str | None = None
    newPassword: str | None = None
    # TOTP code, required when 2FA is enrolled. See H1.
    code: str | None = None


@router.post("/api/auth/credentials", dependencies=[AuthDep, CsrfDep])
async def auth_change_credentials(body: ChangeCredentialBody,
                                   request: Request) -> dict[str, bool]:
    # H2: shared credential-check throttle. Without it, an attacker
    # with a stolen session cookie can brute-force the current password
    # at unmetered rate through this endpoint — the /login budget
    # protects neither the password nor the TOTP secret here.
    await _enforce_throttle(request, "change_credentials")

    # H1: when TOTP is enrolled, require a valid current code BEFORE
    # changing the password. Without this, an attacker who learned the
    # password (phishing, reuse) plus a session cookie (XSS, shared
    # device) can rotate the password to one they control, carry the
    # legitimate TOTP secret forward, bump the credential version and
    # lock the legitimate user out — exactly the scenario TOTP exists
    # to neutralise. Mirror the totp_disable_endpoint shape.
    cred = get_credential()
    if cred.totp_secret:
        code = (body.code or "").strip()
        if not (code and totp_verify(code)):
            await asyncio.sleep(FAIL_DELAY_S)
            raise HTTPException(status_code=401, detail="invalid TOTP code")

    # H3: argon2 verify+hash off the event loop.
    ok, msg = await update_credential_async(
        current_password=body.currentPassword,
        new_username=body.newUsername,
        new_password=body.newPassword,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    # Force a fresh login on the next request since credentials changed.
    request.session.clear()
    # M2: actively close every live WS whose cred_version is now stale.
    # The pong re-auth only fires on inbound frames; a passive-receive
    # attacker WS (claude is speaking, they aren't typing) would survive
    # "sign out everywhere" indefinitely otherwise.
    from ..ws import close_stale_ws_sockets
    await close_stale_ws_sockets("credentials changed")
    return {"updated": True}
