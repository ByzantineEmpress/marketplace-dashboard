"""API and page routes.

Organised into two routers:
- ``api_router`` — JSON endpoints for the front-end to consume.
- ``page_router`` — HTML page renders for the UI.

Every endpoint validates input (prevents injection) and returns
structured JSON so the client can handle errors gracefully.
"""

from datetime import datetime, timedelta
import asyncio
import secrets
import time
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Request, Depends, HTTPException, UploadFile, File
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from src.auth_passwords import (
    MIN_PASSWORD_LENGTH,
    hash_password,
    validate_password_strength,
    verify_password,
)
from src.email_verification import (
    MAX_VERIFICATION_SENDS,
    VERIFICATION_TTL_MINUTES,
    new_token,
    token_fingerprint,
)
from src import mailer, storage
from src import oauth_pkce
from src import auth_sessions as _sessions
from src.adapters.base import callback_kwargs
from src.database import SessionLocal, new_invite_code
from src.models import (
    AuthSession,
    Listing,
    PendingSignup,
    RateLimitEvent,
    Team,
    TeamJoinRequest,
    TeamMembership,
    User,
)
from src.config import config, persist_env

from jinja2.ext import Extension
from jinja2 import nodes

class CsrfTokenExtension(Extension):
    """Jinja2 extension providing Django-compatible {% csrf_token %} tag support."""
    tags = {"csrf_token"}

    def parse(self, parser):
        lineno = next(parser.stream).lineno
        call = self.call_method("_render_csrf", [nodes.ContextReference()], lineno=lineno)
        return nodes.Output([nodes.MarkSafe(call)]).set_lineno(lineno)

    def _render_csrf(self, context):
        token = context.get("csrf_token", "")
        return f'<input type="hidden" name="csrf_token" value="{token}">'

# Templates
templates = Jinja2Templates(directory="templates")
templates.env.add_extension(CsrfTokenExtension)

# ------------------------------------------------------------------ #
#  Database helper — every route that needs a DB gets one.
# ------------------------------------------------------------------ #

def get_db():
    """Yield a single DB session for the duration of a request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# ------------------------------------------------------------------ #
#  AUTH helper — session-based auth, backed by the database.        #
# ------------------------------------------------------------------ #

def get_current_user(request: Request):
    """Resolve the auth cookie to the signed-in user (or None).

    Sessions live in the ``auth_sessions`` table — a server restart
    doesn't log anyone out, and the token doubles as a lookup key for
    Teams (which teams does this person belong to?). Returns a plain
    dict so it's safe to use after the DB session is closed.
    """
    token = request.cookies.get("auth_token")
    if not token or len(token) != 64:
        return None
    db = SessionLocal()
    try:
        # Only a hash is stored, so the lookup hashes what was presented. A row
        # written before that change is matched and upgraded in passing.
        row = _sessions.find(db, token)
        if not row or row.expires_at < datetime.utcnow():
            return None
        user = db.query(User).filter(User.id == row.user_id).first()
        if not user:
            return None
        team_ids = [
            m.team_id
            for m in db.query(TeamMembership).filter(TeamMembership.user_id == user.id)
        ]
        return {**user.to_dict(), "team_ids": team_ids}
    finally:
        db.close()


def require_auth(request: Request):
    """Return the signed-in user (dict), or None if the cookie is invalid."""
    return get_current_user(request)


def check_auth(request: Request):
    """FastAPI dependency — raises 401 if not signed in; returns the user."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def check_admin(request: Request):
    """FastAPI dependency — raises 403 if user lacks admin privileges; returns user."""
    user = check_auth(request)
    is_admin = (
        user.get("provider") == "local"
        or user.get("email") == f"{config.ADMIN_USERNAME}@local"
        or user.get("is_admin") is True
        or (config.GOOGLE_DEV_MODE and user.get("email") == "alex.rivera@gmail.com")
    )
    if not is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return user


def _ensure_admin_team_membership(db: Session, user):
    """Make sure the local administrator has an owned team."""
    team = db.query(Team).filter(Team.name == "Default Team").first()
    if team is None:
        import secrets
        team = Team(name="Default Team", invite_code=_new_invite_code(),
                    created_by_email=f"{config.ADMIN_USERNAME}@local".lower())
        db.add(team)
        db.flush()
    already = (
        db.query(TeamMembership)
        .filter(TeamMembership.team_id == team.id, TeamMembership.user_id == user.id)
        .first()
    )
    if already is None:
        db.add(TeamMembership(team_id=team.id, user_id=user.id, role="owner"))


def _new_invite_code() -> str:
    """Generate a team invite code with full cryptographic entropy.

    16 bytes from ``secrets`` (a CSPRNG) = 128 bits, rendered as 22 URL-safe
    characters. That is far beyond guessing range: even at a million requests
    per second the expected search is ~10^22 years, so the code alone is a
    sufficient bearer credential for joining a team.

    All invite-code creation goes through here so the strength can never
    silently regress in one call site but not another.
    """
    return new_invite_code()


# Minimum acceptable invite-code length. Codes are 22 chars; anything shorter
# is treated as invalid without a database lookup, so a legacy or hand-made
# short code can never be matched — and there is nothing to brute-force.
INVITE_CODE_MIN_LENGTH = 20


def _looks_like_invite_code(code) -> bool:
    """Cheap structural pre-check for an invite code (no DB access)."""
    return isinstance(code, str) and len(code) >= INVITE_CODE_MIN_LENGTH


# How long an unauthenticated visitor's invite is remembered in the
# ``pending_invite`` cookie before it is discarded.
PENDING_INVITE_MAX_AGE_S = 15 * 60


def _process_pending_invite(db: Session, user, invite_code: str):
    """If an invite_code is provided, add user to that team as a member."""
    if not _looks_like_invite_code(invite_code):
        return None
    team = db.query(Team).filter(Team.invite_code == invite_code).first()
    if team:
        exists = db.query(TeamMembership).filter(
            TeamMembership.team_id == team.id,
            TeamMembership.user_id == user.id,
        ).first()
        if not exists:
            db.add(TeamMembership(team_id=team.id, user_id=user.id, role="member"))
            db.flush()
        return team
    return None


def _ensure_user_tenant_membership(db: Session, user, pending_invite: str = ""):
    """Ensure a user has an isolated workspace/team.

    1. If user has a valid pending invite code, join that invited team as a member.
    2. If the user already belongs to at least one team, keep their existing teams.
    3. If the user belongs to no teams and has no invite, create a dedicated
       personal tenant workspace (e.g. "{User's Name}'s Workspace"), where they
       are the sole OWNER.

    This guarantees strict tenant isolation: no new user ever gets dumped
    into another tenant's or the global admin's team!
    """
    if pending_invite:
        joined_team = _process_pending_invite(db, user, pending_invite)
        if joined_team:
            return joined_team

    # Check if user already belongs to any team
    existing_membership = db.query(TeamMembership).filter(TeamMembership.user_id == user.id).first()
    if existing_membership:
        return db.get(Team, existing_membership.team_id)

    # Brand-new tenant: create their own private workspace with a unique name
    import secrets
    base_name = f"{user.name}'s Workspace" if user.name else "My Workspace"
    ws_name = base_name
    counter = 1
    while db.query(Team).filter(Team.name == ws_name).first():
        ws_name = f"{base_name} ({secrets.token_hex(2)})"
        counter += 1
        if counter > 5:
            ws_name = f"{base_name} {secrets.token_hex(4)}"
            break

    new_team = Team(
        name=ws_name,
        invite_code=_new_invite_code(),
        created_by_email=(user.email or "").lower() or None,
    )
    db.add(new_team)
    db.flush()
    db.add(TeamMembership(team_id=new_team.id, user_id=user.id, role="owner"))
    return new_team

def _safe_relative_url(url: str, default: str = "/dashboard") -> str:
    """Ensure a URL is strictly a relative path on the same host to prevent open redirects."""
    if not url or not url.startswith("/") or url.startswith("//") or "://" in url or "\\" in url:
        return default
    return url


# ------------------------------------------------------------------ #
#  PAGE ROUTER — HTML pages served by Jinja2 templates.
# ------------------------------------------------------------------ #

page_router = APIRouter()

@page_router.get("/privacy")
async def privacy_page(request: Request):
    """Public privacy policy.

    eBay requires a privacy policy URL for any application using User tokens,
    and the app stores account details, marketplace tokens and synced inventory,
    so it should be readable without signing in.
    """
    return templates.TemplateResponse(
        request=request,
        name="privacy.html",
        context={
            "active": "",
            # Only shown when actually configured, so no address is invented.
            "contact_email": (config.MAIL_FROM or "").strip(),
            "last_updated": "2026-09-29",
        },
    )


@page_router.get("/login")
async def login_page(request: Request):
    """Login page — POSTs to /api/auth/login."""
    import secrets
    error = request.query_params.get("error", "")
    invited_to = request.query_params.get("invited_to", "")
    csrf_token = secrets.token_hex(16)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "error": error,
            "invited_to": invited_to,
            "verified": request.query_params.get("verified") == "1",
            "verified_email": request.query_params.get("email", ""),
            "deleted": request.query_params.get("deleted") == "1",
            "google_enabled": bool(config.GOOGLE_CLIENT_ID or config.GOOGLE_DEV_MODE),
            "csrf_token": csrf_token,
        },
    )


@page_router.get("/signup")
async def signup_page(request: Request):
    """Self-serve account creation (email + password).

    Mirrors the Google path: signing up creates an account with no team, and
    /onboarding then asks whether to start a workspace or request to join one.
    """
    import secrets
    return templates.TemplateResponse(
        request=request,
        name="signup.html",
        context={
            "error": request.query_params.get("error", ""),
            "invited_to": request.query_params.get("invited_to", ""),
            "google_enabled": bool(config.GOOGLE_CLIENT_ID or config.GOOGLE_DEV_MODE),
            "csrf_token": secrets.token_hex(16),
            "min_password_length": MIN_PASSWORD_LENGTH,
        },
    )


@page_router.get("/join/{invite_code}")
async def join_team_page(invite_code: str, request: Request, db: Session = Depends(get_db)):
    """Accept a shareable team invite link."""
    if not _looks_like_invite_code(invite_code):
        return RedirectResponse(url="/login?error=Invalid+or+expired+team+invite+link", status_code=302)
    team = db.query(Team).filter(Team.invite_code == invite_code).first()
    if not team:
        return RedirectResponse(url="/login?error=Invalid+or+expired+team+invite+link", status_code=302)

    current_user = get_current_user(request)
    if current_user:
        exists = db.query(TeamMembership).filter(
            TeamMembership.team_id == team.id,
            TeamMembership.user_id == current_user["id"],
        ).first()
        if not exists:
            db.add(TeamMembership(team_id=team.id, user_id=current_user["id"], role="member"))
            db.commit()
        dest = _safe_relative_url(f"/dashboard?team={int(team.id)}")
        return RedirectResponse(url=dest, status_code=302)

    # User is not logged in: store invite in cookie and prompt sign in.
    # 15 minutes is enough to finish a sign-in (including the Google round
    # trip) but keeps the window in which a forgotten cookie could silently
    # attach a later sign-in to this team as short as practical.
    safe_invited_to = quote(str(team.name)[:50], safe="")
    dest = _safe_relative_url(f"/login?invited_to={safe_invited_to}", default="/login")
    response = RedirectResponse(url=dest, status_code=302)
    response.set_cookie(
        key="pending_invite",
        value=invite_code,
        httponly=True,
        samesite="lax",
        max_age=PENDING_INVITE_MAX_AGE_S,
        secure=config.REQUIRE_HTTPS,
    )
    return response

@page_router.get("/dashboard")
async def dashboard_page(request: Request):
    """Main dashboard — shows the user's team listings."""
    user = require_auth(request)
    if not user:
        return RedirectResponse(url="/login?error=auth_required")
    is_admin = (
        user.get("provider") == "local"
        or user.get("email") == f"{config.ADMIN_USERNAME}@local"
        or user.get("is_admin") is True
        or (config.GOOGLE_DEV_MODE and user.get("email") == "alex.rivera@gmail.com")
    )
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={"identity": user["name"], "is_admin": is_admin, "active": "dashboard"},
    )

@page_router.get("/books")
async def books_page(request: Request):
    """List a book on eBay: photograph it, check it, create the draft."""
    user = require_auth(request)
    if not user:
        return RedirectResponse(url="/login?error=auth_required")
    # The package presets come from the adapter, not from a copy in the template:
    # the page pre-fills from them and the server falls back to them, and two
    # sources for "what does a paperback weigh" would drift.
    from src.adapters import get_adapter

    return templates.TemplateResponse(
        request=request,
        name="books.html",
        context={"identity": user["name"], "active": "sell-book",
                 "title": "List a Book",
                 "package_presets": get_adapter("ebay").BOOK_PACKAGE_PRESETS},
    )


@page_router.get("/books/drafts")
async def book_drafts_page(request: Request):
    """The seller's unpublished eBay offers.

    eBay's own drafts page does not list offers created through the Inventory API,
    which is why this page exists: without it a draft is invisible until it is
    published, and there is nowhere to review it.
    """
    user = require_auth(request)
    if not user:
        return RedirectResponse(url="/login?error=auth_required")
    return templates.TemplateResponse(
        request=request,
        name="book_drafts.html",
        context={"identity": user["name"], "active": "drafts",
                 "title": "Book Drafts"},
    )


@page_router.get("/books/drafts/{offer_id}")
async def book_draft_edit_page(request: Request, offer_id: str):
    """Edit one draft. Nothing here publishes; that is a separate, deliberate act."""
    user = require_auth(request)
    if not user:
        return RedirectResponse(url="/login?error=auth_required")
    return templates.TemplateResponse(
        request=request,
        name="book_draft_edit.html",
        context={"identity": user["name"], "active": "drafts",
                 "title": "Edit Draft", "offer_id": offer_id},
    )


@page_router.get("/marketplace-settings")
async def marketplace_settings_page(request: Request):
    """Per-user page for linking the caller's own marketplace accounts.

    Deliberately NOT behind check_admin. Every signed-in user links their own
    accounts; sending them to the admin page was the original bug.
    """
    user = require_auth(request)
    if not user:
        return RedirectResponse(url="/login?error=auth_required")
    return templates.TemplateResponse(
        request=request,
        name="marketplace_settings.html",
        context={"identity": user["name"], "is_admin": bool(user.get("is_admin")), "active": "marketplace"},
    )


@page_router.get("/admin")
async def admin_page(request: Request):
    """Admin settings page — manage API keys, refresh listings."""
    user = require_auth(request)
    if not user:
        return RedirectResponse(url="/login?error=auth_required")
    is_admin = (
        user.get("provider") == "local"
        or user.get("email") == f"{config.ADMIN_USERNAME}@local"
        or user.get("is_admin") is True
        or (config.GOOGLE_DEV_MODE and user.get("email") == "alex.rivera@gmail.com")
    )
    if not is_admin:
        return RedirectResponse(url="/dashboard?error=admin_privileges_required")
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={"identity": user["name"], "is_admin": True, "active": "admin"},
    )

# -- Google sign-in (OAuth 2.0 / OpenID Connect) --

@page_router.get("/auth/google")
async def google_login_start(request: Request):
    """Send the browser to Google's account-picker / consent screen."""
    force_live = request.query_params.get("live") == "1"
    force_dev = request.query_params.get("dev") == "1"

    if config.GOOGLE_DEV_MODE:
        if force_dev or not force_live:
            return RedirectResponse(url="/auth/google/dev-picker", status_code=302)
    elif force_dev:
        return RedirectResponse(url="/login?error=Google+dev+mode+is+disabled", status_code=303)

    if not config.GOOGLE_CLIENT_ID:
        return RedirectResponse(
            url="/login?error=Google+sign-in+is+not+configured+yet", status_code=302
        )

    if not force_live and "dummy" in config.GOOGLE_CLIENT_ID.lower():
        if config.GOOGLE_DEV_MODE:
            return RedirectResponse(url="/auth/google/dev-picker", status_code=302)
        return RedirectResponse(url="/login?error=Google+client+id+not+configured", status_code=303)
    import secrets

    # One-time random token: proves the callback came from our own redirect
    # (CSRF protection). Stored in a short-lived cookie, checked on return.
    state = secrets.token_urlsafe(16)
    url = (
        "https://accounts.google.com/o/oauth2/v2/auth?"
        "client_id=" + quote(config.GOOGLE_CLIENT_ID)
        + "&redirect_uri=" + quote(f"{config.APP_BASE_URL}/auth/google/callback")
        + "&response_type=code"
        + "&scope=" + quote("openid email profile")
        + "&state=" + quote(state)
        + "&prompt=select_account"
    )
    response = RedirectResponse(url=url, status_code=302)
    # Lax (not strict): the cookie must be sent back when Google navigates
    # the browser to our callback URL, which is a cross-site top-level GET.
    response.set_cookie(
        key="google_oauth_state", value=state,
        httponly=True, samesite="lax", max_age=600,
        secure=config.REQUIRE_HTTPS,
    )
    return response


@page_router.get("/auth/google/dev-picker")
async def google_dev_picker(request: Request):
    """Local development/testing Google Account picker."""
    if not config.GOOGLE_DEV_MODE:
        raise HTTPException(status_code=403, detail="Google dev mode is disabled")
    import secrets
    error = request.query_params.get("error", "")
    csrf_token = secrets.token_hex(16)
    return templates.TemplateResponse(
        request=request,
        name="google_dev_picker.html",
        context={"error": error, "csrf_token": csrf_token},
    )


@page_router.post("/auth/google/dev-login")
async def google_dev_login(request: Request):
    """Simulate Google OAuth callback for local development."""
    if not config.GOOGLE_DEV_MODE or config.REQUIRE_HTTPS:
        raise HTTPException(status_code=403, detail="Google dev mode is disabled")
    form = await request.form()
    email = (form.get("email") or "").strip().lower()
    name = (form.get("name") or "").strip() or email.split("@")[0].capitalize()

    if not email or "@" not in email:
        return RedirectResponse(url="/auth/google/dev-picker?error=Please+provide+a+valid+email", status_code=303)

    allowed = [e.strip().lower() for e in config.GOOGLE_ALLOWED_EMAILS if e.strip()]
    if allowed and email not in allowed:
        return RedirectResponse(
            url=f"/auth/google/dev-picker?error=Google+account+{quote(email)}+is+not+allowed+to+sign+in+here",
            status_code=303,
        )

    import secrets
    token = secrets.token_urlsafe(48)  # 64 chars
    is_admin = form.get("is_admin") == "1" or email == "alex.rivera@gmail.com"

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if user is None:
            user = User(email=email, name=name, provider="google", is_admin=is_admin)
            db.add(user)
            db.flush()
        else:
            if name:
                user.name = name
            if is_admin:
                user.is_admin = True
        pending_invite = request.cookies.get("pending_invite", "")
        # Same routing rule as the real Google callback, so the simulator
        # cannot drift from production behaviour.
        dest = _resolve_signin_destination(db, user, pending_invite)
        db.add(AuthSession(token=_sessions.hash_token(token), user_id=user.id, expires_at=datetime.utcnow() + timedelta(days=7)))
        db.commit()
    finally:
        db.close()

    response = RedirectResponse(url=dest, status_code=303)
    response.set_cookie(
        key="auth_token",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=86400 * 7,
        secure=config.REQUIRE_HTTPS,
    )
    if request.cookies.get("pending_invite"):
        response.delete_cookie("pending_invite")
    return response


@page_router.get("/auth/google/callback")
async def google_login_callback(request: Request):
    """Google redirects back here with ?code=...&state=..."""
    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    error = request.query_params.get("error", "")
    state_cookie = request.cookies.get("google_oauth_state", "")

    def fail(message: str):
        response = RedirectResponse(url=f"/login?error={quote(message)}", status_code=303)
        response.delete_cookie("google_oauth_state")
        return response

    if error:
        return fail(f"Google returned an error: {error}")
    if not code:
        return fail("No authorisation code received from Google")
    if not state_cookie or not secrets.compare_digest(state, state_cookie):
        return fail("Security state mismatch — please try signing in again")

    # 1. Exchange the one-time code for an access token.
    redirect_uri = f"{config.APP_BASE_URL}/auth/google/callback"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            token_resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": config.GOOGLE_CLIENT_ID,
                    "client_secret": config.GOOGLE_CLIENT_SECRET,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
    except httpx.HTTPError as exc:
        return fail(f"Could not reach Google: {exc}")

    if token_resp.status_code != 200:
        return fail(f"Google token exchange failed (HTTP {token_resp.status_code})")
    access_token = token_resp.json().get("access_token", "")
    if not access_token:
        return fail("Google did not return an access token")

    # 2. Fetch the signed-in user's profile.
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            info_resp = await client.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as exc:
        return fail(f"Could not fetch Google profile: {exc}")

    if info_resp.status_code != 200:
        return fail(f"Could not fetch Google profile (HTTP {info_resp.status_code})")

    info = info_resp.json()
    email = (info.get("email") or "").strip().lower()
    if not email:
        return fail("Google profile has no email address")
    if not info.get("email_verified", False):
        return fail("Email address is not verified on that Google account")

    allowed = [e.strip().lower() for e in config.GOOGLE_ALLOWED_EMAILS if e.strip()]
    if allowed and email not in allowed:
        return fail(f"Google account {email} is not allowed to sign in here")

    # 3. Success: find-or-create the user, make sure they're in the
    # shared (default) team, then issue a database-stored session —
    # exactly like the password login does.
    token = secrets.token_urlsafe(48)  # exactly 64 chars — matches require_auth()
    name = info.get("name") or email

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if user is None:
            user = User(email=email, name=name, provider="google")
            db.add(user)
            db.flush()
        else:
            user.name = name  # keep the display name up to date
        pending_invite = request.cookies.get("pending_invite", "")
        dest = _resolve_signin_destination(db, user, pending_invite)
        db.add(AuthSession(token=_sessions.hash_token(token), user_id=user.id, expires_at=datetime.utcnow() + timedelta(days=7)))
        db.commit()
    finally:
        db.close()
    response = RedirectResponse(url=dest, status_code=303)
    response.set_cookie(
        key="auth_token", value=token,
        # Lax (not strict): this cookie is set on a response to a navigation
        # arriving from accounts.google.com. With SameSite=Strict the browser
        # withholds it on the immediately following /dashboard request, so the
        # user bounces straight back to /login?error=auth_required.
        httponly=True, samesite="lax", max_age=86400 * 7,
        secure=config.REQUIRE_HTTPS,
    )
    response.delete_cookie("google_oauth_state")
    if request.cookies.get("pending_invite"):
        response.delete_cookie("pending_invite")
    return response


def _resolve_signin_destination(db: Session, user, pending_invite: str = "") -> str:
    """Decide where a freshly signed-in user should land.

    Single source of truth for both the real Google callback and the local
    dev-login simulator, so the two cannot drift apart:

    * an invited user joins that team (explicit invite link);
    * a user who already belongs to a team goes to the dashboard;
    * a genuinely new account goes to /onboarding, where they choose between
      their own private workspace and asking to join someone else's team.

    Returns the destination path. Membership changes are flushed, not
    committed — the caller owns the transaction.
    """
    if pending_invite:
        joined_team = _ensure_user_tenant_membership(db, user, pending_invite)
        if joined_team is not None:
            return _safe_relative_url(f"/dashboard?team={int(joined_team.id)}")

    has_team = (
        db.query(TeamMembership)
        .filter(TeamMembership.user_id == user.id)
        .first()
        is not None
    )
    return "/dashboard" if has_team else "/onboarding"


# -- Onboarding: new accounts pick a team instead of being auto-enrolled --

@page_router.get("/onboarding")
async def onboarding_page(request: Request):
    """First-run chooser for a brand-new account.

    A new sign-in deliberately gets *no* team: they either create their own
    private workspace or ask to join someone else's. Anyone who already
    belongs to a team is sent straight to the dashboard.
    """
    user = require_auth(request)
    if not user:
        return RedirectResponse(url="/login?error=auth_required", status_code=302)
    if user.get("team_ids"):
        return RedirectResponse(url="/dashboard", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="onboarding.html",
        context={
            "identity": user["name"],
            "is_admin": bool(user.get("is_admin")),
            "active": "",
            "description_max": DESCRIPTION_MAX_LENGTH,
            "error": request.query_params.get("error", ""),
        },
    )


# ------------------------------------------------------------------ #
#  API ROUTER — JSON endpoints consumed by the JS front-end.
# ------------------------------------------------------------------ #

api_router = APIRouter()

# -- Auth --

LOGIN_ATTEMPTS = {}  # ip -> list of timestamps
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 60

def _is_rate_limited(ip: str) -> bool:
    now = time.time()
    attempts = LOGIN_ATTEMPTS.get(ip, [])
    valid = [t for t in attempts if now - t < LOGIN_WINDOW_SECONDS]
    LOGIN_ATTEMPTS[ip] = valid
    return len(valid) >= LOGIN_MAX_ATTEMPTS

def _record_failed_attempt(ip: str):
    now = time.time()
    attempts = LOGIN_ATTEMPTS.get(ip, [])
    attempts.append(now)
    LOGIN_ATTEMPTS[ip] = attempts


# ------------------------------------------------------------------ #
#  Rate limiting for team join requests.
#
#  Join requests are the one place an authenticated stranger can cause
#  something to appear in front of another user, so they are limited on
#  four independent axes. Each axis is checked before anything is written;
#  exceeding any one of them refuses the request.
#
#  NOTE: counters live in the database (rate_limit_events), not in process
#  memory. An in-memory counter is per-worker, so running N uvicorn workers
#  would silently multiply every limit by N. Persisting them keeps the limits
#  honest no matter how many workers or containers are running.
#
#  SQLite serialises writers, so each check is one small transaction. At this
#  app's scale that is negligible; if it ever isn't, swap this module's two
#  functions for Redis and nothing else needs to change.
# ------------------------------------------------------------------ #

# (label, max events, window seconds) — the window is also the cooldown.
RATE_LIMITS = {
    "user_burst": (1, 10 * 60),          # one attempt per 10 minutes
    "user_daily": (5, 24 * 60 * 60),     # 5 per day per account
    "team_hourly": (3, 60 * 60),         # 3 per hour per target team
    "team_daily": (10, 24 * 60 * 60),    # 10 per day per target team
    "ip_daily": (10, 24 * 60 * 60),      # 10 per day per source address
    "global_daily": (200, 24 * 60 * 60),  # ceiling for the whole instance

    # Self-serve signup. Creating an account is cheap for us but expensive in
    # bcrypt CPU, and it is the front door to the whole app, so it is capped
    # per source address and overall.
    "signup_ip_hourly": (3, 60 * 60),         # 3 signups per hour per IP
    "signup_ip_daily": (10, 24 * 60 * 60),    # 10 per day per IP
    "signup_global_daily": (50, 24 * 60 * 60),  # 50 per day for the instance

    # Resending a confirmation mail is an amplifier aimed at a third party's
    # inbox, so it is capped per address as well as per source.
    "resend_email_hourly": (3, 60 * 60),
    "resend_ip_hourly": (5, 60 * 60),
}

# Longest window in RATE_LIMITS; anything older is pruned on each write.
_RATE_MAX_WINDOW_S = max(window for _, window in RATE_LIMITS.values())

# Kept so existing tests that call `_RATE_BUCKETS.clear()` keep working; the
# real counters now live in the database (see _rate_prune()).
_RATE_BUCKETS: dict[str, list[float]] = {}


def _rate_check(key: str, limit: str, db: Session | None = None) -> bool:
    """Record an event for ``key`` if it is within the named limit.

    Returns True when allowed (and records it), False when the limit is hit.
    """
    max_events, window = RATE_LIMITS[limit]
    bucket = f"{limit}:{key}"
    cutoff = datetime.utcnow() - timedelta(seconds=window)

    own_session = db is None
    session = None
    try:
        session = db if db is not None else SessionLocal()
        # Prune expired rows opportunistically so the table stays small.
        session.query(RateLimitEvent).filter(
            RateLimitEvent.created_at < datetime.utcnow() - timedelta(seconds=_RATE_MAX_WINDOW_S)
        ).delete(synchronize_session=False)

        used = (
            session.query(RateLimitEvent)
            .filter(RateLimitEvent.bucket == bucket, RateLimitEvent.created_at >= cutoff)
            .count()
        )
        if used >= max_events:
            session.commit()
            return False

        session.add(RateLimitEvent(bucket=bucket, created_at=datetime.utcnow()))
        session.commit()
        return True
    except Exception:
        # Never let a limiter failure take down login/signup. Fail open, but
        # say so in the log rather than silently. Note `session` may still be
        # None here if even opening the session failed.
        if session is not None:
            try:
                session.rollback()
            except Exception:
                pass
        print(f"[ratelimit] check failed for {bucket!r}; allowing request")
        return True
    finally:
        if own_session and session is not None:
            try:
                session.close()
            except Exception:
                pass


def _rate_retry_after(key: str, limit: str) -> int:
    """Seconds until this key may act again (for the error message)."""
    max_events, window = RATE_LIMITS[limit]
    bucket = f"{limit}:{key}"
    cutoff = datetime.utcnow() - timedelta(seconds=window)
    session = None
    try:
        session = SessionLocal()
        oldest = (
            session.query(RateLimitEvent.created_at)
            .filter(RateLimitEvent.bucket == bucket, RateLimitEvent.created_at >= cutoff)
            .order_by(RateLimitEvent.created_at.asc())
            .first()
        )
    except Exception:
        return 0
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
    if not oldest or oldest[0] is None:
        return 0
    elapsed = (datetime.utcnow() - oldest[0]).total_seconds()
    return max(1, int(window - elapsed))


def _rate_prune() -> int:
    """Delete every recorded event. Used by tests and maintenance."""
    session = SessionLocal()
    try:
        removed = session.query(RateLimitEvent).delete(synchronize_session=False)
        session.commit()
        return removed
    finally:
        session.close()


def _is_trusted_proxy(peer_host: str) -> bool:
    """Return True if ``peer_host`` is allowed to supply forwarding headers."""
    import ipaddress

    if not peer_host:
        return False
    # Starlette TestClient uses "testclient" as client.host when REQUIRE_HTTPS is off.
    if peer_host == "testclient" and not config.REQUIRE_HTTPS:
        return True
    trusted = config.TRUSTED_PROXY_IPS or []
    for entry in trusted:
        entry_s = str(entry).strip()
        if not entry_s:
            continue
        if peer_host == entry_s:
            return True
        try:
            net = ipaddress.ip_network(entry_s, strict=False)
            if ipaddress.ip_address(peer_host) in net:
                return True
        except ValueError:
            continue
    return False


def client_ip(request: Request) -> str:
    """Best available client address, honouring forwarding headers ONLY when
    the direct TCP peer is in ``TRUSTED_PROXY_IPS``.

    Prevents rate-limit bypass via forged ``CF-Connecting-IP`` or
    ``X-Forwarded-For`` headers if anything reaches the origin directly.
    """
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted_proxy(peer):
        return peer

    cf_ip = request.headers.get("cf-connecting-ip", "").strip()
    if cf_ip:
        return cf_ip
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        # Walk right-to-left skipping trusted proxies to find the first
        # untrusted hop (prevents client-prepended spoofed entries).
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        for hop in reversed(hops):
            if not _is_trusted_proxy(hop):
                return hop
        if hops:
            return hops[0]
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        return real_ip
    return peer


# Free-text limits for a join request description.
DESCRIPTION_MAX_LENGTH = 300
DESCRIPTION_MIN_LENGTH = 3


def _sanitize_description(raw) -> str:
    """Return a safe one-line description, or "" if unusable.

    Deliberately strict — this text is stored and later displayed to another
    user (the team owner):

    * non-strings are coerced, never trusted as objects;
    * control characters (including NUL, CR, LF and tabs) are stripped so the
      value cannot forge log lines or break out of the UI element;
    * angle brackets are removed so no markup — script, img, svg — survives to
      the stored value even before Jinja's autoescaping is applied;
    * the result is collapsed to a single spaced line and hard-truncated.
    """
    if not isinstance(raw, str):
        return ""
    # Drop C0/C1 control characters and DEL.
    cleaned = "".join(ch for ch in raw if ch.isprintable() and ch not in "\r\n\t")
    # Remove markup delimiters entirely rather than relying on escaping alone.
    cleaned = cleaned.replace("<", "").replace(">", "")
    # Collapse runs of whitespace into single spaces.
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > DESCRIPTION_MAX_LENGTH:
        cleaned = cleaned[:DESCRIPTION_MAX_LENGTH].rstrip()
    return cleaned


def _authenticate_credentials(db, username: str, password: str):
    """Resolve a username/password attempt to a User, or None.

    Two kinds of account can sign in this way:

    * the bootstrap administrator from .env (ADMIN_USERNAME / ADMIN_PASSWORD,
      stored as provider "local"), and
    * a self-serve account created at /signup (provider "password"), which
      matches on **email** and is verified against its bcrypt hash.

    Google accounts are deliberately not reachable here — a password cannot
    be set on an account whose identity was proven by Google.
    """
    import hmac

    # --- 1. bootstrap administrator ---
    if hmac.compare_digest(username, config.ADMIN_USERNAME.strip()) and \
            hmac.compare_digest(password, config.ADMIN_PASSWORD):
        admin = db.query(User).filter(User.provider == "local").first()
        if admin is None:
            admin = User(
                email=f"{config.ADMIN_USERNAME}@local",
                name=username,
                provider="local",
                is_admin=True,
            )
            db.add(admin)
            db.flush()
        else:
            admin.is_admin = True
        return admin

    # --- 2. self-serve password account ---
    if not username or not password:
        return None
    candidate = (
        db.query(User)
        .filter(User.email == username.lower(), User.provider == "password")
        .first()
    )
    if candidate is None:
        # Spend roughly the same time as a real Argon2id check so the response
        # does not reveal whether the address exists.
        verify_password(
            password,
            "$argon2id$v=19$m=65536,t=3,p=4$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        )
        return None
    if verify_password(password, candidate.password_hash or ""):
        from src.auth_passwords import hash_password, needs_rehash
        if needs_rehash(candidate.password_hash or ""):
            candidate.password_hash = hash_password(password)
        return candidate
    return None


@api_router.post("/auth/login")
async def login(request: Request):
    """Authenticate a local account.

    Accepts BOTH JSON bodies (API clients) and classic HTML form posts
    (the login page) — the form has no way to send JSON.
    Protected with rate limiting and constant-time password check.
    """
    peer_ip = client_ip(request)
    content_type = request.headers.get("content-type", "")
    is_json = "application/json" in content_type

    if _is_rate_limited(peer_ip):
        if not is_json:
            return RedirectResponse(url="/login?error=Too+many+failed+attempts.+Please+wait+60+seconds", status_code=303)
        return JSONResponse(status_code=429, content={"ok": False, "error": "Too many failed login attempts. Please wait 60 seconds."})

    try:
        body = await request.json() if is_json else dict(await request.form())
    except Exception:
        body = {}

    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    acct_bucket = f"acct:{username.lower()}" if username else ""

    if acct_bucket and _is_rate_limited(acct_bucket):
        if not is_json:
            return RedirectResponse(url="/login?error=Too+many+failed+attempts.+Please+wait+60+seconds", status_code=303)
        return JSONResponse(status_code=429, content={"ok": False, "error": "Too many failed login attempts. Please wait 60 seconds."})

    db = SessionLocal()
    try:
        user = _authenticate_credentials(db, username, password)
        if user is None:
            _record_failed_attempt(peer_ip)
            if acct_bucket:
                _record_failed_attempt(acct_bucket)
            if not is_json:
                # Deliberately generic about *which* part was wrong (that would
                # leak whether an address is registered), but point at the two
                # things people actually get wrong.
                return RedirectResponse(
                    url="/login?error=That+email+address+and+password+didn%27t+match"
                        "+an+account.+If+you+signed+up+with+Google%2C+use+the"
                        "+Google+button+below.",
                    status_code=303,
                )
            return JSONResponse(status_code=401, content={"ok": False, "error": "Invalid credentials"})

        # Only clear the per-account bucket on success — never clear the IP
        # bucket, otherwise an attacker can reset their IP throttle by logging
        # into their own account between victim guesses.
        if acct_bucket:
            LOGIN_ATTEMPTS.pop(acct_bucket, None)
        token = secrets.token_urlsafe(48)  # exactly 64 chars — matches require_auth()

        # The bootstrap admin signs in with a username, not an email, and must
        # always own its team. Self-serve accounts go through the same routing
        # as a Google sign-in.
        if user.provider == "local":
            _ensure_admin_team_membership(db, user)
            already_has_team = True
        else:
            already_has_team = (
                db.query(TeamMembership)
                .filter(TeamMembership.user_id == user.id)
                .first()
                is not None
            )

        if already_has_team:
            joined = _process_pending_invite(
                db, user, request.cookies.get("pending_invite", ""))
            dest = (
                _safe_relative_url(f"/dashboard?team={int(joined.id)}")
                if joined is not None
                else "/dashboard"
            )
        else:
            dest = _resolve_signin_destination(
                db, user, request.cookies.get("pending_invite", ""))

        db.add(AuthSession(
            token=_sessions.hash_token(token),
            user_id=user.id,
            expires_at=datetime.utcnow() + timedelta(days=7),
        ))
        db.commit()
    finally:
        db.close()

    response = (
        RedirectResponse(url=dest, status_code=303)
        if not is_json
        else JSONResponse(content={"ok": True})
    )
    # SameSite=lax (not strict): the cookie is set on a response to a
    # navigation that may have arrived cross-site, and strict would withhold
    # it on the very next request.
    response.set_cookie(
        key="auth_token",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=86400 * 7,  # 7 days
        secure=config.REQUIRE_HTTPS,
    )
    if request.cookies.get("pending_invite"):
        response.delete_cookie("pending_invite")
    return response


@api_router.post("/auth/signup")
async def signup(request: Request):
    """Create a self-serve account with an email address and password.

    The new account is deliberately given NO team: like the Google flow, it is
    routed to /onboarding to choose between its own workspace and asking to
    join an existing team.
    """
    peer_ip = client_ip(request)
    content_type = request.headers.get("content-type", "")
    is_json = "application/json" in content_type

    try:
        body = await request.json() if is_json else dict(await request.form())
    except Exception:
        body = {}

    def failure(message: str, status: int = 400):
        if is_json:
            return JSONResponse(status_code=status, content={"ok": False, "error": message})
        return RedirectResponse(url=f"/signup?error={quote(message)}", status_code=303)

    email = str(body.get("email", "")).strip().lower()
    name = str(body.get("name", "")).strip()
    password = str(body.get("password", ""))
    confirm = str(body.get("confirm_password", body.get("password_confirm", "")))

    # --- validation (before consuming rate-limit budget) ---
    if not email or "@" not in email or len(email) > 255 or " " in email or email.startswith("@"):
        return failure("Enter a valid email address")
    if name and len(name) > 200:
        return failure("That name is too long")
    strength_error = validate_password_strength(password)
    if strength_error:
        return failure(strength_error)
    if confirm and confirm != password:
        return failure("Those passwords do not match")
    # Never allow a self-serve account to collide with the bootstrap admin's
    # synthetic address.
    if email == f"{config.ADMIN_USERNAME}@local".lower():
        return failure("That address is reserved")

    # --- rate limits ---
    for limit in ("signup_ip_hourly", "signup_ip_daily", "signup_global_daily"):
        key = peer_ip if limit != "signup_global_daily" else "all"
        if not _rate_check(key, limit):
            retry = _rate_retry_after(key, limit)
            if is_json:
                return JSONResponse(
                    status_code=429,
                    content={
                        "ok": False,
                        "error": "Too many signups. Please try again later.",
                        "retry_after_seconds": retry,
                    },
                    headers={"Retry-After": str(retry)},
                )
            return RedirectResponse(
                url="/signup?error=Too+many+signups.+Please+try+again+later",
                status_code=303,
            )

    db = SessionLocal()
    try:
        existing = db.query(User).filter(User.email == email).first()
        if existing is not None:
            # Deliberately vague: do not confirm which addresses are taken.
            return failure("That email address cannot be used to sign up")

        # Nothing is created yet — no user, no team, no membership. Only a
        # pending record holding the (hashed) password and the confirmation
        # token. The account is created when the emailed link is opened.
        token = new_token()
        now = datetime.utcnow()
        pending = db.query(PendingSignup).filter(PendingSignup.email == email).first()
        if pending is None:
            pending = PendingSignup(email=email, send_count=0)
            db.add(pending)
        pending.name = name or email.split("@")[0]
        pending.password_hash = hash_password(password)
        pending.token_hash = token_fingerprint(token)
        pending.expires_at = now + timedelta(minutes=VERIFICATION_TTL_MINUTES)
        pending.send_count = (pending.send_count or 0) + 1
        pending.last_sent_at = now
        db.commit()
        pending_id = pending.id
    finally:
        db.close()

    verify_url = f"{config.APP_BASE_URL}/verify-email?token={quote(token)}"
    sent, send_error = mailer.send_verification_email(
        email, name or "", verify_url, VERIFICATION_TTL_MINUTES)

    if not sent:
        # Without a delivered link the signup cannot complete, so say so
        # plainly rather than showing a "check your inbox" wall.
        detail = send_error or "Outbound email is not configured"
        return failure(
            f"We could not send the confirmation email ({detail}). "
            f"Please try again later."
        )

    if is_json:
        return JSONResponse(content={
            "ok": True,
            "pending": True,
            "redirect": f"/verify-pending?email={quote(email)}",
            "expires_minutes": VERIFICATION_TTL_MINUTES,
        })
    return RedirectResponse(
        url=f"/verify-pending?email={quote(email)}&sent=1", status_code=303)


@api_router.post("/auth/resend-verification")
async def resend_verification(request: Request):
    """Re-send the confirmation email for a pending signup."""
    peer_ip = client_ip(request)
    content_type = request.headers.get("content-type", "")
    is_json = "application/json" in content_type

    try:
        body = await request.json() if is_json else dict(await request.form())
    except Exception:
        body = {}

    email = str(body.get("email", "")).strip().lower()
    if not email:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Email is required"})

    # A resend is a mail amplifier, so it is limited tightly per address and
    # per source. The response is the same whether or not anything matched.
    generic = {"ok": True, "message": "If that signup is pending, a new link is on its way."}
    for limit, key in (("resend_email_hourly", email), ("resend_ip_hourly", peer_ip)):
        if not _rate_check(key, limit):
            retry = _rate_retry_after(key, limit)
            return JSONResponse(
                status_code=429,
                content={"ok": False, "error": "Too many resend attempts. Please wait.",
                         "retry_after_seconds": retry},
                headers={"Retry-After": str(retry)},
            )

    db = SessionLocal()
    try:
        pending = db.query(PendingSignup).filter(PendingSignup.email == email).first()
        if pending is None:
            return generic if is_json else RedirectResponse(
                url=f"/verify-pending?email={quote(email)}&sent=1", status_code=303)
        if (pending.send_count or 0) >= MAX_VERIFICATION_SENDS:
            return JSONResponse(
                status_code=429,
                content={"ok": False, "error": "Too many confirmation emails sent for this address. Please sign up again later."},
            )
        token = new_token()
        pending.token_hash = token_fingerprint(token)
        pending.expires_at = datetime.utcnow() + timedelta(minutes=VERIFICATION_TTL_MINUTES)
        pending.send_count = (pending.send_count or 0) + 1
        pending.last_sent_at = datetime.utcnow()
        name = pending.name or ""
        db.commit()
    finally:
        db.close()

    verify_url = f"{config.APP_BASE_URL}/verify-email?token={quote(token)}"
    mailer.send_verification_email(email, name, verify_url, VERIFICATION_TTL_MINUTES)

    if is_json:
        return generic
    return RedirectResponse(
        url=f"/verify-pending?email={quote(email)}&sent=1", status_code=303)


@page_router.get("/verify-email")
async def verify_email(token: str = "", request: Request = None):
    """Confirm an address and only now create the account."""
    if not token:
        return RedirectResponse(url="/login?error=That+confirmation+link+is+invalid", status_code=302)

    fingerprint = token_fingerprint(token)
    created_user_id = None
    db = SessionLocal()
    try:
        pending = (
            db.query(PendingSignup)
            .filter(PendingSignup.token_hash == fingerprint)
            .first()
        )
        if pending is None:
            return RedirectResponse(
                url="/login?error=That+confirmation+link+is+invalid+or+has+already+been+used",
                status_code=302,
            )
        if pending.is_expired():
            email = pending.email
            db.delete(pending)
            db.commit()
            return RedirectResponse(
                url=f"/verify-pending?email={quote(email)}&expired=1", status_code=302
            )
        # Someone else may have completed a signup for this address in the
        # meantime; never overwrite a real account.
        if db.query(User).filter(User.email == pending.email).first() is not None:
            db.delete(pending)
            db.commit()
            return RedirectResponse(
                url="/login?error=An+account+already+exists+for+that+address.+Please+sign+in",
                status_code=302,
            )

        user = User(
            email=pending.email,
            name=pending.name,
            # NOT "local": that provider is treated as admin by check_admin().
            provider="password",
            password_hash=pending.password_hash,
            is_admin=False,
        )
        db.add(user)
        db.flush()
        created_user_id = user.id
        email = pending.email
        # Single use: the pending row is consumed.
        db.delete(pending)
        db.commit()
    finally:
        db.close()

    return RedirectResponse(
        url=f"/login?verified=1&email={quote(email)}", status_code=302)


@page_router.get("/verify-pending")
async def verify_pending_page(request: Request):
    """'Check your inbox' holding page for an unconfirmed signup."""
    import secrets
    return templates.TemplateResponse(
        request=request,
        name="verify_pending.html",
        context={
            "email": request.query_params.get("email", ""),
            "sent": request.query_params.get("sent") == "1",
            "expired": request.query_params.get("expired") == "1",
            "smtp_configured": mailer.smtp_configured(),
            "expires_minutes": VERIFICATION_TTL_MINUTES,
            "csrf_token": secrets.token_hex(16),
        },
    )

# -- OAuth callbacks (marketplace redirect targets) --

@page_router.get("/api/auth/{platform}/callback")
async def oauth_callback(platform: str, request: Request):
    """Handle the marketplace OAuth redirect.

    After authorising on eBay/Etsy the marketplace redirects the user's
    browser back here with ``?code=...&state=...``. We exchange the code
    for tokens, then show a simple confirmation page.
    """
    from src.adapters import get_adapter

    # Amazon's website authorization flow returns its code and seller id under
    # different names than eBay/Etsy: spapi_oauth_code and selling_partner_id.
    # Reading the generic "code" for Amazon would always land in the
    # "no authorization code received" branch.
    if platform == "amazon":
        code = request.query_params.get("spapi_oauth_code", "")
        amazon_seller_id = request.query_params.get("selling_partner_id", "")
    else:
        code = request.query_params.get("code", "")
        amazon_seller_id = None
    state = request.query_params.get("state", "")
    error = request.query_params.get("error", "")

    try:
        adapter = get_adapter(platform)
    except KeyError:
        return templates.TemplateResponse(
            request=request,
            name="oauth_callback.html",
            context={
                "success": False,
                "platform_name": platform,
                "error": f"No adapter registered for '{platform}'.",
            },
            status_code=404,
        )

    if error:
        result = {"success": False, "error": f"Marketplace returned an error: {error}"}
    elif code:
        # The callback belongs to whoever started the flow, so the tokens are
        # stored against *their* account using *their* API keys. Without this
        # the row would be created ownerless and invisible to every user.
        owner = get_current_user(request)
        expected_state = request.cookies.get(oauth_pkce.STATE_COOKIE, "")
        verifier = request.cookies.get(oauth_pkce.VERIFIER_COOKIE, "")

        if not state or not expected_state or not secrets.compare_digest(state, expected_state):
            # A mismatch means the callback did not come from a flow this server
            # started. Refuse rather than exchange an unverified code.
            result = {
                "success": False,
                "error": "Security state mismatch — please start the connection again.",
            }
        elif not owner:
            result = {
                "success": False,
                "error": "Your session expired during authorisation. "
                         "Sign in again and reconnect the account.",
            }
        else:
            db = SessionLocal()
            try:
                credentials = _user_credentials(db, owner["id"], platform)
                # Built from the adapter's own signature, so it is never handed a
                # keyword it lacks and never silently loses the PKCE verifier. A
                # bare `except TypeError` retry used to do both at once, which is
                # what broke Etsy with "code_verifier is required".
                result = adapter.handle_callback(
                    code, state,
                    **callback_kwargs(adapter, credentials, owner["id"], verifier,
                                      seller_id=amazon_seller_id),
                )
            finally:
                db.close()
    else:
        result = {"success": False, "error": "No authorization code received."}

    if not result.get("success"):
        # Also put the provider's reason in the server log. The UI shows it, but a
        # failed reconnect is otherwise undiagnosable after the fact: the message
        # lives only in the page the user happened to be looking at. No tokens or
        # secrets are included — this is the error string only.
        safe_err = str(result.get("error") or "").replace("\r", " ").replace("\n", " ")[:300]
        print(f"[oauth] {platform} callback failed: {safe_err}", flush=True)

    response = templates.TemplateResponse(
        request=request,
        name="oauth_callback.html",
        context={
            "success": bool(result.get("success")),
            "platform_name": adapter.get_platform_name() if result.get("success") else platform.capitalize(),
            "error": result.get("error", "Unknown error"),
        },
        status_code=200,
    )
    # One-shot values: leaving them set would let a stale state be replayed.
    response.delete_cookie(oauth_pkce.STATE_COOKIE)
    response.delete_cookie(oauth_pkce.VERIFIER_COOKIE)
    return response

# -- eBay Marketplace Account Deletion notifications --
#
# Public by design: eBay calls these server-to-server with no auth cookie, and
# they MUST stay reachable or eBay eventually marks the application
# non-compliant and disables the keyset (which is what blocked connecting eBay).

@api_router.get("/ebay/account-deletion")
async def ebay_account_deletion_verify(request: Request):
    """Answer eBay's endpoint-verification challenge.

    eBay GETs ``?challenge_code=<random>`` and expects a 200 with
    ``{"challengeResponse": "<sha256 hex>"}`` where the hash is over
    challengeCode + verificationToken + endpoint, in that order.
    """
    from src import ebay_notifications
    from src.config import config

    challenge_code = request.query_params.get("challenge_code", "")
    token = (config.EBAY_VERIFICATION_TOKEN or "").strip()

    if not token:
        # Cannot be verified without the secret; tell eBay the setup is not
        # complete rather than hashing an empty token (which would never match).
        return JSONResponse(
            status_code=503,
            content={"error": "verification token is not configured"},
        )

    if not challenge_code:
        return JSONResponse(status_code=400, content={"error": "challenge_code is required"})

    response_hash = ebay_notifications.challenge_response(challenge_code, token)
    return JSONResponse(content={"challengeResponse": response_hash})


@api_router.post("/ebay/account-deletion")
async def ebay_account_deletion_notification(request: Request):
    """Receive and acknowledge an account-deletion notification.

    Verifies eBay's ``X-EBAY-SIGNATURE`` ECDSA header over the exact raw body
    before taking any destructive action (returning 412 Precondition Failed on
    missing or invalid signatures, per eBay's Notification API spec).
    """
    import json as _json
    from src import ebay_notifications
    from src.database import SessionLocal
    from src.models import EbayAccountDeletion

    raw_body = await request.body()
    if config.EBAY_VERIFY_SIGNATURE:
        sig_header = request.headers.get("x-ebay-signature", "")
        if not ebay_notifications.verify_signature(raw_body, sig_header):
            return JSONResponse(
                status_code=412,
                content={"error": "Invalid or missing X-EBAY-SIGNATURE"},
            )

    try:
        payload = _json.loads(raw_body.decode("utf-8"))
    except Exception:
        # Malformed body: still acknowledge so eBay stops retrying. Nothing to
        # action, so nothing is recorded.
        return JSONResponse(status_code=200, content={"status": "acknowledged"})

    info = ebay_notifications.parse_notification(payload)

    db = SessionLocal()
    try:
        disconnected = ebay_notifications.disconnect_matching_ebay_accounts(
            db, info["username"], info["user_id"])

        # Recorded ONLY when it matched something of ours.
        #
        # eBay sends these for every account that has authorised the application --
        # and this endpoint is reachable by anyone who knows the URL, because eBay
        # does not sign the POST (ownership is proved once, by the GET challenge
        # above). So an unconditional insert let 16,879 notifications accumulate,
        # not one of which concerned a user of this instance: 99.5% of every row in
        # the database, for events that changed nothing.
        #
        # A notification that disconnected nothing has no audit value. Acknowledge it
        # -- eBay must get its 2xx or it retries -- and keep nothing.
        if disconnected:
            record = EbayAccountDeletion(
                notification_id=info["notification_id"] or None,
                topic=info["topic"] or None,
                username=info["username"] or None,
                ebay_user_id=info["user_id"] or None,
                event_date=info["event_date"] or None,
                accounts_disconnected=disconnected,
            )
            db.add(record)
            db.commit()
    finally:
        db.close()

    return JSONResponse(status_code=200, content={"status": "acknowledged"})

@api_router.post("/auth/logout")
async def logout(request: Request):
    """Clear the auth cookie and drop the session from the database."""
    token = request.cookies.get("auth_token", "")
    if token:
        db = SessionLocal()
        try:
            # Matches either form, so a session created before tokens were hashed
            # is still revoked rather than left alive until it expires.
            _sessions.destroy(db, token)
        finally:
            db.close()
    response = JSONResponse(content={"ok": True})
    response.delete_cookie(
        key="auth_token", httponly=True,
        secure=config.REQUIRE_HTTPS, samesite="lax",
    )
    return response

@api_router.delete("/account")
async def delete_own_account(request: Request, db: Session = Depends(get_db),
                             _user: dict = Depends(check_auth)):
    """Delete the caller's account and every piece of their data.

    This is the right-to-erasure path the privacy policy describes. It removes
    sessions, marketplace connections and tokens, marketplace API keys, team
    memberships, solely-owned teams and their listings, and join requests, then
    the account itself. The response clears the auth cookie.

    The bootstrap local administrator cannot be deleted (it anchors the default
    team and migrations).
    """
    from src.data_deletion import delete_user_data

    summary = delete_user_data(db, _user["id"])
    if not summary.get("deleted"):
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": summary.get("error", "Deletion failed")},
        )

    response = JSONResponse(content={"ok": True, "deleted": summary})
    response.delete_cookie(
        key="auth_token", httponly=True,
        secure=config.REQUIRE_HTTPS, samesite="lax",
    )
    return response

# -- Settings (saved from the Admin page so no one has to edit .env) --

# Keys the Admin page is allowed to read/write. Values are type-coerced to
# match the existing Config attribute before being stored.
SETTINGS_KEYS = (
    "ADMIN_USERNAME",
    "ADMIN_PASSWORD",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_ALLOWED_EMAILS",
    "GOOGLE_DEV_MODE",
    "APP_BASE_URL",
    "DEFAULT_REFRESH_INTERVAL_S",
    "EBAY_CLIENT_ID",
    "EBAY_CLIENT_SECRET",
    "ETSY_API_KEY",
    "ETSY_API_SECRET",
    "DEFAULT_CURRENCY",
    "DEFAULT_CURRENCY_SYMBOL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "SMTP_FROM",
    "SMTP_USE_TLS",
    "POSHMARK_USERNAME",
    "POSHMARK_API_KEY",
    "AMAZON_SELLER_ID",
    "AMAZON_CLIENT_ID",
    "AMAZON_CLIENT_SECRET",
    "AMAZON_REFRESH_TOKEN",
    "AMAZON_MARKETPLACE_ID",
    # Outbound email: transport choice and provider API
    "MAIL_BACKEND",
    "MAIL_PROVIDER",
    "MAIL_API_KEY",
    "MAIL_API_URL",
    "MAIL_FROM",
    # Upload storage
    "UPLOAD_BACKEND",
    "S3_BUCKET",
    "S3_REGION",
    "S3_ENDPOINT_URL",
    "S3_PUBLIC_BASE_URL",
    "S3_FORCE_DOWNLOAD",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
)

SECRET_KEYS = {
    "ADMIN_PASSWORD",
    "GOOGLE_CLIENT_SECRET",
    "SMTP_PASSWORD",
    "MAIL_API_KEY",
    "S3_SECRET_ACCESS_KEY",
    "EBAY_CLIENT_SECRET",
    "ETSY_API_SECRET",
    "POSHMARK_API_KEY",
    "AMAZON_CLIENT_SECRET",
    "AMAZON_REFRESH_TOKEN",
}

def _mask_secret(val: str) -> str:
    return "••••••••" if val else ""

@api_router.get("/settings")
async def get_settings(_admin: dict = Depends(check_admin)):
    """Return the settings the Admin page manages (requires admin privileges)."""
    return {
        "settings": {
            "ADMIN_USERNAME": config.ADMIN_USERNAME,
            "ADMIN_PASSWORD": _mask_secret(config.ADMIN_PASSWORD),
            "GOOGLE_CLIENT_ID": config.GOOGLE_CLIENT_ID,
            "GOOGLE_CLIENT_SECRET": _mask_secret(config.GOOGLE_CLIENT_SECRET),
            "GOOGLE_ALLOWED_EMAILS": ",".join(config.GOOGLE_ALLOWED_EMAILS),
            "GOOGLE_DEV_MODE": config.GOOGLE_DEV_MODE,
            "APP_BASE_URL": config.APP_BASE_URL,
            "DEFAULT_CURRENCY": config.DEFAULT_CURRENCY,
            "DEFAULT_CURRENCY_SYMBOL": config.DEFAULT_CURRENCY_SYMBOL,
            "SMTP_HOST": config.SMTP_HOST,
            "SMTP_PORT": config.SMTP_PORT,
            "SMTP_USER": config.SMTP_USER,
            "SMTP_PASSWORD": _mask_secret(config.SMTP_PASSWORD),
            "SMTP_FROM": config.SMTP_FROM,
            "SMTP_USE_TLS": config.SMTP_USE_TLS,
            "MAIL_BACKEND": config.MAIL_BACKEND,
            "MAIL_PROVIDER": config.MAIL_PROVIDER,
            "MAIL_API_KEY": _mask_secret(config.MAIL_API_KEY),
            "MAIL_API_URL": config.MAIL_API_URL,
            "MAIL_FROM": config.MAIL_FROM,
            "UPLOAD_BACKEND": config.UPLOAD_BACKEND,
            "S3_BUCKET": config.S3_BUCKET,
            "S3_REGION": config.S3_REGION,
            "S3_ENDPOINT_URL": config.S3_ENDPOINT_URL,
            "S3_PUBLIC_BASE_URL": config.S3_PUBLIC_BASE_URL,
            "S3_FORCE_DOWNLOAD": config.S3_FORCE_DOWNLOAD,
            "S3_ACCESS_KEY_ID": config.S3_ACCESS_KEY_ID,
            "S3_SECRET_ACCESS_KEY": _mask_secret(config.S3_SECRET_ACCESS_KEY),
            "DEFAULT_REFRESH_INTERVAL_S": config.DEFAULT_REFRESH_INTERVAL_S,
            "EBAY_CLIENT_ID": config.EBAY_CLIENT_ID,
            "EBAY_CLIENT_SECRET": _mask_secret(config.EBAY_CLIENT_SECRET),
            "ETSY_API_KEY": config.ETSY_API_KEY,
            "ETSY_API_SECRET": _mask_secret(config.ETSY_API_SECRET),
            "POSHMARK_USERNAME": config.POSHMARK_USERNAME,
            "POSHMARK_API_KEY": _mask_secret(config.POSHMARK_API_KEY),
            "AMAZON_SELLER_ID": config.AMAZON_SELLER_ID,
            "AMAZON_CLIENT_ID": config.AMAZON_CLIENT_ID,
            "AMAZON_CLIENT_SECRET": _mask_secret(config.AMAZON_CLIENT_SECRET),
            "AMAZON_REFRESH_TOKEN": _mask_secret(config.AMAZON_REFRESH_TOKEN),
            "AMAZON_MARKETPLACE_ID": config.AMAZON_MARKETPLACE_ID,
        },
        "google_redirect_uri": f"{config.APP_BASE_URL}/auth/google/callback",
        "ebay_redirect_uri": f"{config.APP_BASE_URL}/api/auth/ebay/callback",
        "etsy_redirect_uri": f"{config.APP_BASE_URL}/api/auth/etsy/callback",
        "poshmark_redirect_uri": f"{config.APP_BASE_URL}/api/auth/poshmark/callback",
        "amazon_redirect_uri": f"{config.APP_BASE_URL}/api/auth/amazon/callback",
    }

@api_router.post("/settings")
async def update_settings(body: dict, _admin: dict = Depends(check_admin)):
    """Update settings from the Admin page and persist them to .env (admin only)."""
    from src.net_security import validate_outbound_url

    updated = []
    mail_url_changed = False
    mail_key_supplied = False
    for key, value in body.items():
        if key not in SETTINGS_KEYS:
            continue  # ignore unknown keys (forward-compatible)
        # Never overwrite sensitive secret fields if masked with dots or empty
        if key in SECRET_KEYS:
            val_str = str(value).strip()
            if not val_str or "••" in val_str or "****" in val_str:
                continue
            if key == "MAIL_API_KEY":
                mail_key_supplied = True

        existing = getattr(config, key)
        if isinstance(existing, bool):
            value = value in (True, "true", "1", 1)
        elif isinstance(existing, int):
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        elif isinstance(existing, list):
            raw_str = str(value)
            if any(ch in raw_str for ch in ("\r", "\n", "\x00")):
                return JSONResponse(status_code=400, content={"ok": False, "error": f"Invalid characters in {key}"})
            value = [v.strip() for v in raw_str.split(",") if v.strip()]
        else:
            value = str(value).strip()
            if any(ch in value for ch in ("\r", "\n", "\x00")):
                return JSONResponse(status_code=400, content={"ok": False, "error": f"Invalid characters in {key}"})

        if key in ("MAIL_API_URL", "S3_ENDPOINT_URL") and value:
            try:
                validate_outbound_url(value, allow_http=not config.REQUIRE_HTTPS, allow_private=not config.REQUIRE_HTTPS)
            except ValueError as exc:
                return JSONResponse(status_code=400, content={"ok": False, "error": f"Invalid {key}: {exc}"})
            if key == "MAIL_API_URL" and value != getattr(config, "MAIL_API_URL", ""):
                mail_url_changed = True

        setattr(config, key, value)
        if key == "EBAY_CLIENT_ID": config.EBUY_CLIENT_ID = value
        elif key == "EBAY_CLIENT_SECRET": config.EBUY_CLIENT_SECRET = value
        elif key == "ETSY_API_KEY": config.ESY_API_KEY = value
        elif key == "ETSY_API_SECRET": config.ESY_API_SECRET = value
        updated.append(key)

    # Prevent exfiltrating an existing MAIL_API_KEY by pointing MAIL_API_URL at
    # an attacker-controlled server without supplying a new key.
    if mail_url_changed and not mail_key_supplied:
        config.MAIL_API_KEY = ""
        if "MAIL_API_KEY" not in updated:
            updated.append("MAIL_API_KEY")

    if updated:
        try:
            persist_env({k: getattr(config, k) for k in updated})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

    return {"ok": True, "updated": updated}


@api_router.get("/settings/mail-usage")
async def get_mail_usage(_admin: dict = Depends(check_admin)):
    """Report the email provider's sending quota (admin only).

    Signup mail silently stops working once the daily or monthly cap is hit,
    so surfacing it here means you find out before a real signup does.
    """
    usage, reason = mailer.fetch_provider_usage()
    if usage is None:
        return {
            "ok": False,
            "available": False,
            "reason": reason,
            "backend": mailer.mail_backend() or "disabled",
        }
    return {"ok": True, "available": True, "usage": usage}


@api_router.post("/settings/test-email")
async def send_test_email(body: dict, _admin: dict = Depends(check_admin)):
    """Send a test message so an admin can prove SMTP works.

    Saving settings alone cannot tell you whether delivery succeeds, so this
    reports the actual SMTP result instead of pretending.
    """
    to = (body.get("to") or "").strip().lower()
    if not to or "@" not in to:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Enter a valid recipient address"})
    if not mailer.smtp_configured():
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "Set an SMTP host and username (or From address) first, then save."},
        )
    ok, error = mailer.send_test_email(to)
    if not ok:
        return JSONResponse(status_code=502, content={"ok": False, "error": f"Send failed — {error}"})
    return {"ok": True, "message": f"Test email sent to {to}"}

# -- Users & admin assignment (admin only) --

@api_router.get("/users")
async def list_users(db: Session = Depends(get_db), _admin: dict = Depends(check_admin)):
    """List the accounts on this instance so an admin can grant admin rights.

    Deliberately admin-only: it exposes every user's email address.
    """
    users = db.query(User).order_by(User.id).all()
    return {
        "users": [u.to_dict() for u in users],
        "total": len(users),
        "current_user_id": _admin["id"],
    }


@api_router.post("/users/{user_id}/admin")
async def set_user_admin(
    user_id: int,
    body: dict,
    db: Session = Depends(get_db),
    _admin: dict = Depends(check_admin),
):
    """Grant or revoke admin privileges for a user (admin only)."""
    target = db.get(User, user_id)
    if target is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "User not found"})

    make_admin = bool(body.get("is_admin"))

    # A local-provider account is always treated as an admin (see check_admin),
    # so revoking it would be a lie — the flag would have no effect.
    if target.provider == "local" and not make_admin:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "The local administrator always has admin access"},
        )

    # Don't let an admin lock themselves out of the Admin page.
    if target.id == _admin["id"] and not make_admin:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "You cannot revoke your own admin access"},
        )

    # Never remove the last remaining admin.
    if not make_admin:
        remaining = (
            db.query(User)
            .filter(User.is_admin == True)  # noqa: E712
            .filter(User.id != target.id)
            .count()
        )
        if remaining == 0:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "At least one admin must remain"},
            )

    target.is_admin = make_admin
    db.commit()
    db.refresh(target)
    return {"ok": True, "user": target.to_dict()}


# -- Listings --

def _leaf_category(category: str) -> str:
    """The last segment of a stored category path.

    eBay and Etsy both report a category as a "A|B|C" path. The leaf is the part
    that decides the fee, so that is the key worth grouping on.
    """
    if not category:
        return ""
    return category.split("|")[-1].strip()


def _observed_fee_rates(db, team_ids) -> dict:
    """Fee rates as actually charged on this account's completed sales.

    The obvious thing to reach for is the platform's own category fee table. eBay
    does not expose one, and three routes were tried before accepting that:

      - ``getListingFees`` (Inventory API) prices UNPUBLISHED offers only, so it
        cannot price a listing that is already live;
      - ``VerifyAddItem`` (Trading API) does return a ``<Fees>`` container, but
        only ever the insertion fees — a flat 0.35 across every category and price
        tested — and never the final value fee, which is the one that matters;
      - ``GetItem`` returns no ``<Fees>`` at all for an active listing.

    What the API does hand over is the fee it actually charged on each completed
    sale, and that already folds in the category, the store level and any promoted
    rate. So the estimate is built from the seller's own results: a rate per
    category, falling back to the whole platform when a category has no history.

    The rate is fees over item price. Postage the buyer paid is part of what the
    platform charges on, so it is inside the numerator — leaving it out of the
    denominator would understate the rate. It is an average, and it is labelled as
    an estimate wherever it is shown.
    """
    from collections import defaultdict

    query = (db.query(Listing.platform, Listing.category, Listing.price_cents,
                      Listing.fees_cents)
             .filter(Listing.is_sold.is_(True),
                     Listing.price_cents > 0,
                     Listing.fees_cents > 0))
    if team_ids:
        query = query.filter(Listing.team_id.in_(team_ids))

    totals = defaultdict(lambda: [0, 0])
    for platform, category, price, fees in query.all():
        keys = {(platform, None)}
        leaf = _leaf_category(category)
        # A row with no category must not create a "" category key: it would look
        # like a category match and be reported as one, while being nothing of the
        # sort. Only a real leaf earns its own bucket.
        if leaf:
            keys.add((platform, leaf))
        for key in keys:
            totals[key][0] += fees or 0
            totals[key][1] += price or 0

    return {key: value[0] / value[1] for key, value in totals.items() if value[1] > 0}


def _fee_basis(listing, rates: dict) -> str:
    """Whether an estimate came from the listing's category or the platform."""
    leaf = _leaf_category(listing.category)
    return "category" if leaf and (listing.platform, leaf) in rates else "platform"


def _estimated_fees(listing, rates: dict):
    """A fee estimate for one listing, or ``None`` when there is no basis.

    A category with its own sales history wins over the platform average: the fee
    genuinely does vary by category, so the closest evidence is the best evidence.
    """
    if not listing.price_cents or listing.is_sold:
        return None
    leaf = _leaf_category(listing.category)
    rate = rates.get((listing.platform, leaf)) if leaf else None
    if not rate:
        rate = rates.get((listing.platform, None))
    if not rate:
        return None
    return int(round(listing.price_cents * rate))


@api_router.get("/listings")
async def get_listings(
    platform: str = None,
    status: str = None,
    search: str = None,
    team: str = None,
    missing_cost: str = None,
    page: int = 1,
    page_size: int = 50,
    sort: str = "created_at",
    order: str = "desc",
    db: Session = Depends(get_db),
    _user: dict = Depends(check_auth),
):
    """Return a paginated, filtered list of listings.

    ``missing_cost=true`` returns only listings with no purchase price recorded.
    Filtering server-side matters because the result is paginated: filtering in
    the browser would only ever see the current page.
    """
    from sqlalchemy import or_

    page = max(1, int(page or 1))
    page_size = max(1, min(200, int(page_size or 50)))

    query = db.query(Listing)

    # Team scoping: strictly isolated to caller's verified teams.
    # A user only ever sees listings belonging to their own teams.
    user_team_ids = _user.get("team_ids") or []
    # For local admin, auto-claim any legacy unassigned listings into the admin's team
    if (_user.get("is_admin") or _user.get("provider") == "local") and user_team_ids:
        unassigned = db.query(Listing).filter(Listing.team_id == None).all()
        if unassigned:
            for item in unassigned:
                item.team_id = user_team_ids[0]
            db.commit()

    if not user_team_ids:
        query = query.filter(Listing.id == None)  # Matches nothing
    elif team:
        try:
            team_id = int(team)
        except (TypeError, ValueError):
            team_id = -1
        if team_id in user_team_ids:
            query = query.filter(Listing.team_id == team_id)
        else:
            query = query.filter(Listing.id == None)  # Matches nothing
    else:
        query = query.filter(Listing.team_id.in_(user_team_ids))

    # Filter by platform (primary platform or cross-listed in platforms_json)
    if platform:
        query = query.filter(
            or_(
                Listing.platform == platform,
                Listing.platforms_json.like(f'%"{platform}"%'),
            )
        )

    # Filter by status
    if status:
        query = query.filter(Listing.status == status)

    # Filter to listings with no purchase price recorded. Matches the
    # Listing.missing_cost property: purchase price only, so a listing with a
    # parts cost but no purchase price still shows up here. A listing marked
    # "got it free" has a known $0 cost, so it is not missing anything.
    if missing_cost and str(missing_cost).lower() in ("1", "true", "yes"):
        query = query.filter(
            or_(
                Listing.purchase_price_cents == 0,
                Listing.purchase_price_cents.is_(None),
            ),
            Listing.cost_is_free.isnot(True),
        )

    # Full-text search on title (escape LIKE wildcards so %/_ match literally)
    if search:
        escaped_search = (
            search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        like_pattern = f"%{escaped_search}%"
        query = query.filter(Listing.title.ilike(like_pattern, escape="\\"))

    # Sort. Restricted to something that is actually a sortable column: the
    # previous version passed any attribute name straight to .asc(), so
    # ?sort=metadata — which is a real attribute of a mapped class — raised inside
    # SQLAlchemy and answered a 500 for nothing worse than a bad query parameter.
    # The table view sends the column name, so an unknown one must fall back
    # rather than break the page.
    sort_col = getattr(Listing, sort, None) if sort else None
    if sort_col is None or not hasattr(sort_col, "asc"):
        sort_col = Listing.created_at
    if order == "asc":
        query = query.order_by(sort_col.asc())
    else:
        query = query.order_by(sort_col.desc())

    # Count total (for pagination UI)
    total = query.count()

    # Paginate
    listings = query.offset((page - 1) * page_size).limit(page_size).all()

    # Attach team name from caller's teams only (prevents leaking other tenant team names)
    team_names = {t.id: t.name for t in db.query(Team).filter(Team.id.in_(user_team_ids)).all()}

    # Group summaries for any grouped listing on this page, so the UI can show
    # one card per group and the "delist elsewhere" alert without extra calls.
    group_ids = {l.group_id for l in listings if l.group_id}
    group_summaries = {}
    if group_ids:
        group_summaries = {
            gid: _serialise_group(db, gid, allowed_team_ids=user_team_ids)
            for gid in group_ids
        }

    items = []
    # Fee rates observed on this account's own completed sales, applied to the
    # listings that have not sold yet so an active card can show a net figure that
    # has the platform's cut taken off.
    fee_rates = _observed_fee_rates(db, user_team_ids)
    for l in listings:
        item = l.to_dict()
        item["team_name"] = team_names.get(l.team_id) if l.team_id else "Unassigned"
        item["group_summary"] = group_summaries.get(l.group_id)
        estimated = _estimated_fees(l, fee_rates)
        if estimated is not None:
            leaf = _leaf_category(l.category)
            item["est_fees_cents"] = estimated
            item["est_fee_rate"] = round(
                (fee_rates.get((l.platform, leaf)) if leaf else None)
                or fee_rates.get((l.platform, None)) or 0, 4
            )
            item["est_fee_basis"] = _fee_basis(l, fee_rates)
        items.append(item)

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "listings": items,
    }

@api_router.get("/stats")
async def get_stats(team: str = None, days: str = None, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Return summary stats for the dashboard header (team-scoped, optional time-filtered)."""
    from sqlalchemy import func, or_, and_, not_
    from sqlalchemy.sql.functions import coalesce

    # Same strict team scoping as the listings endpoint.
    user_team_ids = _user.get("team_ids") or []
    # For local admin, auto-claim any legacy unassigned listings into the admin's team
    if (_user.get("is_admin") or _user.get("provider") == "local") and user_team_ids:
        unassigned = db.query(Listing).filter(Listing.team_id == None).all()
        if unassigned:
            for item in unassigned:
                item.team_id = user_team_ids[0]
            db.commit()

    if not user_team_ids:
        scope = (Listing.id == None)
    elif team:
        try:
            team_id = int(team)
        except (TypeError, ValueError):
            team_id = -1
        scope = (Listing.team_id == team_id) if team_id in user_team_ids else (Listing.id == None)
    else:
        scope = Listing.team_id.in_(user_team_ids)

    days_int = None
    if days and str(days).lower() not in ("all", "0", "none", ""):
        try:
            parsed_days = int(days)
            if parsed_days > 0:
                days_int = min(parsed_days, 3650)
        except (TypeError, ValueError):
            days_int = None

    cutoff = (datetime.utcnow() - timedelta(days=days_int)) if days_int else None

    if cutoff:
        sold_time = coalesce(Listing.sold_at, Listing.updated_at)
        sold_scope = and_(scope, Listing.is_sold == True, sold_time >= cutoff)  # noqa: E712
        active_scope = and_(scope, Listing.status == "active", Listing.created_at >= cutoff)
        total_scope = and_(scope, Listing.created_at >= cutoff)
        write_off_time = coalesce(Listing.written_off_at, Listing.updated_at)
        written_off_scope = and_(scope, Listing.status == "written_off", write_off_time >= cutoff)
    else:
        sold_scope = and_(scope, Listing.is_sold == True)  # noqa: E712
        active_scope = and_(scope, Listing.status == "active")
        total_scope = scope
        written_off_scope = and_(scope, Listing.status == "written_off")

    # Group-aware dedup scoped strictly to the caller's visible listings
    # (prevents cross-tenant stat corruption and global table scans).
    grouped_rows = (
        db.query(Listing.id, Listing.group_id)
        .filter(scope, Listing.group_id.isnot(None))
        .order_by(Listing.id)
        .all()
    )
    grouped_member_ids = {row[0] for row in grouped_rows}
    representative_ids = set()
    seen_groups = set()
    for lid, gid in grouped_rows:
        if gid not in seen_groups:
            seen_groups.add(gid)
            representative_ids.add(lid)
    duplicate_group_ids = grouped_member_ids - representative_ids

    def _dedup(scope):
        """Exclude non-representative group members from a scope."""
        if duplicate_group_ids:
            return and_(scope, not_(Listing.id.in_(duplicate_group_ids)))
        return scope

    total = db.query(func.count(Listing.id)).filter(_dedup(total_scope)).scalar() or 0
    active = db.query(func.count(Listing.id)).filter(_dedup(active_scope)).scalar() or 0
    sold = db.query(func.count(Listing.id)).filter(_dedup(sold_scope)).scalar() or 0
    written_off = db.query(func.count(Listing.id)).filter(_dedup(written_off_scope)).scalar() or 0

    # Count per platform (a grouped item still counts once per platform it is on)
    platform_counts = (
        db.query(Listing.platform, func.count(Listing.id))
        .filter(total_scope)
        .group_by(Listing.platform)
        .all()
    )

    platforms = {p: c for p, c in platform_counts}

    # Total value (sum of active listings in scope)
    total_value = db.query(func.sum(Listing.price_cents)).filter(_dedup(active_scope)).scalar() or 0

    # Total investment / cost across active listings in scope
    total_cost = db.query(
        func.sum(Listing.purchase_price_cents + Listing.parts_cost_cents)
    ).filter(_dedup(active_scope)).scalar() or 0

    # Realised revenue is what the marketplace actually PAID OUT, not the listed
    # price: its fee comes off, and the buyer's postage was never the seller's to
    # keep. Summing price_cents instead overstated every sale by the fee. The
    # listed price remains the fallback for a sale with no payout recorded — one
    # marked by hand, for instance.
    #
    # Cost includes postage the seller paid, which is money out of pocket on that
    # sale exactly like a part, so leaving it out overstated profit again.
    actual_revenue = func.coalesce(func.nullif(Listing.net_payout_cents, 0), Listing.price_cents)
    actual_cost = (Listing.purchase_price_cents + Listing.parts_cost_cents
                   + Listing.shipping_cost_cents
                   + Listing.ad_fees_cents
                   + Listing.refund_cents)

    sold_revenue = db.query(func.sum(actual_revenue)).filter(_dedup(sold_scope)).scalar() or 0
    sold_cost = db.query(func.sum(actual_cost)).filter(_dedup(sold_scope)).scalar() or 0
    sold_profit = sold_revenue - sold_cost

    # What the items sold for, before the marketplaces took anything. Kept beside
    # the net figure rather than instead of it: the two answer different
    # questions, and only showing the net one makes the fees invisible — a sale of
    # 110.00 that pays out 121.02 looks like it grew.
    gross_sales = db.query(func.sum(Listing.price_cents)).filter(_dedup(sold_scope)).scalar() or 0

    # Net sales is the SAME thing measured after the marketplace's cut, so it can
    # never exceed gross. The payout cannot stand in for it: the payout also
    # carries postage the buyer paid and, on Etsy, sales tax that was collected
    # and remitted, so it is a cash figure rather than a netting of sales. Using
    # it here made "net" larger than "gross", which reads as a bug even though the
    # arithmetic was right.
    sold_fees = db.query(func.sum(Listing.fees_cents + Listing.ad_fees_cents)).filter(_dedup(sold_scope)).scalar() or 0
    sold_ad_fees = db.query(func.sum(Listing.ad_fees_cents)).filter(_dedup(sold_scope)).scalar() or 0
    sold_discounts = db.query(func.sum(Listing.discount_cents)).filter(_dedup(sold_scope)).scalar() or 0
    sold_shipping_cost = db.query(func.sum(Listing.shipping_cost_cents)).filter(_dedup(sold_scope)).scalar() or 0
    sold_refunds = db.query(func.sum(Listing.refund_cents)).filter(_dedup(sold_scope)).scalar() or 0
    net_sales = gross_sales - sold_fees

    # Written-off inventory loss cost
    written_off_cost = db.query(
        func.sum(Listing.purchase_price_cents + Listing.parts_cost_cents)
    ).filter(_dedup(written_off_scope)).scalar() or 0

    # Build timeline buckets for the chart
    from datetime import date
    now = datetime.utcnow()
    buckets = []
    bucket_map = {}

    # Query sold items in scope (deduped: a grouped item is one sale, not one
    # per channel).
    sold_rows = db.query(
        Listing.price_cents,
        Listing.purchase_price_cents,
        Listing.parts_cost_cents,
        Listing.shipping_cost_cents,
        Listing.ad_fees_cents,
        Listing.refund_cents,
        Listing.net_payout_cents,
        coalesce(Listing.sold_at, Listing.updated_at).label("sold_date")
    ).filter(_dedup(sold_scope)).all()

    if days_int:
        # Daily buckets for 7 or 30 days
        for i in reversed(range(days_int)):
            d = (now - timedelta(days=i)).date()
            key = d.isoformat()
            label = d.strftime("%b %d")
            b = {
                "key": key,
                "label": label,
                "date_str": key,
                "revenue_cents": 0,
                "cost_cents": 0,
                "profit_cents": 0,
                "sold_count": 0,
            }
            buckets.append(b)
            bucket_map[key] = b
    else:
        # Monthly buckets for all time (at least 6 months up to current month)
        current_year = now.year
        current_month = now.month
        all_month_keys = set()
        for offset in reversed(range(6)):
            m = current_month - offset
            y = current_year
            while m <= 0:
                m += 12
                y -= 1
            all_month_keys.add(f"{y:04d}-{m:02d}")

        for row in sold_rows:
            dt = row.sold_date
            if isinstance(dt, str):
                try:
                    dt = datetime.fromisoformat(dt)
                except Exception:
                    continue
            if dt:
                all_month_keys.add(dt.strftime("%Y-%m"))

        min_key = min(all_month_keys)
        max_key = max(all_month_keys)
        min_y, min_m = int(min_key[:4]), int(min_key[5:7])
        max_y, max_m = int(max_key[:4]), int(max_key[5:7])

        cy, cm = min_y, min_m
        while (cy < max_y) or (cy == max_y and cm <= max_m):
            key = f"{cy:04d}-{cm:02d}"
            d = date(cy, cm, 1)
            b = {
                "key": key,
                "label": d.strftime("%b '%y"),
                "date_str": key,
                "revenue_cents": 0,
                "cost_cents": 0,
                "profit_cents": 0,
                "sold_count": 0,
            }
            buckets.append(b)
            bucket_map[key] = b
            cm += 1
            if cm > 12:
                cm = 1
                cy += 1

    # Populate buckets from sold items
    for row in sold_rows:
        dt = row.sold_date
        if isinstance(dt, str):
            try:
                dt = datetime.fromisoformat(dt)
            except Exception:
                continue
        if not dt:
            continue

        b_key = dt.strftime("%Y-%m-%d") if days_int else dt.strftime("%Y-%m")
        if b_key in bucket_map:
            target_b = bucket_map[b_key]
            # Same basis as the totals above: the payout when there is one,
            # otherwise the listed price, against cost of goods plus postage.
            rev = (row.net_payout_cents or 0) or (row.price_cents or 0)
            cost = ((row.purchase_price_cents or 0) + (row.parts_cost_cents or 0)
                    + (row.shipping_cost_cents or 0)
                    + (row.ad_fees_cents or 0)
                    + (row.refund_cents or 0))
            target_b["revenue_cents"] += rev
            target_b["cost_cents"] += cost
            target_b["profit_cents"] += (rev - cost)
            target_b["sold_count"] += 1

    timeline_points = [
        {
            "key": b["key"],
            "label": b["label"],
            "date": b["date_str"],
            "revenue_cents": b["revenue_cents"],
            "cost_cents": b["cost_cents"],
            "profit_cents": b["profit_cents"],
            "revenue": round(b["revenue_cents"] / 100.0, 2),
            "profit": round(b["profit_cents"] / 100.0, 2),
            "sold_count": b["sold_count"],
        }
        for b in buckets
    ]

    timeline = {
        "type": "daily" if days_int else "monthly",
        "period": f"{days_int}d" if days_int else "all",
        "points": timeline_points,
    }

    return {
        "period": f"{days_int}d" if days_int else "all",
        "days": days_int,
        "total_listings": total,
        "active_listings": active,
        "sold_listings": sold,
        "written_off_listings": written_off,
        "written_off_cost_cents": written_off_cost,
        "total_value_cents": total_value,
        "total_cost_cents": total_cost,
        "sold_revenue_cents": sold_revenue,
        "gross_sales_cents": gross_sales,
        "net_sales_cents": net_sales,
        "sold_fees_cents": sold_fees,
        "sold_ad_fees_cents": sold_ad_fees,
        "sold_discount_cents": sold_discounts,
        "sold_shipping_cost_cents": sold_shipping_cost,
        "sold_refund_cents": sold_refunds,
        "sold_cost_cents": sold_cost,
        "sold_profit_cents": sold_profit,
        "currency": config.DEFAULT_CURRENCY or "CAD",
        "currency_symbol": config.DEFAULT_CURRENCY_SYMBOL or "$",
        "platforms": platforms,
        "timeline": timeline,
    }

# -- Marketplace accounts (credentials) --
#
# These are PER USER. Every signed-in user links their own marketplace
# accounts; nobody needs the admin page to do it. Ownership is taken from the
# session, never from the request body, so a caller cannot read or write another
# user's connection by passing an id.

# Which credential keys each platform needs, and what they are called in the UI.
# Kept server-side so the client cannot invent keys.
PLATFORM_CREDENTIALS = {
    "ebay": [
        ("client_id", "Client ID (App ID)"),
        ("client_secret", "Client Secret (Cert ID)"),
        # eBay's authorize URL takes the RuName ("redirect URL name") from the
        # app's User Tokens page, not the callback URL. Without it eBay answers
        # with a generic "temporarily_unavailable" error.
        ("ru_name", "RuName (redirect URL name)"),
    ],
    "etsy": [
        ("api_key", "Keystring"),
        ("api_secret", "Shared Secret"),
    ],
    "poshmark": [
        ("username", "Closet Username"),
        ("api_key", "API Key"),
    ],
    "amazon": [
        ("seller_id", "Seller ID"),
        ("client_id", "LWA Client ID"),
        ("client_secret", "LWA Client Secret"),
        # refresh_token is NOT entered here: it is obtained during OAuth and
        # stored on the MarketplaceAccount. Listing it as a required credential
        # would block Connect with "save your refresh token first", which is a
        # value the user cannot have before connecting.
    ],
    # Not a marketplace: a key for looking book details up. It is stored and
    # masked through exactly the same machinery -- encrypted at rest, never sent
    # to the browser -- but it has no OAuth flow and nothing to sync, so the page
    # renders it with a Save button only. See OAUTH_PLATFORMS below.
    "google_books": [
        ("api_key", "Google Books API Key"),
    ],
}

# Display names for platforms whose key is not a tidy single word. Without this
# "google_books" is rendered as "Google_books".
PLATFORM_LABELS = {
    "google_books": "Google Books — book lookups",
}

# The platforms with an OAuth flow behind them. Everything else is a plain key:
# showing it a Connect button would invite a click that cannot work, and a
# "Disconnect & delete data" button would offer to delete listings it never had.
OAUTH_PLATFORMS = {"ebay", "etsy"}

# Credential keys that are secrets: never returned, only a masked hint.
SECRET_CREDENTIAL_KEYS = {
    "client_secret", "api_secret", "refresh_token", "api_key",
}


def _user_credentials(db: Session, user_id: int, platform: str) -> dict:
    """The caller's decrypted credentials for one platform.

    Returns a dict suitable for the first argument of the adapters'
    ``_cred()`` helper. Values are decrypted here and live only in memory.
    """
    from src.models import UserMarketplaceCredential

    return {
        row.credential_key: row.value
        for row in db.query(UserMarketplaceCredential)
        .filter(
            UserMarketplaceCredential.user_id == user_id,
            UserMarketplaceCredential.platform == platform,
        )
        .all()
        if row.value
    }


@api_router.get("/accounts")
async def get_accounts(db: Session = Depends(get_db), user: dict = Depends(check_auth)):
    """The signed-in user's marketplace connections.

    Scoped to the caller. The admin-only version of this endpoint returned
    every row in the table.
    """
    from src.models import MarketplaceAccount

    accounts = (
        db.query(MarketplaceAccount)
        .filter(MarketplaceAccount.user_id == user["id"])
        .all()
    )
    return [
        {
            "platform": a.platform,
            "shop_name": a.shop_name,
            "is_connected": a.is_connected,
            "last_synced": a.last_synced.isoformat() if a.last_synced else None,
        }
        for a in accounts
    ]


@api_router.get("/accounts/credentials")
async def get_credential_status(db: Session = Depends(get_db), user: dict = Depends(check_auth)):
    """Which credentials the caller has set, and masked hints for secrets.

    Secrets are never sent to the browser — only whether a value is present and
    its last few characters, which is enough for a settings page to show state.
    """
    from src import secrets_crypto

    result = {}
    for platform, keys in PLATFORM_CREDENTIALS.items():
        creds = _user_credentials(db, user["id"], platform)
        fields = []
        for key, label in keys:
            value = creds.get(key) or ""
            fields.append({
                "key": key,
                "label": label,
                "is_set": bool(value),
                "is_secret": key in SECRET_CREDENTIAL_KEYS,
                "hint": secrets_crypto.mask(value) if value and key in SECRET_CREDENTIAL_KEYS else "",
            })
        result[platform] = {
            "label": PLATFORM_LABELS.get(platform, platform.capitalize()),
            "fields": fields,
            "is_configured": all(creds.get(k) for k, _ in keys),
            # Drives whether the page offers Connect, Sync and Disconnect.
            "connectable": platform in OAUTH_PLATFORMS,
        }
    return result


@api_router.post("/accounts/credentials")
async def save_credentials(body: dict, db: Session = Depends(get_db), user: dict = Depends(check_auth)):
    """Save the caller's own credentials for one platform.

    Body: ``{"platform": "ebay", "values": {"client_id": "...", ...}}``

    Ownership comes from the session. Values are encrypted by the column type on
    write. An empty string clears a value; omitting a key leaves it untouched,
    so a form that does not resend a secret does not erase it.
    """
    from src.models import UserMarketplaceCredential

    platform = (body.get("platform") or "").strip().lower()
    if platform not in PLATFORM_CREDENTIALS:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"Unknown platform '{platform}'"})

    values = body.get("values") or {}
    if not isinstance(values, dict):
        return JSONResponse(status_code=400, content={"ok": False, "error": "'values' must be an object"})

    allowed = {key for key, _ in PLATFORM_CREDENTIALS[platform]}
    saved, cleared, ignored = [], [], []

    for key, raw in values.items():
        if key not in allowed:
            ignored.append(key)
            continue
        value = "" if raw is None else str(raw).strip()
        # A masked placeholder means "unchanged" — the browser never had the
        # real value, so writing it back would replace the secret with dots.
        if "••" in value or "****" in value:
            ignored.append(key)
            continue

        row = (
            db.query(UserMarketplaceCredential)
            .filter(
                UserMarketplaceCredential.user_id == user["id"],
                UserMarketplaceCredential.platform == platform,
                UserMarketplaceCredential.credential_key == key,
            )
            .first()
        )
        if value == "":
            if row:
                db.delete(row)
                cleared.append(key)
            continue
        if row is None:
            row = UserMarketplaceCredential(
                user_id=user["id"], platform=platform, credential_key=key
            )
            db.add(row)
        row.value = value
        saved.append(key)

    db.commit()
    return {"ok": True, "platform": platform, "saved": saved, "cleared": cleared, "ignored": ignored}


@api_router.post("/accounts/connect")
async def connect_account(body: dict, db: Session = Depends(get_db), user: dict = Depends(check_auth)):
    """Start an OAuth flow for the caller. Returns the authorisation URL.

    Body should contain ``platform`` (e.g. "ebay", "etsy"). The caller's own
    credentials are used, so the marketplace app is theirs, not the instance's.

    A PKCE verifier and a CSRF state are generated here and stored in short-lived
    HttpOnly cookies. Etsy requires PKCE outright; for every platform it also
    means an intercepted authorisation code is useless without the verifier,
    which never leaves this server.
    """
    from src.adapters import get_adapter

    platform = (body.get("platform") or "").strip().lower()
    try:
        adapter = get_adapter(platform)
    except KeyError:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"Platform '{platform}' not supported yet"})

    credentials = _user_credentials(db, user["id"], platform)

    # Check the credentials the flow would need before building a URL, so the
    # user gets "save your keystring first" rather than a link that fails at the
    # marketplace.
    required = [key for key, _ in PLATFORM_CREDENTIALS.get(platform, [])]
    missing = [key for key in required if not credentials.get(key)]
    if missing:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": "Save these first: " + ", ".join(missing),
                "missing": missing,
            },
        )

    state = oauth_pkce.new_state()
    verifier = oauth_pkce.new_verifier()
    challenge = oauth_pkce.challenge_for(verifier)

    try:
        auth_url = adapter.get_authorization_url(
            state=state, credentials=credentials, code_challenge=challenge
        )
    except TypeError:
        # Adapters that do not implement PKCE take neither argument.
        auth_url = adapter.get_authorization_url(state=state, credentials=credentials)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

    response = JSONResponse(content={"ok": True, "auth_url": auth_url})
    # Lax, not Strict: the marketplace navigates the browser back to our
    # callback with a cross-site top-level GET, and Strict would withhold these.
    response.set_cookie(
        key=oauth_pkce.STATE_COOKIE, value=state,
        httponly=True, samesite="lax", max_age=600, secure=config.REQUIRE_HTTPS,
    )
    response.set_cookie(
        key=oauth_pkce.VERIFIER_COOKIE, value=verifier,
        httponly=True, samesite="lax", max_age=600, secure=config.REQUIRE_HTTPS,
    )
    return response


@api_router.post("/books/scan")
async def books_scan(file: UploadFile = File(...),
                     _user: dict = Depends(check_auth)):
    """Read an ISBN from a photo of a book.

    Barcode first, printed text second for the books old enough to have no
    barcode. The reply says which method found it, because the two are not equally
    trustworthy and the seller should know which one they are relying on.
    """
    from src import books as books_mod

    if not file.filename:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "No image uploaded."})

    contents = await file.read(12 * 1024 * 1024)
    if not contents:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "The file is empty."})

    # Off the event loop: reading a barcode is quick, OCR on a large photo is not.
    result = await asyncio.to_thread(books_mod.isbn_from_image, contents)
    return {"ok": bool(result.get("isbn")), **result}


@api_router.get("/books/lookup")
async def books_lookup(isbn: str = "", db: Session = Depends(get_db),
                       user: dict = Depends(check_auth)):
    """Everything the page needs for one ISBN, in one call.

    Metadata, the description built from it, what the market looks like, and the
    eBay search links. Assembled here rather than in the browser so the page has
    one thing to render and no way to show a half-filled form.
    """
    from src import books as books_mod
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    def gather():
        # The caller's own Google Books key, if they saved one on the settings
        # page. Per-user, decrypted only here, and never returned to the browser.
        google_key = ""
        try:
            google_key = ((_user_credentials(db, user["id"], "google_books")
                           .get("api_key")) or "")
        except Exception:
            google_key = ""

        meta = books_mod.lookup_book(isbn, google_key)
        urls = books_mod.search_urls(meta, "EBAY_CA")

        market = {"available": 0, "average_asking": None, "error": None}
        account = (
            db.query(MarketplaceAccount)
            .filter(
                MarketplaceAccount.platform == "ebay",
                MarketplaceAccount.user_id == user["id"],
            )
            .first()
        )
        if account:
            credentials = user_credentials(db, account.user_id, "ebay")
            adapter = get_adapter("ebay")
            token = adapter.get_token(db, user_id=account.user_id,
                                      credentials=credentials)
            if token:
                marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                               or "EBAY_CA")
                market = books_mod.active_market(meta["isbn13"],
                                                 token["access_token"], marketplace)
                urls = books_mod.search_urls(meta, marketplace)

        return {
            "meta": meta,
            "description": books_mod.build_description(meta),
            "market": market,
            "links": urls,
        }

    try:
        payload = await asyncio.to_thread(gather)
    except books_mod.BooksError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})

    return {"ok": True, **payload}


@api_router.post("/books/publish")
async def books_publish(body: dict, db: Session = Depends(get_db),
                        user: dict = Depends(check_auth)):
    """Create the book AND put it on sale, in one action.

    Two steps, and they can come apart: the offer is created first and then
    published, because that is what eBay requires. If the publish fails the draft
    still exists, so the reply says so rather than reporting a flat failure --
    otherwise the seller is left with a listing they cannot find and a draft they
    do not know about.
    """
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    if not body.get("confirm"):
        return JSONResponse(
            status_code=400,
            content={"ok": False,
                     "error": "Not confirmed. Publishing creates a live eBay listing "
                              "that buyers can purchase immediately."})
    draft = body.get("draft") or {}
    if not (draft.get("title") or "").strip():
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "A title is required."})
    try:
        price = float(draft.get("price") or 0)
    except (TypeError, ValueError):
        price = 0
    if price <= 0:
        return JSONResponse(status_code=400,
                            content={"ok": False,
                                     "error": "A price above zero is required."})

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == user["id"],
        )
        .first()
    )
    if not account:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "eBay is not connected."})

    def create_and_publish():
        credentials = user_credentials(db, account.user_id, "ebay")
        adapter = get_adapter("ebay")
        token = adapter.get_token(db, user_id=account.user_id,
                                  credentials=credentials)
        if not token:
            raise RuntimeError("eBay is not connected, or its token has expired.")
        marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                       or "EBAY_CA")

        created = adapter.create_book_draft(db, draft, account.user_id, credentials)
        try:
            published = adapter.publish_offer(token, marketplace,
                                              created["offer_id"])
        except Exception as exc:
            return {"ok": False, "created": True,
                    "offer_id": created["offer_id"],
                    "draft_url": created.get("draft_url") or "/books/drafts",
                    "error": f"The draft was created, but eBay would not publish "
                             f"it: {exc}"}
        return {"ok": True, "created": True, "offer_id": created["offer_id"],
                **published}

    try:
        result = await asyncio.to_thread(create_and_publish)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})

    if not result.get("ok"):
        # A partial outcome, not a server error: the draft is real and recoverable.
        return JSONResponse(status_code=200, content=result)
    return result


@api_router.post("/books/draft")
async def books_draft(body: dict, db: Session = Depends(get_db),
                      user: dict = Depends(check_auth)):
    """Create the eBay draft for one book.

    An unpublished offer, so nothing goes up for sale. It still writes to the
    seller's real account, so it needs the same explicit confirmation the publish
    endpoint did.
    """
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    if not body.get("confirm"):
        return JSONResponse(
            status_code=400,
            content={"ok": False,
                     "error": "Not confirmed. This creates a draft on your eBay "
                              "account."})
    draft = body.get("draft") or {}
    if not (draft.get("title") or "").strip():
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "A title is required."})
    try:
        price = float(draft.get("price") or 0)
    except (TypeError, ValueError):
        price = 0
    if price <= 0:
        return JSONResponse(status_code=400,
                            content={"ok": False,
                                     "error": "A price above zero is required."})

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == user["id"],
        )
        .first()
    )
    if not account:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "eBay is not connected."})

    try:
        credentials = user_credentials(db, account.user_id, "ebay")
        result = await asyncio.to_thread(
            get_adapter("ebay").create_book_draft, db, draft,
            account.user_id, credentials)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})

    return {"ok": True, **result}


@api_router.get("/books/drafts")
async def books_drafts(db: Session = Depends(get_db),
                       _user: dict = Depends(check_auth)):
    """The caller's unpublished eBay offers -- the drafts, since eBay's own drafts
    page does not show offers created through the Inventory API."""
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == _user["id"],
        )
        .first()
    )
    if not account:
        return {"ok": False, "error": "eBay is not connected.", "drafts": []}

    def gather():
        credentials = user_credentials(db, account.user_id, "ebay")
        adapter = get_adapter("ebay")
        token = adapter.get_token(db, user_id=account.user_id,
                                  credentials=credentials)
        if not token:
            raise RuntimeError("eBay is not connected, or its token has expired.")
        marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                       or "EBAY_CA")
        return adapter.list_book_drafts(token, marketplace)

    try:
        drafts = await asyncio.to_thread(gather)
    except Exception as exc:
        return JSONResponse(status_code=500,
                            content={"ok": False, "error": str(exc), "drafts": []})
    return {"ok": True, "drafts": drafts, "count": len(drafts)}


@api_router.post("/books/drafts/{offer_id}/publish")
async def books_draft_publish(offer_id: str, body: dict = None,
                              db: Session = Depends(get_db),
                              _user: dict = Depends(check_auth)):
    """Put an unpublished offer on sale.

    This is the point of no return: it creates a live listing that buyers can buy.
    The confirmation is explicit and separate from the delete path, because one of
    these is reversible and the other is not.
    """
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    if not (body or {}).get("confirm"):
        return JSONResponse(
            status_code=400,
            content={"ok": False,
                     "error": "Not confirmed. Publishing creates a live eBay "
                              "listing that buyers can purchase."})

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == _user["id"],
        )
        .first()
    )
    if not account:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "eBay is not connected."})

    def publish():
        credentials = user_credentials(db, account.user_id, "ebay")
        adapter = get_adapter("ebay")
        token = adapter.get_token(db, user_id=account.user_id,
                                  credentials=credentials)
        if not token:
            raise RuntimeError("eBay is not connected, or its token has expired.")
        marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                       or "EBAY_CA")
        return adapter.publish_offer(token, marketplace, offer_id)

    try:
        result = await asyncio.to_thread(publish)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})
    return {"ok": True, **result}


@api_router.delete("/books/drafts/{offer_id}")
async def books_draft_delete(offer_id: str, sku: str = "",
                             db: Session = Depends(get_db),
                             _user: dict = Depends(check_auth)):
    """Delete an unpublished offer. Reversible only in the sense that the draft can
    be created again -- nothing is live, so nothing is lost from eBay."""
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == _user["id"],
        )
        .first()
    )
    if not account:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "eBay is not connected."})

    def remove():
        credentials = user_credentials(db, account.user_id, "ebay")
        adapter = get_adapter("ebay")
        token = adapter.get_token(db, user_id=account.user_id,
                                  credentials=credentials)
        if not token:
            raise RuntimeError("eBay is not connected, or its token has expired.")
        marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                       or "EBAY_CA")
        return adapter.delete_draft(token, marketplace, offer_id, sku)

    try:
        await asyncio.to_thread(remove)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})
    return {"ok": True, "offer_id": offer_id}


@api_router.get("/books/drafts/{offer_id}")
async def books_draft_detail(offer_id: str, db: Session = Depends(get_db),
                             _user: dict = Depends(check_auth)):
    """One draft, for the edit form."""
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == _user["id"],
        )
        .first()
    )
    if not account:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "eBay is not connected."})

    def fetch():
        credentials = user_credentials(db, account.user_id, "ebay")
        adapter = get_adapter("ebay")
        token = adapter.get_token(db, user_id=account.user_id,
                                  credentials=credentials)
        if not token:
            raise RuntimeError("eBay is not connected, or its token has expired.")
        marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                       or "EBAY_CA")
        return adapter.get_draft(token, marketplace, offer_id)

    try:
        draft = await asyncio.to_thread(fetch)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})
    return {"ok": True, "draft": draft}


@api_router.put("/books/drafts/{offer_id}")
async def books_draft_update(offer_id: str, body: dict,
                             db: Session = Depends(get_db),
                             _user: dict = Depends(check_auth)):
    """Save edits to a draft. Nothing goes live: this only changes the draft."""
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    changes = body.get("changes") or {}
    if not isinstance(changes, dict) or not changes:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "No changes were given."})
    if "title" in changes and not str(changes.get("title") or "").strip():
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "A title is required."})
    if "price" in changes:
        try:
            if float(changes.get("price") or 0) <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return JSONResponse(status_code=400,
                                content={"ok": False,
                                         "error": "A price above zero is required."})

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == _user["id"],
        )
        .first()
    )
    if not account:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "eBay is not connected."})

    def save():
        credentials = user_credentials(db, account.user_id, "ebay")
        adapter = get_adapter("ebay")
        token = adapter.get_token(db, user_id=account.user_id,
                                  credentials=credentials)
        if not token:
            raise RuntimeError("eBay is not connected, or its token has expired.")
        marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                       or "EBAY_CA")
        sku = str(body.get("sku") or "").strip()
        if not sku:
            # Read it from the offer rather than trusting the caller's copy.
            sku = (adapter.get_draft(token, marketplace, offer_id) or {}).get("sku") or ""
        return adapter.update_draft(token, marketplace, offer_id, sku, changes)

    try:
        draft = await asyncio.to_thread(save)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})
    return {"ok": True, "draft": draft}


@api_router.post("/books/drafts/{offer_id}/photos")
async def books_draft_photos(offer_id: str, body: dict,
                             db: Session = Depends(get_db),
                             _user: dict = Depends(check_auth)):
    """Attach photos to a draft that has none.

    eBay refuses to publish a listing without at least one:

        errorId 25002 "Add at least 1 photo. More photos are better!"

    so a draft made before photos worked could not be published and had no way to
    be fixed short of recreating it.
    """
    from src.adapters import get_adapter
    from src.marketplace_sync import user_credentials
    from src.models import MarketplaceAccount

    from src.net_security import is_safe_display_url

    images = [str(u).strip() for u in (body.get("images") or []) if u]
    if not images:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "No photos were given."})
    if any(not is_safe_display_url(u) for u in images):
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "Invalid photo URL."})
    sku = str(body.get("sku") or "").strip()
    if not sku:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "A sku is required."})

    account = (
        db.query(MarketplaceAccount)
        .filter(
            MarketplaceAccount.platform == "ebay",
            MarketplaceAccount.user_id == _user["id"],
        )
        .first()
    )
    if not account:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "eBay is not connected."})

    def attach():
        credentials = user_credentials(db, account.user_id, "ebay")
        adapter = get_adapter("ebay")
        token = adapter.get_token(db, user_id=account.user_id,
                                  credentials=credentials)
        if not token:
            raise RuntimeError("eBay is not connected, or its token has expired.")
        marketplace = (adapter._resolve_marketplace(db, token, account.user_id)
                       or "EBAY_CA")
        return adapter.set_draft_images(token, marketplace, sku, images)

    try:
        stored = await asyncio.to_thread(attach)
    except Exception as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})
    return {"ok": True, "offer_id": offer_id, "images": stored}


@api_router.post("/accounts/sync-all")
async def sync_all_accounts(db: Session = Depends(get_db),
                            user: dict = Depends(check_auth)):
    """Sync every marketplace the caller has connected, in one action.

    One platform failing must not stop the others, so each result is reported
    separately: a partial sync that says which part failed is far more useful than
    a single "failed" that hides three successes.

    The same routine the background timer runs, so a manual sync and a scheduled
    one can never diverge in what they do.
    """
    from src.marketplace_sync import sync_all_threadsafe

    # Off the event loop: a sync is blocking HTTP that can run for tens of
    # seconds, and on the loop it would freeze the whole server for that long.
    summary = await asyncio.to_thread(sync_all_threadsafe, user["id"])
    if not summary["platforms"]:
        return JSONResponse(
            status_code=400,
            content={"ok": False,
                     "error": "No marketplaces connected yet. Connect one on the "
                              "My Accounts page first."},
        )
    failed = [p for p, r in summary["results"].items() if not r.get("success", True)]
    return {"ok": not failed, "synced": summary["platforms"],
            "failed": failed, "results": summary["results"]}


@api_router.post("/accounts/sync-all/start")
async def start_sync_all_accounts(user: dict = Depends(check_auth)):
    """Start a background sync for all connected marketplaces (avoids 524 timeouts)."""
    from src.marketplace_sync import start_sync_job

    started = start_sync_job(user["id"])
    if not started.get("ok"):
        return JSONResponse(status_code=400, content=started)
    return started


@api_router.post("/accounts/sync/start")
async def start_sync_account(body: dict, user: dict = Depends(check_auth)):
    """Start a background sync for a single marketplace (avoids 524 timeouts)."""
    from src.adapters import get_adapter
    from src.marketplace_sync import start_sync_job

    platform = (body.get("platform") or "").strip().lower()
    try:
        get_adapter(platform)
    except KeyError:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"Platform '{platform}' not supported yet"})
    started = start_sync_job(user["id"], platform=platform)
    if not started.get("ok"):
        return JSONResponse(status_code=400, content=started)
    return started


@api_router.get("/accounts/sync-jobs/{job_id}")
async def poll_sync_job(job_id: str, user: dict = Depends(check_auth)):
    """Poll status and real-time progress of a background sync job."""
    from src.marketplace_sync import get_sync_job

    job = get_sync_job(job_id, user["id"])
    if not job:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Sync job not found"})
    return {
        "ok": True,
        "job_id": job["job_id"],
        "status": job["status"],
        "stage": job.get("stage") or "",
        "percent": job.get("percent", 0),
        "result": job.get("result"),
        "error": job.get("error"),
    }


@api_router.post("/accounts/sync")
async def sync_account(body: dict, db: Session = Depends(get_db), user: dict = Depends(check_auth)):
    """Manually trigger a sync for the caller's own marketplace connection.

    Fetches new listings and stores them in the database.
    Body: ``{ "platform": "ebay" }`` or ``{ "platform": "etsy" }``

    Runs with the caller's credentials and their own stored tokens, so a sync
    can never pull from another user's shop.
    """
    from src.adapters import get_adapter
    from src.marketplace_sync import sync_one_for_user

    platform = (body.get("platform") or "").strip().lower()
    try:
        get_adapter(platform)
    except KeyError:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"Platform '{platform}' not supported yet"})

    try:
        # Same reasoning as sync-all: this blocks for as long as the marketplace
        # takes to answer, so it must not hold the event loop.
        result = await asyncio.to_thread(sync_one_for_user, user["id"], platform)
        err_list = list(result.get("errors") or [])
        if result.get("error"):
            err_list.append(str(result["error"]))
        sales = result.get("sales") or {}
        if sales.get("supported") and not sales.get("success") and sales.get("error"):
            err_list.append(f"Sales sync: {sales['error']}")
        ok = len(err_list) == 0
        payload = {"ok": ok, "platform": platform, "result": result}
        if err_list:
            payload["error"] = "; ".join(err_list)
        return payload
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})

@api_router.delete("/accounts/{platform}")
async def delete_marketplace_account(platform: str, db: Session = Depends(get_db),
                                     user: dict = Depends(check_auth)):
    """Disconnect one marketplace and delete just that marketplace's data.

    Removes the connection (OAuth tokens), the caller's API keys for that
    platform, and the listings synced from it in their solely-owned teams.
    Other marketplaces and the account itself are untouched.
    """
    from src.adapters import get_adapter
    from src.data_deletion import delete_marketplace_data

    platform = platform.strip().lower()
    try:
        get_adapter(platform)
    except KeyError:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": f"Platform '{platform}' not supported yet"},
        )

    summary = delete_marketplace_data(db, user["id"], platform)
    return {"ok": True, "platform": platform, "deleted": summary}

# -- Teams (shared inventory) --

@api_router.get("/teams")
async def get_teams(db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """The teams the current user belongs to, with each team's members and invite links."""
    teams = db.query(Team).filter(Team.id.in_(_user["team_ids"] or [0])).all()
    import secrets
    result = []
    for t in teams:
        if not t.invite_code:
            t.invite_code = _new_invite_code()
            db.commit()
        roles = {
            m.user_id: m.role
            for m in db.query(TeamMembership).filter(TeamMembership.team_id == t.id)
        }
        members = (
            db.query(User)
            .join(TeamMembership, TeamMembership.user_id == User.id)
            .filter(TeamMembership.team_id == t.id)
            .order_by(User.id)
            .all()
        )
        result.append({
            "id": t.id,
            "name": t.name,
            "invite_code": t.invite_code,
            "invite_url": f"{config.APP_BASE_URL}/join/{t.invite_code}",
            "role": roles.get(_user["id"], "member"),
            "members": [
                {**u.to_dict(), "role": roles.get(u.id, "member")}
                for u in members
            ],
        })
    return result


@api_router.post("/teams")
async def create_team(body: dict, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Create a new team; the creator becomes its owner."""
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Team name is required"})

    # Check duplicate team name within this user's teams
    user_team_names = {
        t.name.lower()
        for t in db.query(Team).join(TeamMembership, TeamMembership.team_id == Team.id)
        .filter(TeamMembership.user_id == _user["id"]).all()
    }
    if name.lower() in user_team_names:
        return JSONResponse(status_code=400, content={"ok": False, "error": f"You already have a team named '{name}'"})

    import secrets
    invite_code = _new_invite_code()
    team = Team(name=name, invite_code=invite_code,
                created_by_email=(_user.get("email") or "").lower() or None)
    db.add(team)
    db.flush()
    db.add(TeamMembership(team_id=team.id, user_id=_user["id"], role="owner"))
    db.commit()
    t_dict = team.to_dict()
    t_dict["invite_url"] = f"{config.APP_BASE_URL}/join/{team.invite_code}"
    return {"ok": True, "team": t_dict}


@api_router.post("/teams/{team_id}/members")
async def add_team_member(team_id: int, body: dict, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Add a member to a team by email (owner or admin only).

    If that person hasn't signed in yet, their user row is created up
    front — when they later sign in (Google) they land in the team
    automatically, so sharing just works.
    """
    if team_id not in _user["team_ids"]:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Team not found"})

    caller_m = db.query(TeamMembership).filter(
        TeamMembership.team_id == team_id,
        TeamMembership.user_id == _user["id"]
    ).first()
    is_owner = caller_m and caller_m.role == "owner"
    is_admin = bool(_user.get("is_admin") or _user.get("provider") == "local")
    if not (is_owner or is_admin):
        return JSONResponse(status_code=403, content={"ok": False, "error": "Only team owners or administrators can invite new members"})

    email = (body.get("email") or "").strip().lower()
    if not email:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Email is required"})
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        user = User(email=email, name=email.split("@")[0], provider="google")
        db.add(user)
        db.flush()
    exists = (
        db.query(TeamMembership)
        .filter(TeamMembership.team_id == team_id, TeamMembership.user_id == user.id)
        .first()
    )
    if exists:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Already a member of that team"})
    db.add(TeamMembership(team_id=team_id, user_id=user.id, role="member"))
    team = db.get(Team, team_id)
    if not team.invite_code:
        import secrets
        team.invite_code = _new_invite_code()
    db.commit()

    invite_url = f"{config.APP_BASE_URL}/join/{team.invite_code}"
    inviter_name = _user.get("name") or "A team member"
    invite_subject = f"Invitation to join team '{team.name}' on {config.APP_NAME}"
    invite_body = (
        f"Hi,\n\n"
        f"{inviter_name} has invited you to collaborate on team '{team.name}' in {config.APP_NAME}.\n\n"
        f"Click the link below to accept the invitation and sign in:\n"
        f"{invite_url}\n\n"
        f"Welcome to the team!"
    )

    email_sent = False
    email_error = ""
    if mailer.smtp_configured():
        email_sent, email_error = mailer.send_email(email, invite_subject, invite_body)

    return {
        "ok": True,
        "email_sent": email_sent,
        "email_error": email_error,
        "invite_url": invite_url,
        "invite_subject": invite_subject,
        "invite_body": invite_body,
        "team_name": team.name,
    }


@api_router.delete("/teams/{team_id}/members/{user_id}")
async def remove_team_member(team_id: int, user_id: int, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Remove a member from a team (must be team owner, the user leaving, or an administrator)."""
    if team_id not in _user["team_ids"]:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Team not found"})
    membership = (
        db.query(TeamMembership)
        .filter(TeamMembership.team_id == team_id, TeamMembership.user_id == user_id)
        .first()
    )
    if not membership:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Member not found"})

    caller_membership = db.query(TeamMembership).filter(
        TeamMembership.team_id == team_id,
        TeamMembership.user_id == _user["id"]
    ).first()
    is_owner = caller_membership and caller_membership.role == "owner"
    is_self = _user["id"] == user_id
    is_admin = bool(_user.get("is_admin") or _user.get("provider") == "local")
    if not (is_owner or is_self or is_admin):
        return JSONResponse(status_code=403, content={"ok": False, "error": "Only team owners or administrators can remove other members"})

    if membership.role == "owner":
        owner_count = (
            db.query(TeamMembership)
            .filter(TeamMembership.team_id == team_id, TeamMembership.role == "owner")
            .count()
        )
        if owner_count <= 1:
            return JSONResponse(status_code=400, content={"ok": False, "error": "Cannot remove the last owner"})
    db.delete(membership)
    db.commit()
    return {"ok": True}


@api_router.post("/teams/{team_id}/invite-code")
async def regenerate_invite_code(team_id: int, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Regenerate the shareable invite link for a team (owner only)."""
    if team_id not in _user["team_ids"]:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Team not found"})
    membership = db.query(TeamMembership).filter(
        TeamMembership.team_id == team_id,
        TeamMembership.user_id == _user["id"],
    ).first()
    if not membership or membership.role != "owner":
        return JSONResponse(status_code=403, content={"ok": False, "error": "Only team owners can regenerate invite links"})
    import secrets
    team = db.get(Team, team_id)
    team.invite_code = _new_invite_code()
    db.commit()
    return {
        "ok": True,
        "invite_code": team.invite_code,
        "invite_url": f"{config.APP_BASE_URL}/join/{team.invite_code}",
    }


@api_router.post("/teams/join")
async def join_team_api(body: dict, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Join a team via invite code."""
    code = (body.get("invite_code") or "").strip()
    if not _looks_like_invite_code(code):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Invite code is required"})
    team = db.query(Team).filter(Team.invite_code == code).first()
    if not team:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Invalid team invite code"})
    exists = db.query(TeamMembership).filter(
        TeamMembership.team_id == team.id,
        TeamMembership.user_id == _user["id"],
    ).first()
    if exists:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Already a member of this team"})
    db.add(TeamMembership(team_id=team.id, user_id=_user["id"], role="member"))
    db.commit()
    return {"ok": True, "team": team.to_dict()}


# -- Team join requests (ask to join by naming the owner's email) --
#
# Deliberately never reveals a team name to a requester before approval, so
# knowing an owner's address proves nothing about the team behind it.

@api_router.post("/onboarding/create-team")
async def onboarding_create_team(db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Give a new account its own private workspace."""
    if _user.get("team_ids"):
        return {"ok": True, "already_onboarded": True, "redirect": "/dashboard"}
    db_user = db.query(User).filter(User.id == _user["id"]).first()
    if db_user is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "User not found"})
    team = _ensure_user_tenant_membership(db, db_user, "")
    db.commit()
    return {"ok": True, "redirect": "/dashboard", "team_id": team.id if team else None}


@api_router.post("/onboarding/request-access")
async def onboarding_request_access(
    body: dict,
    request: Request,
    db: Session = Depends(get_db),
    _user: dict = Depends(check_auth),
):
    """Ask to join a team by naming its creator's email address.

    Rate limited per requester, per target team, per source IP and globally.
    The response never discloses whether the address matched a team.
    """
    # Generic response used for both "sent" and "no match", so this endpoint
    # cannot be used to enumerate which emails own teams.
    generic_ok = {
        "ok": True,
        "message": "Request sent. The team owner will review it.",
    }

    owner_email = (body.get("owner_email") or "").strip().lower()
    description = _sanitize_description(body.get("description"))

    if not owner_email or "@" not in owner_email or len(owner_email) > 255:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Enter a valid email address"})
    if len(description) < DESCRIPTION_MIN_LENGTH:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": f"Please add a short note (at least {DESCRIPTION_MIN_LENGTH} characters)"},
        )

    # --- rate limits (all four axes, checked before any write) ---
    requester_key = str(_user["id"])
    peer_ip = client_ip(request)

    for limit, key in (
        ("user_burst", requester_key),
        ("user_daily", requester_key),
        ("ip_daily", peer_ip),
        ("global_daily", "all"),
    ):
        if not _rate_check(key, limit):
            retry = _rate_retry_after(key, limit)
            return JSONResponse(
                status_code=429,
                content={
                    "ok": False,
                    "error": "Too many join requests. Please try again later.",
                    "retry_after_seconds": retry,
                },
                headers={"Retry-After": str(retry)},
            )

    # Find teams whose creator matches. No name is returned to the caller.
    candidate_teams = (
        db.query(Team)
        .filter(Team.created_by_email == owner_email)
        .all()
    )

    # A requester may not ask to join a team they are already in.
    my_team_ids = set(_user.get("team_ids") or [])
    created = 0
    for team in candidate_teams:
        if team.id in my_team_ids:
            continue
        # Per-target-team limits, applied only to teams that actually exist so
        # a wrong address cannot consume another team's budget.
        if not _rate_check(str(team.id), "team_hourly"):
            retry = _rate_retry_after(str(team.id), "team_hourly")
            return JSONResponse(
                status_code=429,
                content={
                    "ok": False,
                    "error": "This team has received too many requests. Please try again later.",
                    "retry_after_seconds": retry,
                },
                headers={"Retry-After": str(retry)},
            )
        if not _rate_check(str(team.id), "team_daily"):
            retry = _rate_retry_after(str(team.id), "team_daily")
            return JSONResponse(
                status_code=429,
                content={
                    "ok": False,
                    "error": "This team has received too many requests. Please try again later.",
                    "retry_after_seconds": retry,
                },
                headers={"Retry-After": str(retry)},
            )

        # One open request per (team, requester): re-submitting updates the note.
        existing = (
            db.query(TeamJoinRequest)
            .filter(
                TeamJoinRequest.team_id == team.id,
                TeamJoinRequest.requester_user_id == _user["id"],
                TeamJoinRequest.status == TeamJoinRequest.STATUS_PENDING,
            )
            .first()
        )
        if existing is not None:
            existing.description = description
            existing.owner_email = owner_email
            created += 1
            continue

        db.add(TeamJoinRequest(
            team_id=team.id,
            requester_user_id=_user["id"],
            owner_email=owner_email,
            description=description,
            status=TeamJoinRequest.STATUS_PENDING,
        ))
        created += 1

    db.commit()
    # Same shape whether or not anything matched.
    return generic_ok


@api_router.get("/join-requests")
async def list_join_requests(
    team: str = None,
    db: Session = Depends(get_db),
    _user: dict = Depends(check_auth),
):
    """Pending join requests for teams the caller owns (owners only)."""
    owned_ids = [
        m.team_id
        for m in db.query(TeamMembership).filter(
            TeamMembership.user_id == _user["id"],
            TeamMembership.role == "owner",
        )
    ]
    if not owned_ids:
        return {"requests": [], "pending_count": 0}

    query = db.query(TeamJoinRequest).filter(TeamJoinRequest.team_id.in_(owned_ids))
    if team:
        try:
            wanted = int(team)
        except (TypeError, ValueError):
            wanted = -1
        if wanted not in owned_ids:
            return JSONResponse(status_code=404, content={"ok": False, "error": "Team not found"})
        query = query.filter(TeamJoinRequest.team_id == wanted)

    rows = query.order_by(TeamJoinRequest.created_at.desc()).limit(200).all()

    requester_ids = {r.requester_user_id for r in rows}
    requesters = {
        u.id: u
        for u in db.query(User).filter(User.id.in_(requester_ids or [0])).all()
    }

    items = []
    for r in rows:
        requester = requesters.get(r.requester_user_id)
        items.append({
            **r.to_dict(),
            "requester_name": (requester.name or requester.email) if requester else "(removed user)",
            "requester_email": requester.email if requester else "",
        })
    pending = sum(1 for r in rows if r.status == TeamJoinRequest.STATUS_PENDING)
    return {"requests": items, "pending_count": pending}


@api_router.post("/join-requests/{request_id}/{decision}")
async def decide_join_request(
    request_id: int,
    decision: str,
    db: Session = Depends(get_db),
    _user: dict = Depends(check_auth),
):
    """Approve or deny a join request. Only an owner of that team may decide."""
    if decision not in ("approve", "deny"):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Unknown decision"})

    join_request = db.get(TeamJoinRequest, request_id)
    if join_request is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Request not found"})

    # Authorisation is re-derived from the DB, never from the request body.
    membership = (
        db.query(TeamMembership)
        .filter(
            TeamMembership.team_id == join_request.team_id,
            TeamMembership.user_id == _user["id"],
            TeamMembership.role == "owner",
        )
        .first()
    )
    if membership is None:
        return JSONResponse(status_code=403, content={"ok": False, "error": "Only the team owner can decide this request"})

    if join_request.status != TeamJoinRequest.STATUS_PENDING:
        return JSONResponse(status_code=400, content={"ok": False, "error": "That request has already been decided"})

    if decision == "approve":
        already = (
            db.query(TeamMembership)
            .filter(
                TeamMembership.team_id == join_request.team_id,
                TeamMembership.user_id == join_request.requester_user_id,
            )
            .first()
        )
        if already is None:
            db.add(TeamMembership(
                team_id=join_request.team_id,
                user_id=join_request.requester_user_id,
                role="member",
            ))
        join_request.status = TeamJoinRequest.STATUS_APPROVED
    else:
        join_request.status = TeamJoinRequest.STATUS_DENIED

    join_request.decided_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "status": join_request.status}


# -- Image uploads --

def _apply_exif_orientation(contents: bytes, ext: str) -> bytes:
    """Return the image with its EXIF orientation baked into the pixels.

    Phone cameras record orientation as metadata rather than rotating the pixels, so
    a photo that looks upright in the camera app can appear on its side everywhere
    else -- including on the eBay listing. Applying it here fixes every upload at
    once, rather than relying on the seller to spot and correct it.

    Anything that cannot be decoded is returned untouched: a listing with a
    sideways photo is better than a failed upload.
    """
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        return contents
    try:
        import io as _io

        from PIL import Image, ImageOps

        with Image.open(_io.BytesIO(contents)) as image:
            # Tested explicitly rather than comparing the transposed result to the
            # original: Pillow does not promise to return the same object when there
            # is nothing to do, so that check re-encoded every photo for nothing.
            orientation = (image.getexif() or {}).get(274)
            if not orientation or orientation == 1:
                return contents          # already upright, or no tag at all

            oriented = ImageOps.exif_transpose(image)
            buffer = _io.BytesIO()
            fmt = "PNG" if ext == ".png" else ("WEBP" if ext == ".webp" else "JPEG")
            save_kwargs = {"quality": 92} if fmt in ("JPEG", "WEBP") else {}
            if oriented.mode in ("RGBA", "P") and fmt == "JPEG":
                oriented = oriented.convert("RGB")
            oriented.save(buffer, format=fmt, **save_kwargs)
            return buffer.getvalue()
    except Exception:
        return contents


@api_router.post("/upload")
async def upload_image(file: UploadFile = File(...), _user: dict = Depends(check_auth)):
    """Upload an image for a listing.

    Stored to local disk or an S3 bucket depending on UPLOAD_BACKEND. The
    returned URL is what the front-end should use, so callers do not need to
    know which backend is active.
    """
    import os

    if not file.filename:
        return JSONResponse(status_code=400, content={"ok": False, "error": "No file uploaded"})

    sanitized_filename = os.path.basename(file.filename)
    ext = os.path.splitext(sanitized_filename)[1].lower()
    allowed_exts = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
    if ext not in allowed_exts:
        # HEIC is called out separately because it is the most common real
        # case: an iPhone set to "High Efficiency" photographs in HEIC, which
        # the standard library cannot decode, so the file must be converted
        # before it can be accepted. Without this the user just sees a generic
        # "unsupported extension" and has no idea why.
        if ext in {".heic", ".heif"}:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "HEIC photos aren't supported. On iOS, Settings → Camera → "
                             "Formats → 'Most Compatible' makes the camera shoot JPEG. "
                             "Otherwise convert the photo before uploading.",
                },
            )
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": f"Unsupported image extension '{ext}'. Allowed: {', '.join(sorted(allowed_exts))}"},
        )

    MAX_FILE_SIZE = 15 * 1024 * 1024  # 15 MB
    contents = await file.read(MAX_FILE_SIZE + 1)
    if len(contents) > MAX_FILE_SIZE:
        return JSONResponse(status_code=413, content={"ok": False, "error": "File size exceeds the 15 MB limit"})
    if len(contents) == 0:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Uploaded file is empty"})

    # Validate image header magic bytes to prevent polyglot / malicious payloads
    def is_valid_image(data: bytes, extension: str) -> bool:
        if extension in {".jpg", ".jpeg"}:
            return data.startswith(b"\xff\xd8\xff")
        if extension == ".png":
            return data.startswith(b"\x89PNG\r\n\x1a\n")
        if extension == ".gif":
            return data.startswith(b"GIF87a") or data.startswith(b"GIF89a")
        if extension == ".webp":
            return len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
        if extension == ".bmp":
            return data.startswith(b"BM")
        return False

    if not is_valid_image(contents, ext):
        return JSONResponse(status_code=400, content={"ok": False, "error": "File content does not match a valid image format"})

    # A phone stores which way up it was held in EXIF, not in the pixels. Nothing
    # applied that, so portrait photos arrived sideways on the listing -- the camera
    # showed them upright and every other viewer disagreed. Baking the rotation into
    # the pixels once, here, means the seller does not have to notice and correct it.
    contents = _apply_exif_orientation(contents, ext)

    # Storage location is pluggable: local disk, or an S3 bucket. Validation
    # above is unchanged either way.
    try:
        url = storage.save_image(contents, ext)
    except storage.StorageError as exc:
        return JSONResponse(
            status_code=502,
            content={"ok": False, "error": f"Could not store the image — {exc}"},
        )

    return {"ok": True, "url": url}


# -- Listings (creation, update, delete, local sales) --

@api_router.post("/listings/manual")
async def create_manual_listing(body: dict, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Create a manual listing or local sale entry directly in the dashboard."""
    import secrets
    title = (body.get("title") or "").strip()
    if not title:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Title is required"})

    price_cents = body.get("price_cents")
    if price_cents is None:
        try:
            price_val = float(body.get("price") or body.get("price_usd") or 0)
            price_cents = int(round(price_val * 100))
        except (ValueError, TypeError):
            price_cents = 0
    else:
        try:
            price_cents = int(price_cents)
        except (ValueError, TypeError):
            return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid price"})
    price_cents = max(0, price_cents)

    currency = (body.get("currency") or config.DEFAULT_CURRENCY or "CAD").upper().strip()[:10]

    # Platforms: array of cross-listed channels (e.g. ["ebay", "etsy", "facebook"])
    platforms_raw = body.get("platforms")
    cleaned_platforms = []
    if isinstance(platforms_raw, list):
        for p in platforms_raw:
            if isinstance(p, str) and p.strip():
                cleaned_platforms.append(p.strip().lower()[:30])
    if not cleaned_platforms:
        cleaned_platforms = [(body.get("platform") or "local").lower().strip()[:30]]
    platform = cleaned_platforms[0]

    status = (body.get("status") or "active").lower().strip()
    if status not in ("active", "sold", "draft", "ended", "written_off"):
        status = "active"
    is_sold = status == "sold" or bool(body.get("is_sold"))
    try:
        quantity = max(0, int(body.get("quantity") if body.get("quantity") is not None else (0 if is_sold else 1)))
    except (ValueError, TypeError):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid quantity"})

    # Cost & Investment tracking (what we bought it for + parts/repairs)
    purchase_price_cents = body.get("purchase_price_cents")
    if purchase_price_cents is None:
        try:
            purchase_val = float(body.get("purchase_price") or body.get("cost") or 0)
            purchase_price_cents = int(round(purchase_val * 100))
        except (ValueError, TypeError):
            purchase_price_cents = 0
    else:
        try:
            purchase_price_cents = int(purchase_price_cents)
        except (ValueError, TypeError):
            return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid purchase price"})
    purchase_price_cents = max(0, purchase_price_cents)

    parts_raw = body.get("parts") or []
    cleaned_parts = []
    parts_cost_cents = 0
    if isinstance(parts_raw, list):
        for p in parts_raw:
            if not isinstance(p, dict):
                continue
            desc = (p.get("description") or p.get("name") or "").strip()
            if not desc:
                continue
            c_cents = p.get("cost_cents")
            if c_cents is None:
                try:
                    c_cents = int(round(float(p.get("cost") or 0) * 100))
                except (ValueError, TypeError):
                    c_cents = 0
            else:
                try:
                    c_cents = int(c_cents)
                except (ValueError, TypeError):
                    c_cents = 0
            c_cents = max(0, c_cents)
            cleaned_parts.append({
                "description": desc,
                "cost_cents": c_cents,
                "cost": round(c_cents / 100, 2),
            })
            parts_cost_cents += c_cents

    user_team_ids = _user.get("team_ids") or []
    if not user_team_ids:
        return JSONResponse(status_code=400, content={"ok": False, "error": "You must belong to a team to create listings"})

    team_id = body.get("team_id")
    if team_id:
        try:
            team_id = int(team_id)
            if team_id not in user_team_ids:
                return JSONResponse(status_code=404, content={"ok": False, "error": "Team not found"})
        except (ValueError, TypeError):
            team_id = None
    if not team_id:
        team_id = user_team_ids[0]

    from src.net_security import is_safe_display_url

    sku = (body.get("sku") or "").strip()
    description = (body.get("description") or "").strip()
    category = (body.get("category") or "Local Sales").strip()
    image_url = (body.get("image_url") or "").strip() or "/static/img/placeholder.svg"
    if not is_safe_display_url(image_url):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid image_url"})

    platform_listing_id = sku or f"LOCAL-{secrets.token_hex(4).upper()}"

    listing = Listing(
        platform=platform,
        platforms_json=cleaned_platforms,
        platform_listing_id=platform_listing_id,
        title=title,
        description=description,
        price_cents=price_cents,
        price_raw=f"{currency} {price_cents / 100:.2f}",
        currency=currency,
        purchase_price_cents=purchase_price_cents,
        parts_cost_cents=parts_cost_cents,
        parts_json=cleaned_parts,
        status="sold" if is_sold else status,
        is_sold=is_sold,
        sold_at=datetime.utcnow() if is_sold else None,
        available_quantity=quantity,
        views_count=1,
        image_url=image_url,
        images_json=[image_url],
        category=category,
        sku=sku,
        team_id=team_id,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.add(listing)
    db.commit()
    db.refresh(listing)
    return {"ok": True, "listing": listing.to_dict()}


def _check_listing_access(listing, _user: dict, db: Session) -> bool:
    """Return True if caller has authorized access to this listing within their tenant teams."""
    if not listing:
        return False
    user_team_ids = _user.get("team_ids") or []
    # If unassigned legacy listing and caller is admin, claim it into admin team
    if not listing.team_id and (_user.get("is_admin") or _user.get("provider") == "local") and user_team_ids:
        listing.team_id = user_team_ids[0]
        db.commit()
    return bool(listing.team_id and listing.team_id in user_team_ids)


@api_router.post("/listings/{listing_id}/mark-sold")
async def mark_listing_sold(listing_id: int, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Quickly mark a listing as sold (e.g. for a local in-person cash sale)."""
    listing = db.get(Listing, listing_id)
    if not _check_listing_access(listing, _user, db):
        return JSONResponse(status_code=404, content={"ok": False, "error": "Listing not found"})

    listing.status = "sold"
    listing.is_sold = True
    listing.sold_at = datetime.utcnow()
    listing.available_quantity = max(0, listing.available_quantity - 1)
    listing.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "listing": listing.to_dict()}


@api_router.post("/listings/{listing_id}/write-off")
async def write_off_listing(listing_id: int, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Mark a listing as written off (unsellable, damaged, obsolete inventory loss)."""
    listing = db.get(Listing, listing_id)
    if not _check_listing_access(listing, _user, db):
        return JSONResponse(status_code=404, content={"ok": False, "error": "Listing not found"})

    listing.status = "written_off"
    listing.is_sold = False
    listing.written_off_at = datetime.utcnow()
    listing.available_quantity = 0
    listing.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "listing": listing.to_dict()}


@api_router.post("/listings/{listing_id}/restore")
async def restore_listing(listing_id: int, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Restore a written-off or ended listing back to active status."""
    listing = db.get(Listing, listing_id)
    if not _check_listing_access(listing, _user, db):
        return JSONResponse(status_code=404, content={"ok": False, "error": "Listing not found"})

    listing.status = "active"
    listing.is_sold = False
    listing.written_off_at = None
    if listing.available_quantity <= 0:
        listing.available_quantity = 1
    listing.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "listing": listing.to_dict()}


@api_router.delete("/listings/{listing_id}")
async def delete_listing(listing_id: int, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Delete a listing from the dashboard inventory."""
    listing = db.get(Listing, listing_id)
    if not _check_listing_access(listing, _user, db):
        return JSONResponse(status_code=404, content={"ok": False, "error": "Listing not found"})

    db.delete(listing)
    db.commit()
    return {"ok": True}


# -- Listing groups (same item across marketplaces) --

def _group_members(db: Session, group_id: int) -> list:
    """The listings in a group, ordered so the representative is first."""
    return (
        db.query(Listing)
        .filter(Listing.group_id == group_id)
        .order_by(Listing.id)
        .all()
    )


def _serialise_group(db: Session, group_id: int, allowed_team_ids: list = None) -> dict:
    """A group summary: one card, members listed inside."""
    from src.models import ListingGroup

    members = _group_members(db, group_id)
    if allowed_team_ids is not None:
        members = [m for m in members if m.team_id in allowed_team_ids]
    if not members:
        return {"id": group_id, "members": [], "representative": None}

    group = db.get(ListingGroup, group_id)
    # The oldest member is the representative; its title/image represent the
    # group on the card, and its price is the card's headline price.
    representative = members[0]

    # A member sold on one channel while others are still live means the seller
    # must delist the remaining channels. Surface that, because the natural
    # consequence of a group is that eBay/Etsy/FB describe ONE unit.
    sold_platforms = sorted({
        m.platform for m in members
        if m.is_sold or (m.status or "").lower() == "sold"
    })
    active_platforms = sorted({
        m.platform for m in members
        if not (m.is_sold or (m.status or "").lower() in ("sold", "written_off"))
    })
    any_written_off = any((m.status or "").lower() == "written_off" for m in members)

    return {
        "id": group_id,
        "representative_id": representative.id,
        "member_count": len(members),
        "platforms": sorted({m.platform for m in members}),
        "members": [m.to_dict() for m in members],
        "available_quantity": group.available_quantity if group else representative.available_quantity,
        "purchase_price_cents": group.purchase_price_cents if group else 0,
        "parts_cost_cents": group.parts_cost_cents if group else 0,
        "total_cost_cents": group.total_cost_cents if group else 0,
        "missing_cost": not (group.has_cost if group else representative.has_cost),
        "sold_platforms": sold_platforms,
        "active_platforms": active_platforms,
        # True when one channel sold but the item is still live elsewhere.
        "needs_delist": bool(sold_platforms and active_platforms),
        "all_sold": bool(sold_platforms and not active_platforms),
        "written_off": any_written_off,
    }


@api_router.post("/listings/bulk-cost")
async def bulk_cost(body: dict, db: Session = Depends(get_db),
                    _user: dict = Depends(check_auth)):
    """Set the cost of goods on several listings at once.

    Two modes, because both are real ways of buying stock:

      ``each``   every selected listing cost the same -- 30 books at $2 each
      ``total``  one amount paid for the lot, divided between them -- 30 books, $60

    Tenant-scoped the same way as grouping: every id must belong to one of the
    caller's teams, and a partial match is refused rather than quietly applying to
    the ones that did.
    """
    from src.models import Listing

    raw_ids = body.get("listing_ids") or []
    try:
        ids = sorted({int(i) for i in raw_ids})
    except (TypeError, ValueError):
        return JSONResponse(status_code=400,
                            content={"ok": False,
                                     "error": "listing_ids must be whole numbers."})
    if not ids:
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "No listings were selected."})

    mode = str(body.get("mode") or "each").strip().lower()
    if mode not in ("each", "total"):
        return JSONResponse(status_code=400,
                            content={"ok": False,
                                     "error": "mode must be 'each' or 'total'."})
    try:
        amount_cents = int(round(float(body.get("amount") or 0) * 100))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400,
                            content={"ok": False, "error": "amount must be a number."})
    if amount_cents < 0:
        return JSONResponse(status_code=400,
                            content={"ok": False,
                                     "error": "A negative cost is not a cost."})

    user_team_ids = _user.get("team_ids") or []
    if not user_team_ids:
        return JSONResponse(status_code=404,
                            content={"ok": False, "error": "No listings were found."})

    rows = (db.query(Listing)
            .filter(Listing.id.in_(ids), Listing.team_id.in_(user_team_ids))
            .all())
    # 404 rather than 403, matching the rest of the app: whether a listing exists on
    # another team is not something a caller should be able to probe for.
    if len(rows) != len(ids):
        return JSONResponse(
            status_code=404,
            content={"ok": False,
                     "error": "Some of those listings were not found. Nothing was "
                              "changed."})

    # Divided, not apportioned with a remainder: a third of $1.00 is 33c and a cent
    # goes unassigned, which is better than one listing silently costing a cent more
    # than the others.
    # Half-up on integer cents, not round(): Python rounds halves to even, so $1.00
    # over 8 would store 12c while the page's preview (JavaScript, half-up) promised
    # 13c. The preview has to match what is stored.
    each = (amount_cents if mode == "each"
            else (amount_cents + len(rows) // 2) // len(rows))
    for row in rows:
        row.purchase_price_cents = each
    db.commit()

    return {
        "ok": True,
        "updated": len(rows),
        "mode": mode,
        "per_listing_cents": each,
        "total_cents": each * len(rows),
        "entered_cents": amount_cents,
    }


@api_router.post("/listings/group")
async def group_listings(body: dict, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Link several listings as the same item across marketplaces.

    Body: ``{ "listing_ids": [1, 2, 3] }``. Requires at least two distinct ids.
    Creates (or adds to) a group whose shared COGS and stock are counted once.

    Tenant-scoped: every id must belong to the caller's teams, and a group is
    never formed across teams.
    """
    from src.models import ListingGroup

    raw_ids = body.get("listing_ids") or []
    try:
        ids = sorted({int(i) for i in raw_ids})
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "error": "listing_ids must be integers"})

    if len(ids) < 2:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Pick at least two listings to group"})

    user_team_ids = _user.get("team_ids") or []
    rows = db.query(Listing).filter(Listing.id.in_(ids)).all()
    if len(rows) != len(ids):
        return JSONResponse(status_code=404, content={"ok": False, "error": "One or more listings not found"})
    for l in rows:
        if not l.team_id or l.team_id not in user_team_ids:
            return JSONResponse(status_code=403, content={"ok": False, "error": "You do not have access to one of these listings"})

    # A group can only span one team: sharing a unit across teams would leak one
    # team's inventory into another.
    teams = {l.team_id for l in rows}
    if len(teams) > 1:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Grouped listings must belong to the same team"})

    # Determine the group: reuse an existing group if every target already shares
    # one, otherwise create a new group and move every target into it.
    existing_groups = {l.group_id for l in rows if l.group_id}
    if len(existing_groups) == 1:
        group_id = existing_groups.pop()
    else:
        # Start from the cheapest-to-adopt shape: seed the new group's shared
        # COGS/quantity from whichever listing already has a purchase price.
        cost_seed = next((l for l in rows if (l.purchase_price_cents or 0) > 0), rows[0])
        group = ListingGroup(
            purchase_price_cents=cost_seed.purchase_price_cents or 0,
            parts_cost_cents=cost_seed.parts_cost_cents or 0,
            parts_json=cost_seed.parts_json or [],
            available_quantity=cost_seed.available_quantity or 1,
        )
        db.add(group)
        db.flush()
        group_id = group.id

    for l in rows:
        l.group_id = group_id
        l.updated_at = datetime.utcnow()
    db.commit()

    return {"ok": True, "group": _serialise_group(db, group_id)}


@api_router.post("/listings/{listing_id}/ungroup")
async def ungroup_listing(listing_id: int, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Remove one listing from its group (the rest stay grouped)."""
    listing = db.get(Listing, listing_id)
    if not _check_listing_access(listing, _user, db):
        return JSONResponse(status_code=404, content={"ok": False, "error": "Listing not found"})

    if not listing.group_id:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Listing is not grouped"})

    old_group = listing.group_id
    listing.group_id = None
    listing.updated_at = datetime.utcnow()
    db.commit()

    # A one-member group is no longer a group; drop its shared row.
    remaining = _group_members(db, old_group)
    if len(remaining) < 2:
        from src.models import ListingGroup
        for l in remaining:
            l.group_id = None
        g = db.get(ListingGroup, old_group)
        if g:
            db.delete(g)
        db.commit()

    return {"ok": True}


@api_router.put("/listings/group/{group_id}")
async def update_group(group_id: int, body: dict, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Update a group's shared COGS and stock. The value applies to every member."""
    from src.models import ListingGroup

    group = db.get(ListingGroup, group_id)
    if not group:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Group not found"})

    # Ownership: the caller must own at least one member (and thereby the team).
    members = _group_members(db, group_id)
    user_team_ids = _user.get("team_ids") or []
    if not any(m.team_id in user_team_ids for m in members):
        return JSONResponse(status_code=403, content={"ok": False, "error": "You do not have access to this group"})

    if "purchase_price_cents" in body or "purchase_price" in body:
        if "purchase_price_cents" in body:
            try:
                group.purchase_price_cents = max(0, int(body["purchase_price_cents"]))
            except (TypeError, ValueError):
                return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid purchase_price_cents"})
        else:
            try:
                group.purchase_price_cents = max(0, int(round(float(body["purchase_price"]) * 100)))
            except (TypeError, ValueError):
                return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid purchase_price"})

    if "parts" in body:
        parts_raw = body.get("parts") or []
        cleaned, parts_total = [], 0
        if isinstance(parts_raw, list):
            for p in parts_raw:
                if not isinstance(p, dict):
                    continue
                desc = (p.get("description") or p.get("name") or "").strip()
                if not desc:
                    continue
                c = p.get("cost_cents")
                if c is None:
                    try:
                        c = int(round(float(p.get("cost") or 0) * 100))
                    except (TypeError, ValueError):
                        c = 0
                else:
                    try:
                        c = int(c)
                    except (TypeError, ValueError):
                        c = 0
                c = max(0, c)
                cleaned.append({"description": desc, "cost_cents": c, "cost": round(c / 100, 2)})
                parts_total += c
        group.parts_json = cleaned
        group.parts_cost_cents = parts_total

    if "available_quantity" in body:
        try:
            group.available_quantity = max(0, int(body["available_quantity"]))
        except (TypeError, ValueError):
            return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid available_quantity"})

    group.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "group": _serialise_group(db, group_id, allowed_team_ids=user_team_ids)}


@api_router.put("/listings/{listing_id}")
async def update_listing(listing_id: int, body: dict, db: Session = Depends(get_db), _user: dict = Depends(check_auth)):
    """Update a listing (team assignment, purchase price, parts & repairs, price)."""
    listing = db.get(Listing, listing_id)
    if not _check_listing_access(listing, _user, db):
        return JSONResponse(status_code=404, content={"ok": False, "error": "Listing not found"})
    user_team_ids = _user.get("team_ids") or []

    if "team_id" in body:
        new_team = body["team_id"]
        if new_team is None:
            return JSONResponse(status_code=400, content={"ok": False, "error": "Listings must be assigned to a valid team"})
        try:
            new_team = int(new_team)
        except (TypeError, ValueError):
            return JSONResponse(status_code=400, content={"ok": False, "error": "team_id must be a number"})
        if new_team not in user_team_ids:
            return JSONResponse(status_code=404, content={"ok": False, "error": "Target team not found or unauthorized"})
        if listing.team_id != new_team and listing.group_id is not None:
            # Never leave a listing in a ListingGroup belonging to another team.
            from src.models import ListingGroup
            old_gid = listing.group_id
            listing.group_id = None
            remaining = [m for m in _group_members(db, old_gid) if m.id != listing.id]
            if len(remaining) < 2:
                for m in remaining:
                    m.group_id = None
                old_grp = db.get(ListingGroup, old_gid)
                if old_grp:
                    db.delete(old_grp)
        listing.team_id = new_team

    if "purchase_price" in body or "purchase_price_cents" in body:
        purchase_cents = body.get("purchase_price_cents")
        if purchase_cents is None:
            try:
                purchase_val = float(body.get("purchase_price") or 0)
                purchase_cents = int(round(purchase_val * 100))
            except (ValueError, TypeError):
                purchase_cents = 0
        listing.purchase_price_cents = max(0, int(purchase_cents))

    if "cost_is_free" in body:
        listing.cost_is_free = bool(body["cost_is_free"])
        if listing.cost_is_free:
            # "Free" means the purchase cost is known to be nothing. Keeping a
            # stale amount would contradict the flag and skew total investment
            # and profit, which are read from the cents field.
            listing.purchase_price_cents = 0

    def _parse_cents(cents_key: str, major_key: str, default_val: int = 0) -> int:
        raw = body.get(cents_key)
        if raw is None:
            try:
                raw = int(round(float(body.get(major_key) or 0) * 100))
            except (ValueError, TypeError):
                raw = default_val
        else:
            try:
                raw = int(raw)
            except (ValueError, TypeError):
                raw = default_val
        return max(0, int(raw))

    economics_edited = False

    if "shipping_cost" in body or "shipping_cost_cents" in body:
        # Postage the seller paid out of pocket. The marketplace's payout already
        # nets off its own fees and the buyer's shipping, so only this figure is
        # subtracted on top of cost of goods.
        listing.shipping_cost_cents = _parse_cents("shipping_cost_cents", "shipping_cost")
        economics_edited = True

    if "shipping_charged" in body or "shipping_charged_cents" in body:
        listing.shipping_charged_cents = _parse_cents("shipping_charged_cents", "shipping_charged")
        economics_edited = True

    if "fees" in body or "fees_cents" in body:
        listing.fees_cents = _parse_cents("fees_cents", "fees")
        economics_edited = True

    if "ad_fees" in body or "ad_fees_cents" in body:
        listing.ad_fees_cents = _parse_cents("ad_fees_cents", "ad_fees")
        economics_edited = True

    if "discount" in body or "discount_cents" in body:
        listing.discount_cents = _parse_cents("discount_cents", "discount")
        economics_edited = True

    if "original_price" in body or "original_price_cents" in body:
        listing.original_price_cents = _parse_cents("original_price_cents", "original_price")
        economics_edited = True

    if "refund" in body or "refund_cents" in body:
        listing.refund_cents = _parse_cents("refund_cents", "refund")
        economics_edited = True

    if "net_payout" in body or "net_payout_cents" in body:
        listing.net_payout_cents = _parse_cents("net_payout_cents", "net_payout")
        economics_edited = True

    if "economics_manual_override" in body:
        listing.economics_manual_override = bool(body["economics_manual_override"])
    elif economics_edited and listing.is_sold:
        listing.economics_manual_override = True

    if "parts" in body:
        parts_raw = body.get("parts") or []
        cleaned_parts = []
        parts_cost_cents = 0
        if isinstance(parts_raw, list):
            for p in parts_raw:
                if not isinstance(p, dict):
                    continue
                desc = (p.get("description") or p.get("name") or "").strip()
                if not desc:
                    continue
                c_cents = p.get("cost_cents")
                if c_cents is None:
                    try:
                        c_cents = int(round(float(p.get("cost") or 0) * 100))
                    except (ValueError, TypeError):
                        c_cents = 0
                else:
                    try:
                        c_cents = int(c_cents)
                    except (ValueError, TypeError):
                        c_cents = 0
                c_cents = max(0, c_cents)
                cleaned_parts.append({
                    "description": desc,
                    "cost_cents": c_cents,
                    "cost": round(c_cents / 100, 2),
                })
                parts_cost_cents += c_cents
        listing.parts_cost_cents = parts_cost_cents
        listing.parts_json = cleaned_parts

    if "price" in body or "price_cents" in body:
        p_cents = body.get("price_cents")
        if p_cents is None:
            try:
                p_val = float(body.get("price") or 0)
                p_cents = int(round(p_val * 100))
            except (ValueError, TypeError):
                p_cents = listing.price_cents
        else:
            try:
                p_cents = int(p_cents)
            except (ValueError, TypeError):
                return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid price_cents"})
        listing.price_cents = max(0, int(p_cents))
        curr = listing.currency or config.DEFAULT_CURRENCY or "CAD"
        listing.price_raw = f"{curr} {listing.price_cents / 100:.2f}"

    if "platforms" in body:
        platforms_raw = body.get("platforms") or []
        cleaned_platforms = []
        if isinstance(platforms_raw, list):
            for p in platforms_raw:
                if isinstance(p, str) and p.strip():
                    cleaned_platforms.append(p.strip().lower()[:30])
        listing.platforms_json = cleaned_platforms
        if cleaned_platforms:
            listing.platform = cleaned_platforms[0]

    if "image_url" in body:
        from src.net_security import is_safe_display_url
        img_val = (body.get("image_url") or "").strip()
        if img_val and not is_safe_display_url(img_val):
            return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid image_url"})
        listing.image_url = img_val or None

    if "status" in body:
        new_status = (body.get("status") or "").lower().strip()
        if new_status in ("active", "sold", "draft", "ended", "written_off"):
            listing.status = new_status
            if new_status == "sold":
                if not listing.is_sold:
                    listing.is_sold = True
                    listing.sold_at = datetime.utcnow()
            elif listing.is_sold:
                listing.is_sold = False
                listing.sold_at = None

    if "is_sold" in body:
        new_is_sold = bool(body["is_sold"])
        if new_is_sold and not listing.is_sold:
            listing.is_sold = True
            listing.sold_at = datetime.utcnow()
            listing.status = "sold"
        elif not new_is_sold and listing.is_sold:
            listing.is_sold = False
            listing.sold_at = None
            if listing.status == "sold":
                listing.status = "active"

    listing.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "listing": listing.to_dict()}

# -- Plugins info --

@api_router.get("/plugins")
async def get_plugins(_auth: bool = Depends(check_auth)):
    """Return metadata about all loaded plugins."""
    from src.plugins import get_loaded_plugins
    return get_loaded_plugins()