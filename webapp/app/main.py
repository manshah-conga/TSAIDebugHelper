"""
TS Intelligent Debug Helper -- web app.

Endpoints group into three areas: org connections (create/list/refresh,
backed by a background fetch from Salesforce), lookups against an org's
knowledgebase (stats, field-writers, object-touch, component detail), and
incidents (file one from an uploaded log and/or a suspect field, list,
detail, resolve).

Run with:  python -m uvicorn app.main:app --reload --port 8000
           (from inside webapp/ -- see README section 1; add --host 0.0.0.0
            to make it reachable from other machines)
"""
import asyncio
import copy
import json
import os
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, BackgroundTasks, UploadFile, File, Form, HTTPException, Depends, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import storage
from . import auth
from . import limits as limits_policy
from . import rate_limit
from . import org_access
from . import accounts as accounts_mod
from . import log_library
from . import secrets_store
from . import chat_store
from . import chat as chat_agent
from . import congaroo
from . import env_file
from . import llm
from . import llm_config
from . import usage as usage_ledger
from . import activity
from . import usage_summary
from . import feedback as feedback_mod
from . import managers as managers_mod
from . import guide as guide_mod
from . import kb_lookup
from . import desktop_ext
from .onboarding import run_onboarding, JOBS, progress_payload, job_in_flight
from .log_normalizer import parse_log_text, involved_components
from .rca import assemble_context, lookup_field_writers
from .incidents import file_incident
from .common_now import iso_now
from .mcp_http import MCPTransportMiddleware, mcp_lifespan


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Process startup/shutdown. Creates the bootstrap admin, then holds the
    MCP Streamable HTTP session manager open for the life of the process --
    POST /mcp returns a 500 if that manager was never started."""
    auth.bootstrap_admin()
    # Say plainly at boot which config file was used and whether chat will
    # work. An operator who mistyped a variable -- or who created the file
    # somewhere the app does not look -- finds out here, at startup, rather
    # than from a user reporting broken chat an hour later.
    for line in env_file.startup_report():
        print(line, flush=True)
    print(llm_config.startup_report(), flush=True)
    # Retention for the action ledger; cheap (one glob) and there is no scheduler.
    activity.prune()
    async with mcp_lifespan(app):
        yield


app = FastAPI(title="TS Intelligent Debug Helper", lifespan=lifespan)

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")

# Role dependencies (see app/auth.py). Reads require reader+, write actions
# require user+, user/token administration requires admin.
Dep_reader = [Depends(auth.require_reader)]
Dep_user = [Depends(auth.require_user)]
Dep_admin = [Depends(auth.require_admin)]


def _org_view_dep(request: Request, ident=Depends(auth.require_reader)):
    """Per-org visibility gate for any route with an `{org_id}` path param
    (see app/org_access.py). Raises 404 -- not 403 -- for a private org you
    are not allowed to see, so the route never confirms it exists."""
    org_access.assert_can_view(request.path_params.get("org_id"), ident)
    return ident


# Read an org's knowledgebase/incidents: must be able to SEE the org.
Dep_org_view = [Depends(_org_view_dep)]
# Write against an org (file an incident, record a resolution): must be able
# to see it AND hold the `user` role. Visibility is checked first on purpose,
# so a reader is told "no such org" rather than "wrong role" for an org that
# is not theirs to know about.
Dep_org_write = [Depends(_org_view_dep), Depends(auth.require_user)]


# ---------- remote MCP endpoint ----------
# POST /mcp serves the MCP tools over Streamable HTTP, so a client needs only
# a URL and a token. The tools themselves live in mcp_server.py and are shared
# verbatim with the local stdio entry point; app/mcp_http.py supplies the
# transport and pulls the caller's API token off the request. It runs as
# middleware, above the router, so the bare /mcp path is not redirected.
app.add_middleware(MCPTransportMiddleware)

# Per-action analytics (app/activity.py). Sits outside the router so it can
# see every channel's calls -- web UI, in-app chat, remote and stdio MCP all
# end at these routes -- and time a streamed chat answer to its last byte.
app.add_middleware(activity.ActivityMiddleware, router=app.router)


# ---------- authentication ----------

class LoginRequest(BaseModel):
    username: str
    password: str


class SignupRequest(BaseModel):
    username: str
    password: str
    role: Optional[str] = None


@app.get("/api/auth/signup-config")
def signup_config():
    """What the login screen needs to know before anyone is signed in:
    whether to offer a "create account" link at all, and which roles it may
    offer. Served unauthenticated because it is consumed by the one screen
    that by definition has no session yet, and it discloses nothing beyond
    the shape of the form."""
    return {"enabled": auth.signup_enabled(),
            "roles": auth.SIGNUP_ROLES,
            "default_role": auth.SIGNUP_DEFAULT_ROLE,
            "username_rule": auth.USERNAME_RULE,
            "min_password_length": auth.MIN_PASSWORD_LENGTH}


def _cookie_secure(request: Request) -> bool:
    """Whether the session cookie should carry the Secure attribute.

    TS_COOKIE_SECURE=auto (default) sets Secure exactly when this request
    arrived over HTTPS -- either uvicorn terminated TLS itself, or a reverse
    proxy said so via X-Forwarded-Proto (honoured only while
    TS_TRUST_FORWARDED_FOR is on, because the header is attacker-controlled
    when the app is exposed directly). Plain-HTTP deployments are therefore
    unchanged: a Secure cookie over http:// would never be sent back and
    every login would silently fail.

    TS_COOKIE_SECURE=1 forces it on, 0 forces it off.
    """
    mode = (os.environ.get("TS_COOKIE_SECURE") or "auto").strip().lower()
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    if request.url.scheme == "https":
        return True
    if rate_limit._trust_forwarded():
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return proto == "https"
    return False


@app.post("/api/auth/signup")
def signup(req: SignupRequest, request: Request, response: Response):
    """Self-service registration, then straight in.

    Signing in immediately is deliberate: the alternative is to bounce a
    brand-new account to the login form to retype the password it just
    chose, which reads as a failure. There is nothing to unlock here --
    `secrets_store.unlock_quietly` is skipped because a new account cannot
    have a password-wrapped LLM key yet.
    """
    # Order matters. The "is registration even open" check is free and has no
    # side effect, so it goes first -- otherwise a closed endpoint still
    # spends the caller's allowance and answers 429 instead of saying it is
    # closed. Then the loose attempt limiter, and only once the request looks
    # like a real registration does it count against the tight
    # accounts-created allowance.
    if not auth.signup_enabled():
        raise HTTPException(403, "Self-registration is disabled on this server.")
    rate_limit.enforce("signup_attempt", request)
    try:
        auth.normalize_username(req.username)
        auth.validate_password(req.password)
    except ValueError as e:
        raise HTTPException(400, str(e))
    rate_limit.enforce("signup", request)
    try:
        created = auth.signup_user(req.username, req.password, req.role)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    tid, raw = auth.create_token(created["username"], created["role"], kind="session",
                                 label="web signup", ttl_days=auth.SESSION_TTL_DAYS)
    response.set_cookie(
        auth.SESSION_COOKIE, raw, httponly=True, samesite="lax",
        secure=_cookie_secure(request), max_age=auth.SESSION_TTL_DAYS * 86400,
    )
    quota = limits_policy.quota_status(created["username"], auth.get_user(created["username"]))
    activity.note(request, username=created["username"], role=created["role"])
    return {"username": created["username"], "role": created["role"],
            "llm_unlocked": False, "quota": quota}


@app.post("/api/auth/login")
def login(req: LoginRequest, request: Request, response: Response):
    rate_limit.enforce("login", request)
    ident = auth.authenticate(req.username, req.password)
    if not ident:
        raise HTTPException(401, "Invalid username or password (or the account is disabled).")
    tid, raw = auth.create_token(ident["username"], ident["role"], kind="session",
                                 label="web login", ttl_days=auth.SESSION_TTL_DAYS)
    response.set_cookie(
        auth.SESSION_COOKIE, raw, httponly=True, samesite="lax",
        secure=_cookie_secure(request), max_age=auth.SESSION_TTL_DAYS * 86400,
    )
    # This is the one moment the plaintext password is in hand, so it is the
    # only moment a password-wrapped LLM key can be unwrapped without asking
    # again. Deliberately silent: login must succeed whether or not a key
    # exists, and a user with no key must not be told anything about it.
    unlocked = secrets_store.unlock_quietly(ident["username"], req.password, tid)
    activity.note(request, username=ident["username"], role=ident["role"])
    quota = limits_policy.quota_status(ident["username"], auth.get_user(ident["username"]))
    return {"username": ident["username"], "role": ident["role"],
            "llm_unlocked": unlocked, "quota": quota}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    cookie = request.cookies.get(auth.SESSION_COOKIE)
    if cookie:
        ident = auth.verify_token(cookie)
        if ident and ident.get("token_id"):
            activity.note(request, username=ident["username"], role=ident["role"])
            secrets_store.evict(ident["token_id"])
            auth.revoke_token(ident["token_id"])
    response.delete_cookie(auth.SESSION_COOKIE, httponly=True, samesite="lax",
                           secure=_cookie_secure(request))
    return {"ok": True}


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/auth/password")
def change_own_password(req: ChangePasswordRequest, ident=Depends(auth.require_reader)):
    """Change your OWN password. Previously only an admin could reset one,
    which left every account stuck on whatever temporary password an admin
    typed. Requires the current password, so a walk-up on an unlocked browser
    cannot lock the real owner out."""
    if not auth.authenticate(ident["username"], req.current_password):
        raise HTTPException(403, "Current password is incorrect.")
    try:
        auth.reset_password(ident["username"], req.new_password)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # Both passwords are in hand here, which is exactly what makes a
    # self-service change survivable for the stored LLM key: re-wrap the DEK
    # under the new password. Best-effort -- a failure here must not leave the
    # account with a password that changed and a UI that says it did not.
    rewrapped = None
    try:
        rewrapped = secrets_store.rewrap_for_new_password(
            ident["username"], req.current_password, req.new_password)
    except Exception:
        rewrapped = False
    return {"ok": True, "llm_key_rewrapped": rewrapped}


# Build handshake. Bump together with CLIENT_BUILD in static/app.js and the
# ?v= on the asset links in static/index.html. Static files are read fresh
# from disk on every request but Python code is only loaded at start-up, so
# after an update a browser can be running new UI against an old server that
# silently ignores the new fields (log tags were dropped exactly this way).
# The page compares the two and tells the person to restart the server.
APP_BUILD = 37


@app.get("/api/build")
def build_info():
    """Unauthenticated on purpose: it reveals nothing but a number, and the
    page needs it before deciding what to warn about."""
    return {"build": APP_BUILD}


@app.get("/api/auth/me")
def whoami(request: Request):
    ident = auth.current_identity(request)
    if not ident:
        raise HTTPException(401, "Not authenticated.")
    return {"username": ident["username"], "role": ident["role"]}


# ---------- admin: user management ----------

class NewUserRequest(BaseModel):
    username: str
    password: str
    role: str


class RoleRequest(BaseModel):
    role: str


class PasswordRequest(BaseModel):
    password: str


class DisabledRequest(BaseModel):
    disabled: bool


class VerifiedRequest(BaseModel):
    verified: bool


class UserLimitsRequest(BaseModel):
    # Absent means "leave that field alone"; explicit null means unlimited.
    # `clear` is the third state -- drop the override entirely so the account
    # follows its tier again -- which neither of the other two can express.
    daily_tokens: Optional[int] = None
    monthly_tokens: Optional[int] = None
    clear: bool = False


class TierLimitsRequest(BaseModel):
    tiers: Optional[dict] = None
    window_days: Optional[int] = None


@app.get("/api/admin/users", dependencies=Dep_admin)
def admin_list_users():
    """Every account, with its quota position alongside it.

    The quota figures are joined in here rather than fetched per row by the
    UI: the admin screen shows a table, and a per-row request would be one
    ledger read per user on every render.
    """
    users = auth.list_users()
    config = limits_policy.load_config()
    raw = storage.load_users()
    for username, row in users.items():
        row["quota"] = limits_policy.quota_status(username, raw.get(username), config)
    return users


@app.post("/api/admin/users", dependencies=Dep_admin)
def admin_create_user(req: NewUserRequest, request: Request):
    ident = auth.current_identity(request)
    try:
        return auth.create_user(req.username, req.password, req.role,
                                created_by=f"admin:{ident['username']}")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/admin/users/{username}/verified", dependencies=Dep_admin)
def admin_set_verified(username: str, req: VerifiedRequest, request: Request):
    """Vouch for an account, which moves it to the verified quota tier.

    Grants no permission of its own -- see auth.set_verified for why that
    separation is deliberate.
    """
    ident = auth.current_identity(request)
    try:
        result = auth.set_verified(username, req.verified, by=ident["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    result["quota"] = limits_policy.quota_status(username, auth.get_user(username))
    return result


@app.patch("/api/admin/users/{username}/limits", dependencies=Dep_admin)
def admin_set_user_limits(username: str, req: UserLimitsRequest):
    """Set or clear one account's quota override."""
    override = None
    if not req.clear:
        override = {}
        if req.daily_tokens is not None:
            override["daily_tokens"] = req.daily_tokens
        if req.monthly_tokens is not None:
            override["monthly_tokens"] = req.monthly_tokens
    try:
        result = auth.set_user_limits(username, override)
    except ValueError as e:
        raise HTTPException(400, str(e))
    result["quota"] = limits_policy.quota_status(username, auth.get_user(username))
    return result


@app.get("/api/admin/limits", dependencies=Dep_admin)
def admin_get_limits():
    """The tier defaults, editable from the admin screen.

    These are configuration rather than code precisely so that moving a cap
    does not need a deploy -- the first numbers are a guess at what a support
    engineer consumes, and guesses need adjusting by whoever is watching the
    usage report.
    """
    return {"config": limits_policy.load_config(),
            "fallback": limits_policy.DEFAULT_CONFIG,
            "tiers": list(limits_policy.TIERS)}


@app.put("/api/admin/limits", dependencies=Dep_admin)
def admin_put_limits(req: TierLimitsRequest, request: Request):
    ident = auth.current_identity(request)
    # Built by hand rather than with `model_dump(exclude_unset=True)`: inside
    # the tier dicts an explicit null means "unlimited", so the distinction
    # between absent and null has to survive, and it does that reliably here
    # regardless of which pydantic major version is installed.
    patch = {}
    if req.tiers is not None:
        patch["tiers"] = req.tiers
    if req.window_days is not None:
        patch["window_days"] = req.window_days
    try:
        config = limits_policy.save_config(patch, updated_by=ident["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"config": config}


@app.patch("/api/admin/users/{username}/role", dependencies=Dep_admin)
def admin_set_role(username: str, req: RoleRequest):
    try:
        auth.set_role(username, req.role)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"username": username, "role": req.role}


@app.patch("/api/admin/users/{username}/disabled", dependencies=Dep_admin)
def admin_set_disabled(username: str, req: DisabledRequest, request: Request):
    ident = auth.current_identity(request)
    if username == ident["username"] and req.disabled:
        raise HTTPException(400, "You cannot disable your own account.")
    try:
        auth.set_disabled(username, req.disabled)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"username": username, "disabled": req.disabled}


@app.post("/api/admin/users/{username}/reset-password", dependencies=Dep_admin)
def admin_reset_password(username: str, req: PasswordRequest):
    """Note the LLM-key consequence. An admin does not know the old password,
    so the key-encryption key cannot be re-derived and the user's stored LLM
    key is unrecoverable by construction. Clearing the record here is what
    lets the UI say so plainly, instead of leaving that user staring at a
    'locked' chat that no password will ever open."""
    try:
        auth.reset_password(username, req.password)
    except ValueError as e:
        raise HTTPException(400, str(e))
    key_cleared = secrets_store.note_password_reset_by_admin(username)
    return {"username": username, "ok": True, "llm_key_cleared": key_cleared}


@app.delete("/api/admin/users/{username}", dependencies=Dep_admin)
def admin_delete_user(username: str, request: Request):
    ident = auth.current_identity(request)
    if username == ident["username"]:
        raise HTTPException(400, "You cannot delete your own account.")
    try:
        auth.delete_user(username)
    except ValueError as e:
        raise HTTPException(400, str(e))
    secrets_store.forget_user(username)
    chat_store.forget_user(username)
    # Otherwise a deleted account's name lives on in the admin usage report
    # forever, which is both untidy and a small privacy problem.
    usage_ledger.forget_user(username)
    activity.forget_user(username)
    storage.forget_guide(username)
    congaroo._forget_tokens(username)
    feedback_mod.forget_user(username)
    managers_mod.forget_user(username)
    return {"ok": True}


# ---------- admin: managers (app/managers.py) ----------
#
# The list people are mapped to so the executive summary can be read one
# team at a time. Admin-only, every route: nobody else may add, rename, link
# or remove a manager, or decide who reports to whom.

class ManagerRequest(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    # An existing account to link, so that person can open their own team's
    # summary. Optional; most managers never sign in here.
    username: Optional[str] = None


class UserManagerRequest(BaseModel):
    manager_id: Optional[str] = None      # null clears the mapping


@app.get("/api/admin/managers", dependencies=Dep_admin)
def admin_list_managers():
    return {"managers": managers_mod.with_teams()}


@app.post("/api/admin/managers", dependencies=Dep_admin)
def admin_create_manager(req: ManagerRequest, request: Request):
    ident = auth.current_identity(request)
    try:
        return managers_mod.create(req.name, email=req.email, username=req.username,
                                   by=ident["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/admin/managers/{manager_id}", dependencies=Dep_admin)
def admin_update_manager(manager_id: str, req: ManagerRequest, request: Request):
    ident = auth.current_identity(request)
    sent = getattr(req, "model_fields_set", None) or getattr(req, "__fields_set__", set())
    try:
        return managers_mod.update(manager_id, name=req.name, email=req.email,
                                   username=req.username, by=ident["username"],
                                   fields=tuple(sent))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError:
        raise HTTPException(404, "No such manager.")


@app.delete("/api/admin/managers/{manager_id}", dependencies=Dep_admin)
def admin_delete_manager(manager_id: str):
    try:
        managers_mod.delete(manager_id)
    except LookupError:
        raise HTTPException(404, "No such manager.")
    return {"ok": True}


@app.patch("/api/admin/users/{username}/manager", dependencies=Dep_admin)
def admin_set_user_manager(username: str, req: UserManagerRequest):
    mid = (req.manager_id or "").strip() or None
    if mid and not managers_mod.get(mid):
        raise HTTPException(400, "No such manager -- add them under Managers first.")
    try:
        return auth.set_manager(username, mid)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------- API tokens (for the MCP server) ----------

class NewTokenRequest(BaseModel):
    label: Optional[str] = None
    ttl_days: Optional[int] = None


@app.get("/api/tokens")
def list_tokens(request: Request, _ident=Depends(auth.require_reader)):
    # non-admins see only their own tokens; admins see all
    if _ident["role"] == "admin":
        return auth.list_tokens()
    return auth.list_tokens(username=_ident["username"])


@app.post("/api/tokens")
def create_token(req: NewTokenRequest, request: Request, _ident=Depends(auth.require_reader)):
    """Create a personal API token for the MCP server. The token inherits
    YOUR role, and is shown exactly once -- copy it now, it can't be
    retrieved later (only revoked)."""
    _tid, raw = auth.create_token(_ident["username"], _ident["role"], kind="api",
                                  label=req.label, ttl_days=req.ttl_days)
    return {"id": _tid, "token": raw, "role": _ident["role"],
            "note": "Copy this token now -- it will not be shown again."}


@app.delete("/api/tokens/{token_id}")
def revoke_token(token_id: str, request: Request, _ident=Depends(auth.require_reader)):
    username = None if _ident["role"] == "admin" else _ident["username"]
    if not auth.revoke_token(token_id, username=username):
        raise HTTPException(404, "No such token (or not yours to revoke).")
    secrets_store.evict(token_id)   # that session's unwrapped LLM key dies with it
    return {"ok": True}


# ---------- Claude Desktop extension (.mcpb) download ----------
# The file is dropped on the server by an operator (see app/desktop_ext.py
# for where it is looked for); the app only serves it. Sign-in required: the
# package holds no secrets, but it is an internal tool and the page that
# links to it is behind sign-in anyway.

@app.get("/api/desktop-extension")
def desktop_extension_info(_ident=Depends(auth.require_reader)):
    return desktop_ext.info(include_paths=_ident["role"] == "admin")


@app.get("/api/desktop-extension/download")
def desktop_extension_download(_ident=Depends(auth.require_reader)):
    path = desktop_ext.download_path()
    if not path:
        raise HTTPException(404, "The Claude Desktop extension has not been published on this server yet. "
                                 "Ask an admin to copy ts-debug-helper.mcpb onto the server.")
    return FileResponse(path, media_type="application/octet-stream", filename=desktop_ext.FILENAME,
                        headers={"Cache-Control": "no-store"})


# ---------- org connections ----------

class NewOrgRequest(BaseModel):
    org_id: str
    org_name: str
    instance_url: str
    access_token: str
    # "private" (default) -- only you and admins can see this org.
    # "public"            -- every signed-in account can see it.
    # On a re-connect of an org you already own, omitting this keeps the
    # visibility it already has.
    visibility: Optional[str] = None
    # The customer this org belongs to (see app/accounts.py). Omitted on a
    # new org -> taken from a visible sibling on the same My Domain if one
    # has an account, else left unassigned. Omitted on a re-connect -> kept.
    account: Optional[str] = None


class VisibilityRequest(BaseModel):
    visibility: str


class AccountRequest(BaseModel):
    # null / "" unassigns the org.
    account: Optional[str] = None


class RenameAccountRequest(BaseModel):
    from_account: str
    # null / "" ungroups every org in the account; an existing name merges.
    to_account: Optional[str] = None


@app.post("/api/orgs", dependencies=Dep_user)
def create_org(req: NewOrgRequest, background_tasks: BackgroundTasks,
               ident=Depends(auth.require_user)):
    # Refuse a second fetch of the same org while one is already running.
    # Two concurrent onboardings write the same knowledgebase files and the
    # same content-hash manifest, so each one's changed/added/removed report
    # is computed against a baseline the other already moved -- the result is
    # not corrupt, but it is confidently wrong, which is worse. This is the
    # one multi-user case locking cannot make safe, so it is refused instead.
    if job_in_flight(req.org_id):
        job = JOBS.get(req.org_id, {})
        raise HTTPException(
            409, f"A fetch of '{req.org_id}' is already running "
                 f"({job.get('step_label') or job.get('status')}). Wait for it to finish "
                 f"-- it may have been started by someone else.")

    registry = storage.load_registry()
    existing_entry = registry.get(req.org_id)

    if existing_entry is not None:
        # Re-connecting an org that already exists is a refresh of someone's
        # knowledgebase -- only its owner (or an admin) may do that.
        #
        # The org id is a GLOBAL name chosen by whoever connects first, so a
        # second person picking the same id is a name collision, not an
        # access attempt. Answering it the way a read is answered -- 404,
        # "No org 'X' (or you do not have access to it)" -- told someone
        # filling in the Connect form that the thing they are trying to
        # create does not exist, which is both confusing and unactionable.
        # Worse, it is what every non-admin saw for any id already in the
        # registry, including the pre-ownership orgs that are now
        # admin-only, so a new user's first attempt could hit it.
        #
        # So a create says the id is taken and to pick another. That does
        # reveal that *something* holds the id, which the 404 deliberately
        # hid -- an accepted trade, and a narrow one: no name, no owner, no
        # data, only "you cannot have this name". There is no way to run a
        # create endpoint on a shared namespace without telling the caller
        # their chosen name is unavailable, and the alternative (a silent
        # refusal, or letting them overwrite someone's org) is worse than
        # the disclosure.
        if not org_access.can_manage(existing_entry, ident):
            if not org_access.can_view(existing_entry, ident):
                raise HTTPException(
                    409,
                    f"The Org ID '{req.org_id}' is already in use by an org you do not have "
                    f"access to. Choose a different Org ID, or ask an admin -- if this is an "
                    f"org you should be able to see, they can share it with you.")
            existing_owner = org_access.owner_of(existing_entry)
            who = (f"'{existing_owner}'" if existing_owner
                   else "nobody yet (it predates org ownership, so only an admin can claim it)")
            raise HTTPException(
                409,
                f"The Org ID '{req.org_id}' already belongs to an org owned by {who}. Only its "
                f"owner or an admin can re-connect it. Choose a different Org ID to connect a "
                f"new org, or ask them to refresh it.")
        owner = org_access.owner_of(existing_entry) or ident["username"]
        default_visibility = org_access.visibility_of(existing_entry)
    else:
        owner = ident["username"]
        default_visibility = org_access.DEFAULT_VISIBILITY

    try:
        visibility = org_access.normalize_visibility(req.visibility, default=default_visibility)
        account = accounts_mod.normalize_account(req.account)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if account is None and existing_entry is None:
        account = accounts_mod.suggest(req.instance_url, ident, registry).get("matched_account")

    existing = storage.read_json(os.path.join(storage.kb_dir(req.org_id), "file_hashes.json"), {})
    JOBS[req.org_id] = {"status": "queued", "detail": "", "warnings": [], "owner": owner}
    background_tasks.add_task(
        run_onboarding, req.org_id, req.org_name, req.instance_url, req.access_token, existing,
        owner, visibility, account,
    )
    return {"org_id": req.org_id, "status": "queued", "owner": owner, "visibility": visibility,
            "account": account}


@app.get("/api/orgs", dependencies=Dep_reader)
def list_orgs(ident=Depends(auth.require_reader)):
    """Only the orgs this account may see: everything public, plus your own
    private orgs (plus everyone's, if you are an admin). Each entry is
    decorated with `owner`, `visibility` and `can_manage`."""
    return org_access.visible_orgs(ident)


@app.get("/api/orgs/{org_id}/status", dependencies=Dep_reader)
def org_status(org_id: str, ident=Depends(auth.require_reader)):
    """Live progress for an in-flight fetch.

    The payload carries a percentage, the current phase's human label, the
    full phase list, per-phase counts and elapsed seconds -- everything the
    progress bar needs. A large org takes minutes, and a single status word
    was indistinguishable from a hang for most of that time."""
    job = JOBS.get(org_id)
    registry = storage.load_registry()
    if org_id in registry:
        org_access.assert_can_view(org_id, ident, registry)
    elif job is not None:
        # Still in flight -- no registry entry exists yet, so fall back to
        # whoever queued the job.
        if ident["role"] != "admin" and job.get("owner") != ident["username"]:
            raise HTTPException(404, f"No org '{org_id}' (or you do not have access to it).")
    return progress_payload(job)


@app.get("/api/orgs/{org_id}/visibility", dependencies=Dep_reader)
def get_visibility(org_id: str, ident=Depends(auth.require_reader)):
    entry = org_access.assert_can_view(org_id, ident)
    return {"org_id": org_id, "visibility": org_access.visibility_of(entry),
            "owner": org_access.owner_of(entry),
            "can_manage": org_access.can_manage(entry, ident)}


@app.patch("/api/orgs/{org_id}/visibility", dependencies=Dep_reader)
def set_visibility(org_id: str, req: VisibilityRequest, ident=Depends(auth.require_reader)):
    """Make an org public (visible to everyone signed in) or private (visible
    only to its owner and admins). Owner or admin only."""
    try:
        return org_access.set_visibility(org_id, req.visibility, ident)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/orgs/{org_id}/account", dependencies=Dep_reader)
def set_org_account(org_id: str, req: AccountRequest, ident=Depends(auth.require_reader)):
    """Move an org into a customer account (or out of one, with null).
    Owner or admin only. The name is snapped to the spelling already in use
    by other orgs, so 'ibm' joins an existing 'IBM'."""
    try:
        return accounts_mod.set_account(org_id, req.account, ident)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/accounts", dependencies=Dep_reader)
def list_accounts(ident=Depends(auth.require_reader)):
    """Customer accounts you can see, each with its org ids and a count per
    environment (production / sandbox / ...). Orgs with no account are
    grouped under `account: null`."""
    return {"accounts": accounts_mod.list_accounts(ident)}


@app.get("/api/accounts/suggest", dependencies=Dep_reader)
def suggest_account(instance_url: str, ident=Depends(auth.require_reader)):
    """What account a new org on this instance URL probably belongs to:
    the account of a visible org on the same My Domain, else the My Domain
    name itself. Also reports the environment the URL implies."""
    return accounts_mod.suggest(instance_url, ident)


@app.post("/api/accounts/rename", dependencies=Dep_user)
def rename_account(req: RenameAccountRequest, ident=Depends(auth.require_user)):
    """Rename (or merge, or ungroup) an account across every org in it that
    you manage. Refused if you can see an org in it that you do not manage."""
    try:
        return accounts_mod.rename_account(req.from_account, req.to_account, ident)
    except ValueError as e:
        raise HTTPException(400, str(e))


class RefreshRequest(BaseModel):
    access_token: str
    # Optional overrides, for the rare case an org moved instance or was
    # renamed. Omitted -> reuse what is already on record.
    instance_url: Optional[str] = None
    org_name: Optional[str] = None


@app.post("/api/orgs/{org_id}/refresh", dependencies=Dep_user)
def refresh_org(org_id: str, req: RefreshRequest, background_tasks: BackgroundTasks,
                ident=Depends(auth.require_user)):
    """Re-fetch an org you already connected. Salesforce access tokens expire,
    so a fresh one is the only thing you have to supply -- the org's name,
    instance URL, owner and visibility all come from the registry, and each
    component's content hash decides what actually counts as changed. Owner or
    admin only, same as any other management action on an org."""
    if job_in_flight(org_id):
        job = JOBS.get(org_id, {})
        raise HTTPException(
            409, f"A fetch of '{org_id}' is already running "
                 f"({job.get('step_label') or job.get('status')}). Wait for it to finish "
                 f"-- it may have been started by someone else.")
    entry = org_access.assert_can_manage(org_id, ident)
    instance_url = (req.instance_url or entry.get("instance_url") or "").strip()
    if not instance_url:
        raise HTTPException(
            400, f"Org '{org_id}' has no instance URL on record -- pass instance_url with the refresh.")
    org_name = req.org_name or entry.get("name") or org_id

    existing = storage.read_json(os.path.join(storage.kb_dir(org_id), "file_hashes.json"), {})
    JOBS[org_id] = {"status": "queued", "detail": "", "warnings": [],
                    "owner": org_access.owner_of(entry) or ident["username"]}
    background_tasks.add_task(
        run_onboarding, org_id, org_name, instance_url, req.access_token, existing,
        org_access.owner_of(entry) or ident["username"], org_access.visibility_of(entry),
    )
    return {"org_id": org_id, "status": "queued", "instance_url": instance_url,
            "reused_instance_url": req.instance_url is None}


# ---------- knowledgebase lookups ----------

@app.get("/api/orgs/{org_id}/stats", dependencies=Dep_org_view)
def get_stats(org_id: str):
    kb = storage.load_kb(org_id)
    if not kb["org_index"]:
        raise HTTPException(404, f"No knowledgebase for org '{org_id}' yet.")
    return kb["org_stats"]


@app.get("/api/orgs/{org_id}/components/{component_id}", dependencies=Dep_org_view)
def get_component(org_id: str, component_id: str, sections: Optional[str] = None,
                  method: Optional[str] = None, max_chars: Optional[int] = None):
    """One knowledgebase card. With no query parameters this is the full card,
    exactly as stored (the UI relies on that). The optional parameters are for
    AI callers with a context budget -- see app/kb_lookup.py:

      sections   comma-separated top-level keys to return (identity always kept)
      method     keep only list entries in / calling this method
      max_chars  fit the JSON into this many characters by trimming bulky
                 sections whole-item, with a `_truncated` note saying what
    """
    kb = storage.load_kb(org_id)
    cid, implied_method, note = kb_lookup.resolve(kb["org_index"], component_id)
    if not cid:
        raise HTTPException(404, f"No component '{component_id}' in org '{org_id}'. Use "
                                 f"search_knowledgebase to find the exact id.")
    card = kb["org_index"][cid]
    # When the source last changed, from the fetch's hash manifest. Without it
    # a model comparing two answers across a Refresh cannot tell "the code
    # changed" from "the tool is wrong" -- which is exactly what happened when
    # a QA org commented out two CPQ API calls between extracts.
    hashes = kb.get("file_hashes") or {}
    h = next((hashes[k] for k in (f"classes/{cid}.cls", f"triggers/{cid}.trigger", f"lwc/{cid}")
              if k in hashes), None)
    if h:
        card = dict(card, source_first_seen=h.get("first_seen"),
                    source_last_changed=h.get("last_changed"))
    method = method or implied_method
    if method:
        card = kb_lookup.filter_method(card, method)
    if sections:
        card = kb_lookup.select_sections(card, sections.split(","))
    if max_chars:
        card = kb_lookup.shape(card, max(2000, min(int(max_chars), 200000)))
    if note:
        card = dict(card, _resolved=note)
    # Only for callers asking for a shaped card (MCP / chat always do); the
    # UI's plain fetch gets the card exactly as stored.
    if sections or method or max_chars:
        stale = kb_lookup.stale_note(kb["org_index"][cid])
        if stale:
            card = dict(card, _stale=stale)
    return card


@app.get("/api/orgs/{org_id}/object-touch/{object_name}", dependencies=Dep_org_view)
def get_object_touch(org_id: str, object_name: str):
    kb = storage.load_kb(org_id)
    return kb["object_touch_map"].get(object_name, {})


@app.get("/api/orgs/{org_id}/field-writers/{field_name}", dependencies=Dep_org_view)
def get_field_writers(org_id: str, field_name: str):
    kb = storage.load_kb(org_id)
    return lookup_field_writers(field_name, kb["org_index"], kb["field_touch_map"], kb["file_hashes"])


@app.get("/api/orgs/{org_id}/search", dependencies=Dep_org_view)
def search_components(org_id: str, q: str, customer_authored_only: bool = True):
    """Freeform lookup used by the 'ask a question' box in the UI: matches
    the query against component ids, objects touched, and field names, so
    a person (or an AI over MCP) can start from a vague description
    instead of an exact identifier. Defaults to customer-authored components
    only (§4.3) -- managed-package internals are usually noise in an
    incident; pass customer_authored_only=false to include them."""
    kb = storage.load_kb(org_id)
    q_lower = q.lower()
    index = kb["org_index"]

    def keep(cid):
        if not customer_authored_only:
            return True
        return index.get(cid, {}).get("is_customer_authored", True)

    return {
        "components": [cid for cid in index if q_lower in cid.lower() and keep(cid)][:25],
        "objects": [o for o in kb["object_touch_map"] if q_lower in o.lower()][:25],
        "fields": [f for f in kb["field_touch_map"] if q_lower in f.lower()][:25],
        "customer_authored_only": customer_authored_only,
    }


@app.get("/api/orgs/{org_id}/inbound/{component_id}", dependencies=Dep_org_view)
def get_inbound(org_id: str, component_id: str):
    """Reverse-call index (§7.1): everything that invokes this component --
    flows via actionCall, classes via method call, flows via subflow."""
    kb = storage.load_kb(org_id)
    inbound = kb["inbound_index"]
    # Resolve against the inbound index's own keys first (a target need not
    # have a card -- e.g. an unextracted managed class), then the card ids.
    cid, method, note = kb_lookup.resolve(inbound, component_id, cards=kb["org_index"])
    if not cid:
        cid, method, note = kb_lookup.resolve(kb["org_index"], component_id)
    result = {"called_by": []}
    if cid:
        variants = kb_lookup.case_variants(inbound, cid)
        for key in variants:
            result["called_by"].extend(inbound[key].get("called_by", []))
        if len(variants) > 1:
            note = ((note + "; ") if note else "") + (
                "merged case variants " + ", ".join(sorted(variants)) +
                " (Apex names are case-insensitive)")
    if method:
        m = method.lower()
        rows = []
        for row in result.get("called_by", []):
            sites = [s for s in row.get("call_sites", []) or []
                     if (s.get("method_called") or "").lower() == m]
            called = [x.lower() for x in row.get("methods_called", []) or []]
            if sites or m in called:
                rows.append(dict(row, call_sites=sites) if sites or "call_sites" in row else row)
        result["called_by"] = rows
    if note:
        result["_resolved"] = note
    if cid and cid in kb["org_index"]:
        result["target_namespace"] = kb["org_index"][cid].get("namespace")
    apex_rows = [r for r in result.get("called_by", [])
                 if r.get("type") in ("ApexClass", "ApexTrigger")
                 and "method_call" in (r.get("via") or "")]
    if apex_rows and not any("call_sites" in r for r in apex_rows):
        result["_note"] = ("These rows have no call_sites (method/line/conditions) because the org "
                           "was extracted before extractor 3.3.0. Refresh the org to get them.")
    stale = kb_lookup.org_stale_note(kb["org_index"])
    if stale:
        result["_stale"] = stale
    return result


@app.get("/api/orgs/{org_id}/entry-points/{object_name}", dependencies=Dep_org_view)
def get_entry_points(org_id: str, object_name: str):
    """Per-object automation entry points (§7.3): the flows / triggers /
    process builder / workflow field updates that fire when a record of this
    object is saved, plus any self-referential automation on it."""
    kb = storage.load_kb(org_id)
    return kb["entry_points_index"].get(object_name, {})


# ---------- incidents ----------

EMPTY_NORMALIZED = {
    "header": None, "execution_units": [], "exceptions": [], "soql_summary": [],
    "dml_summary": [], "callouts": [], "user_debug": [], "validation_failures": [],
    "flow_events": [], "limits_final": {}, "involved_components": [],
}


def _incident_id_ok(incident_id):
    """Incident ids are directory names. New ones are always slugs (see
    create_incident); older ones may hold dots or dashes from a free-text
    label, so this refuses only what could step outside the org's folder."""
    return bool(incident_id) and not incident_id.startswith(".") and "/" not in incident_id \
        and "\\" not in incident_id and ".." not in incident_id


def _unique_incident_id(org_id, base_id):
    """Two filings with the same label in the same second used to mint the
    same id, and the second silently overwrote the first incident on disk
    while its recurrence bump still counted -- a ghost occurrence."""
    incident_id, n = base_id, 2
    while storage.load_incident(org_id, incident_id) is not None:
        incident_id = f"{base_id}_{n}"
        n += 1
    return incident_id


def _note_incident_on_log(log_id, org_id, incident_id, username):
    """Back-link a library log to the incident filed from it, so the library
    can say "already filed in <org>" and nobody files the same log twice --
    which would count one occurrence as two in Known Issues."""
    def _apply(meta):
        links = [l for l in (meta.get("incidents") or []) if isinstance(l, dict)]
        links.append({"org_id": org_id, "incident_id": incident_id,
                      "timestamp": iso_now(), "by": username})
        meta["incidents"] = links[-50:]
    try:
        storage.mutate_log_meta(log_id, _apply)
    except Exception:  # noqa: BLE001 -- a missing back-link must not fail the filing
        pass


@app.post("/api/orgs/{org_id}/incidents", dependencies=Dep_org_write)
async def create_incident(
    request: Request,
    org_id: str,
    label: Optional[str] = Form(None),
    field: Optional[str] = Form(None),
    log_file: Optional[UploadFile] = File(None),
    log_id: Optional[str] = Form(None),
    save_log: bool = Form(False),
    ident=Depends(auth.require_user),
):
    """File an incident from a debug log and/or a suspect field.

    The log comes from exactly one of:
    * `log_file` -- a raw debug log, parsed in memory against this org's
      index and discarded. With `save_log=true` its normalized JSON (never
      the raw log) is also kept in the log library, tagged to this org, so it
      can be reopened or filed again elsewhere.
    * `log_id` -- a log already in the normalized-log library (one you can
      see). Its component matches are recomputed against this org's index,
      so the report is the same as if the raw log had been uploaded here."""
    kb = storage.load_kb(org_id)
    if not kb["org_index"]:
        raise HTTPException(404, f"No knowledgebase for org '{org_id}' yet -- create the org connection first.")
    field = (field or "").strip() or None
    log_id = (log_id or "").strip() or None
    if log_file is not None and not log_file.filename:
        log_file = None  # an empty file part from a form with no file chosen
    if log_file is not None and log_id:
        raise HTTPException(400, "Use either an uploaded log file or a log from the library, not both.")
    if not field and log_file is None and not log_id:
        raise HTTPException(400, "Provide a log file, a log from the library, a suspect field name, or a combination.")

    index_ids = set(kb["org_index"].keys())
    log_filename = None
    source_log_id = None
    warnings = []
    if log_file is not None:
        raw_bytes = await log_file.read()  # held in memory only; never written to disk
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        log_filename = log_file.filename
        size_bytes, line_count = len(raw_bytes), raw_text.count("\n") + 1
        t0 = time.perf_counter()
        normalized = parse_log_text(raw_text, index_ids=index_ids)
        parse_ms = int((time.perf_counter() - t0) * 1000)
        del raw_bytes, raw_text  # explicit: the raw log does not outlive this request
        activity.note(request, has_log=True,
                      **_log_parse_facts(normalized, size_bytes, line_count, parse_ms))
    elif log_id:
        stored = log_library.get_log(log_id, ident)  # 404 unless you can see it
        lmeta = stored.get("meta") or {}
        normalized = copy.deepcopy(stored.get("normalized_log") or EMPTY_NORMALIZED)
        # Library logs were matched with no org; match them against this one.
        normalized["involved_components"] = involved_components(
            normalized.get("execution_units"), normalized.get("exceptions"), index_ids)
        source_log_id = log_id
        log_filename = lmeta.get("source_log") or lmeta.get("label") or log_id
        if lmeta.get("org_id") and lmeta["org_id"] != org_id:
            warnings.append(f"This log is tagged to org '{lmeta['org_id']}', not '{org_id}'. "
                            "Component matches come from this org's knowledgebase.")
        prior_links = [l for l in (lmeta.get("incidents") or [])
                       if isinstance(l, dict) and l.get("org_id") == org_id]
        if prior_links:
            warnings.append(f"This log was already filed in '{org_id}' as {prior_links[-1].get('incident_id')}; "
                            "filing it again counts as another occurrence.")
        # Not a parse -- the activity ledger counts parses from `has_log`.
        activity.note(request, from_library=True)
    else:
        normalized = copy.deepcopy(EMPTY_NORMALIZED)

    context_pack = assemble_context(normalized, kb["org_index"], kb["call_graph"],
                                     kb["object_touch_map"], kb["file_hashes"])

    field_result = None
    if field:
        field_result = lookup_field_writers(field, kb["org_index"], kb["field_touch_map"], kb["file_hashes"])
        context_pack["suspect_field"] = field
        context_pack["suspect_field_writers"] = field_result["writers"]
        for w in field_result["writers"]:
            if w["component"] in kb["org_index"]:
                context_pack["primary_components"][w["component"]] = kb["org_index"][w["component"]]
        if field_result["writers"] and all(w.get("is_test_class") for w in field_result["writers"]):
            warnings.append(f"Only test classes write '{field}' in this org -- none of them can change a real "
                            "record, so look at managed packages, integrations or manual edits.")
        if not field_result["writers"]:
            warnings.append(f"No automation in this org's knowledgebase writes '{field}' -- check the API name "
                            "(including any namespace prefix), or the value may come from a managed package, "
                            "an integration user, or a manual edit.")

    now = iso_now()
    timestamp_slug = now.replace(":", "").replace("-", "")
    default_label = (os.path.splitext(log_filename)[0] if log_filename else field) or "incident"
    # The label becomes a directory name: slug it, so "Quote NPE" works and
    # "../x" cannot climb out of the org's incidents folder.
    slug = _slugify(label or default_label, fallback="incident")[:80]
    incident_id = _unique_incident_id(org_id, f"{timestamp_slug}_{slug}")

    # Signature matching and the recurrence bump have to happen inside one
    # lock. Two engineers filing against the same org read the same index,
    # each bumped its counter, and the second write discarded the first --
    # losing exactly the recurrence history this feature exists to build.
    outcome = {}

    def _file(known):
        signature, recurrence, prior, sig_source = file_incident(
            known, incident_id, normalized, field)
        outcome.update({"signature": signature, "recurrence": recurrence,
                        "prior": prior, "sig_source": sig_source})

    storage.mutate_known_issues(org_id, _file)
    signature = outcome["signature"]
    recurrence = outcome["recurrence"]
    prior = outcome["prior"]
    sig_source = outcome["sig_source"]

    # Keep the uploaded log in the library too, tagged to this org.
    if log_file is not None and save_log:
        tag_org, tag_account = log_library.resolve_tags(org_id, None, ident)
        try:
            lib_label = log_library.normalize_label(label)
        except ValueError:
            lib_label = None
        base = lib_label or (os.path.splitext(log_filename)[0] if log_filename else "log")
        source_log_id = _unique_log_id(f"{timestamp_slug}_{_slugify(base)[:80]}")
        lib_normalized = dict(normalized)
        n_exc = len(normalized.get("exceptions", []))
        lib_meta = {
            "log_id": source_log_id, "label": lib_label, "source_log": log_filename,
            "timestamp": now, "owner": ident["username"], "exception_count": n_exc,
            "top_exception": (normalized["exceptions"][0]["type"] if n_exc else None),
            "execution_unit_count": len(normalized.get("execution_units", [])),
            "involved_components": normalized.get("involved_components", []),
            "org_id": tag_org,
        }
        if tag_account:
            lib_meta["account"] = tag_account
        storage.save_normalized_log(source_log_id, lib_normalized, lib_meta)
        activity.note(request, stored=True)

    meta = {
        "incident_id": incident_id, "org_id": org_id, "timestamp": now,
        "filed_by": ident.get("username"),
        "label": label.strip() if label and label.strip() else None,
        "source_log": log_filename, "source_log_id": source_log_id,
        "suspect_field": field, "signature": signature,
        "signature_source": sig_source, "recurrence": recurrence,
        "prior_occurrences": prior["occurrences"] if prior else 0,
        "prior_incident_ids": prior["incident_ids"] if prior else [],
        "prior_resolution": prior.get("resolution") if prior else None,
        "top_exception": (normalized["exceptions"][0].get("type") if normalized.get("exceptions") else None),
    }
    storage.save_incident(org_id, incident_id, normalized, context_pack, meta)
    if source_log_id:
        _note_incident_on_log(source_log_id, org_id, incident_id, ident.get("username"))
    activity.note(request, has_field=bool(field), recurrence=bool(prior),
                  signature_source=sig_source if isinstance(sig_source, str) else None)

    return {"meta": meta, "field_writers": field_result["writers"] if field_result else None,
            "warnings": warnings}


@app.get("/api/orgs/{org_id}/incidents", dependencies=Dep_org_view)
def get_incidents(org_id: str):
    return storage.list_incidents(org_id)


@app.get("/api/orgs/{org_id}/incidents/{incident_id}", dependencies=Dep_org_view)
def get_incident(org_id: str, incident_id: str):
    if not _incident_id_ok(incident_id):
        raise HTTPException(404, f"No incident '{incident_id}' for org '{org_id}'.")
    result = storage.load_incident(org_id, incident_id)
    if not result:
        raise HTTPException(404, f"No incident '{incident_id}' for org '{org_id}'.")
    return result


class ResolveRequest(BaseModel):
    signature: str
    resolution: str


@app.post("/api/orgs/{org_id}/resolve", dependencies=Dep_org_write)
def resolve_incident(org_id: str, req: ResolveRequest):
    missing = [False]
    result = {}

    def _resolve(known):
        entry = known.get(req.signature)
        if entry is None:
            missing[0] = True
            return
        entry["resolution"] = req.resolution
        entry["resolution_recorded_at"] = iso_now()
        result.update(entry)

    storage.mutate_known_issues(org_id, _resolve)
    if missing[0]:
        raise HTTPException(404, f"No known issue with signature '{req.signature}' for org '{org_id}'.")
    return result


@app.get("/api/orgs/{org_id}/known-issues", dependencies=Dep_org_view)
def get_known_issues(org_id: str):
    return storage.load_known_issues(org_id)


# ---------- standalone log normalization (no org / no code / no metadata) ----------

def _slugify(text, fallback="log"):
    keep = "".join(c if c.isalnum() or c in "-_" else "_" for c in (text or "")).strip("_")
    return keep or fallback


def _unique_log_id(base_id):
    """Two uploads with the same label in the same second used to mint the
    same id, and the second silently overwrote the first."""
    log_id, n = base_id, 2
    while storage.read_log_meta(log_id) is not None:
        log_id = f"{base_id}_{n}"
        n += 1
    return log_id


def _log_parse_facts(normalized, size_bytes, line_count, parse_ms):
    """The numeric facts about one parse that the activity ledger keeps."""
    normalized = normalized or {}
    return {
        "size_kb": round(size_bytes / 1024.0, 1),
        "lines": line_count,
        "parse_ms": parse_ms,
        "exceptions": len(normalized.get("exceptions") or []),
        "execution_units": len(normalized.get("execution_units") or []),
        "components": len(normalized.get("involved_components") or []),
    }


@app.post("/api/logs/normalize", dependencies=Dep_user)
async def normalize_log(
    request: Request,
    log_file: UploadFile = File(...),
    label: Optional[str] = Form(None),
    store: bool = Form(False),
    org_id: Optional[str] = Form(None),
    account: Optional[str] = Form(None),
    ident=Depends(auth.require_user),
):
    """Upload a raw Salesforce debug log and get back its normalized JSON.
    Normalizing is completely org-independent: no org connection, no Apex/Flow
    source, no metadata is required or used -- it is pure log condensation, so
    it works even for an org this app has never connected to. The raw log is
    read into memory, normalized, and discarded before the response returns;
    if `store` is true the derived JSON (never the raw log) is kept in the
    normalized-log library, owned by the caller.

    `org_id` / `account` optionally tag the stored log with the customer org
    and/or account it came from (app/log_library.py). The org must be one you
    can see; its account, if it has one, is used in place of `account`. Tags
    are validated before the log is parsed, so a bad tag fails fast."""
    tag_org, tag_account = (None, None)
    if store:
        tag_org, tag_account = log_library.resolve_tags(org_id, account, ident)
        try:
            label = log_library.normalize_label(label)
        except ValueError as e:
            raise HTTPException(400, str(e))

    raw_bytes = await log_file.read()  # in memory only
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    size_bytes, line_count = len(raw_bytes), raw_text.count("\n") + 1
    t0 = time.perf_counter()
    normalized = parse_log_text(raw_text)  # no index_ids -> no org needed
    parse_ms = int((time.perf_counter() - t0) * 1000)
    del raw_bytes, raw_text  # the raw log does not outlive this request
    # Sizes and counts only -- never content. See app/activity.py.
    activity.note(request, **_log_parse_facts(normalized, size_bytes, line_count, parse_ms),
                  stored=bool(store), org_id=tag_org or org_id or None)

    now = iso_now()
    result = {"normalized_log": normalized, "stored": False, "log_id": None, "meta": None}

    if store:
        timestamp_slug = now.replace(":", "").replace("-", "")
        base = label or (os.path.splitext(log_file.filename)[0] if log_file.filename else "log")
        log_id = _unique_log_id(f"{timestamp_slug}_{_slugify(base)[:80]}")
        n_exc = len(normalized.get("exceptions", []))
        meta = {
            "log_id": log_id,
            "label": label,
            "source_log": log_file.filename,
            "timestamp": now,
            "owner": ident["username"],
            "exception_count": n_exc,
            "top_exception": (normalized["exceptions"][0]["type"] if n_exc else None),
            "execution_unit_count": len(normalized.get("execution_units", [])),
            "involved_components": normalized.get("involved_components", []),
        }
        if tag_org:
            meta["org_id"] = tag_org
        if tag_account:
            meta["account"] = tag_account
        storage.save_normalized_log(log_id, normalized, meta)
        result.update({"stored": True, "log_id": log_id,
                       "meta": log_library.decorate(meta, ident, storage.load_registry())})

    return result


@app.get("/api/logs", dependencies=Dep_reader)
def list_logs(q: Optional[str] = None, org_id: Optional[str] = None, account: Optional[str] = None,
              owner: Optional[str] = None, status: str = "active",
              ident=Depends(auth.require_reader)):
    """Stored logs you can see, newest first. Filters: `q` (free text over
    label, id, source file, org, account, owner, top exception, components --
    every term must match), `org_id`, `account` (`__unassigned__` for
    untagged), `owner` (`me` for yourself), `status` active|archived|all.
    Logs tagged to a private org you cannot see are left out."""
    return log_library.list_logs(ident, q=q, org_id=org_id, account=account, owner=owner, status=status)


@app.get("/api/logs/facets", dependencies=Dep_reader)
def log_facets(ident=Depends(auth.require_reader)):
    """Accounts, orgs and owners across the logs you can see, with counts --
    the options for the library's filters."""
    return log_library.facets(ident)


class LogUpdateRequest(BaseModel):
    label: Optional[str] = None
    org_id: Optional[str] = None
    account: Optional[str] = None
    archived: Optional[bool] = None


@app.patch("/api/logs/{log_id}", dependencies=Dep_user)
def update_log(log_id: str, req: LogUpdateRequest, ident=Depends(auth.require_user)):
    """Archive/unarchive, relabel or retag a stored log. Owner or admin only.
    Only the fields present in the body change; send `org_id: null` or
    `account: null` to clear a tag."""
    sent = req.model_fields_set
    kwargs = {k: getattr(req, k) for k in ("label", "org_id", "account", "archived") if k in sent}
    if "archived" in kwargs and kwargs["archived"] is None:
        raise HTTPException(400, "archived must be true or false")
    if not kwargs:
        raise HTTPException(400, "Nothing to change -- send label, org_id, account and/or archived.")
    return log_library.update_log(log_id, ident, **kwargs)


@app.delete("/api/logs/{log_id}", dependencies=Dep_user)
def delete_log(log_id: str, ident=Depends(auth.require_user)):
    """Permanently delete a stored log (its normalized JSON and metadata).
    Owner or admin only. Archive instead if it might be needed again."""
    return log_library.delete_log(log_id, ident)


@app.get("/api/logs/{log_id}", dependencies=Dep_reader)
def get_log(log_id: str, ident=Depends(auth.require_reader)):
    return log_library.get_log(log_id, ident)


@app.get("/api/logs/{log_id}/download", dependencies=Dep_reader)
def download_log(log_id: str, ident=Depends(auth.require_reader)):
    result = log_library.get_log(log_id, ident)
    return JSONResponse(
        content=result["normalized_log"],
        headers={"Content-Disposition": f'attachment; filename="{log_id}.normalized.json"'},
    )


# ---------- LLM connection ----------
#
# Two layers, and the split is the whole point of this section.
#
# 1. The SHARED connection (app/llm_config.py) comes from the server's
#    environment and serves every signed-in user. Nothing to paste, nothing
#    to unlock, works immediately after a restart. It cannot be changed
#    through the API by anyone -- changing it means editing the server's
#    config and restarting, which is a privilege no session can be tricked
#    into exercising.
#
# 2. A PERSONAL key (app/secrets_store.py) is an ADMIN-ONLY override,
#    encrypted at rest under that admin's own password. Every route that
#    creates, unlocks or removes one now requires the `admin` role, which is
#    what "only admins can change the LLM connection" means in practice: an
#    ordinary user has no endpoint to call and no control to click.
#
# GET /api/chat/key stays open to any signed-in account, because a user
# whose chat is not working has to be able to find out why. It returns the
# effective state -- which connection is in use and whether chat is ready --
# and never any key material.

class StoreKeyRequest(BaseModel):
    api_key: str
    password: str
    provider: Optional[str] = None
    # Azure only: the full chat-completions URL. Either the deployment form
    # (.../deployments/<dep>/chat/completions?api-version=...), where the path
    # selects the model, or the v1 form (.../openai/v1/chat/completions), where
    # `model` below is the deployment name and is required.
    endpoint: Optional[str] = None
    model: Optional[str] = None


class UnlockRequest(BaseModel):
    password: str


class DefaultModelRequest(BaseModel):
    model: Optional[str] = None


@app.get("/api/chat/key", dependencies=Dep_reader)
def get_key_state(ident=Depends(auth.require_reader)):
    """Which connection this session will use, and whether chat is ready.

    Open to every role on purpose. The shape is `effective_state`, not the
    raw personal-key record: a user with no personal key -- which is now
    almost everyone -- can chat perfectly well on the shared connection, and
    a screen reading "not configured" beside a working chat box is worse than
    no screen at all."""
    return secrets_store.effective_state(ident)


@app.get("/api/llm", dependencies=Dep_reader)
def llm_connection(ident=Depends(auth.require_reader)):
    """The shared server connection on its own.

    Admins get the operational detail -- masked key hint, the Azure endpoint,
    and the names of the environment variables to edit -- because they are
    the people who will be asked to fix it. Everyone else gets provider,
    model and readiness, which is enough to understand their own situation
    and nothing that names internal infrastructure."""
    return llm_config.admin_state() if ident["role"] == "admin" else llm_config.public_state()


@app.post("/api/chat/key", dependencies=Dep_admin)
async def store_key(req: StoreKeyRequest, ident=Depends(auth.require_admin)):
    """Store a PERSONAL key for this admin. Admin-only -- see the section
    comment above.

    This is an override, not the way chat is provisioned. Ordinary users are
    served by the shared server connection and never reach this route; an
    admin uses it when they want their own turns billed to their own provider
    account.

    The password is re-asked here rather than reused from the session on
    purpose: it is the encryption material, and requiring it confirms the
    person at the keyboard is the account owner and not a walk-up on an
    unlocked browser."""
    if not auth.authenticate(ident["username"], req.password):
        raise HTTPException(403, "That password is incorrect.")
    api_key = (req.api_key or "").strip()
    if not api_key:
        raise HTTPException(400, "Paste an API key.")

    provider = (req.provider or secrets_store.DEFAULT_PROVIDER).strip().lower()
    endpoint = (req.endpoint or "").strip()
    model = None
    if provider == llm.PROVIDER_AZURE:
        # Validate the URL shape before spending a call on it: the usual
        # mistakes (resource root instead of a chat-completions path, missing
        # api-version on a deployment URL, no model name on a v1 URL) are
        # recognisable without touching the network.
        try:
            endpoint = llm.validate_azure_endpoint(endpoint)
            model = llm.validate_azure_model(endpoint, req.model)
        except ValueError as e:
            raise HTTPException(400, str(e))

    # A live call, not just a format check -- on Azure this is also the only
    # way to prove the deployment name and api-version are right.
    try:
        await llm.verify_creds(llm.creds(provider, api_key, endpoint, model=model))
    except llm.LLMError as e:
        raise HTTPException(400, f"That did not work: {e}")
    except ValueError as e:
        raise HTTPException(400, str(e))

    try:
        secrets_store.store_key(ident["username"], req.password, api_key,
                                provider=provider, token_id=ident.get("token_id"),
                                endpoint=endpoint or None, model=model)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # On Azure the deployment IS the model, so there is nothing for the user to
    # pick -- set it for them rather than leaving the picker empty.
    if provider == llm.PROVIDER_AZURE:
        secrets_store.set_default_model(ident["username"], llm.azure_model(endpoint, model))
    secrets_store.mark_verified(ident["username"])
    return secrets_store.effective_state(ident)


@app.delete("/api/chat/key", dependencies=Dep_admin)
def delete_key(ident=Depends(auth.require_admin)):
    """Drop this admin's personal key. Chat does not stop -- their sessions
    fall back to the shared server connection, which is the point of having
    it."""
    secrets_store.remove_key(ident["username"], ident.get("token_id"))
    return secrets_store.effective_state(ident)


@app.post("/api/chat/unlock", dependencies=Dep_admin)
def unlock_key(req: UnlockRequest, ident=Depends(auth.require_admin)):
    """Post-restart path for an admin's personal key. The wrapped key
    survived; the in-memory copy did not, so the password re-derives it.

    This is no longer on anyone's critical path. Before the shared
    connection existed, every user hit this after every restart or chat was
    dead; now a locked personal key just means the admin's turns run on the
    shared connection until they unlock it."""
    try:
        secrets_store.unlock(ident["username"], req.password, ident.get("token_id"))
    except secrets_store.KeyMissing as e:
        raise HTTPException(404, str(e))
    except secrets_store.BadPassword as e:
        raise HTTPException(403, str(e))
    return secrets_store.effective_state(ident)


@app.post("/api/chat/default-model", dependencies=Dep_reader)
def set_default_model(req: DefaultModelRequest, ident=Depends(auth.require_reader)):
    """Remembering which model to start new chats on.

    Choosing a model is not changing the connection, so it stays open to
    every role -- unless the operator set TS_LLM_LOCK_MODEL, which is there
    for a deployment that wants one approved model and no experimentation."""
    state = secrets_store.effective_state(ident)
    if state["model_locked"]:
        raise HTTPException(
            403, "The model is fixed by this server's configuration. Ask an administrator "
                 "if you need a different one.")
    secrets_store.set_default_model(ident["username"], req.model)
    return secrets_store.effective_state(ident)


@app.get("/api/chat/models", dependencies=Dep_reader)
async def get_models(ident=Depends(auth.require_reader), refresh: bool = False):
    """The model picker's source. Filtered to tool-capable models only --
    most free models on OpenRouter cannot call tools, and a chat using one
    silently never touches the org knowledgebase, it just improvises.

    Note that this now works for an ordinary user with no key of their own:
    `require_creds` resolves to the shared server connection, and the
    catalogue it returns is the shared connection's catalogue."""
    try:
        creds = secrets_store.require_creds(ident)
    except secrets_store.KeyLocked as e:
        raise HTTPException(409, str(e))
    except secrets_store.KeyMissing as e:
        raise HTTPException(404, str(e))
    try:
        models = await llm.list_models_for(creds, force=refresh)
    except llm.LLMError as e:
        raise HTTPException(502, str(e))
    if creds["provider"] == llm.PROVIDER_AZURE:
        note = ("This is the server's Azure deployment. The deployment decides the model, "
                "so changing it means changing the server's configuration.")
    else:
        note = "Only models that support tool calling are listed, best agentic score first."
    return {"models": models, "note": note, "provider": creds["provider"],
            "source": creds.get("source"), "locked": secrets_store.effective_state(ident)["model_locked"]}


# ---------- usage ----------
#
# One shared key means the provider's own dashboard can no longer say WHO
# spent what -- every call arrives from the same credential. Attribution
# happens in app/usage.py, at the point of use, and these two routes are how
# it is read back.


@app.get("/api/admin/usage", dependencies=Dep_admin)
def admin_usage(days: int = usage_ledger.DEFAULT_DAYS, username: Optional[str] = None):
    """The whole usage picture for a window: totals, per user, per day, per
    org, per model. Optionally narrowed to one account for a drilldown.

    Returned as one payload rather than four endpoints because the screen
    shows all of it at once -- and four requests over the same day files
    could straddle a midnight rollover and disagree with each other."""
    return usage_ledger.report(days=days, username=username)


@app.get("/api/usage/me", dependencies=Dep_reader)
def my_usage(days: int = usage_ledger.DEFAULT_DAYS, ident=Depends(auth.require_reader)):
    """Your own consumption. Not admin-gated: on a shared key, "is it me
    burning the budget?" is a fair question to be able to answer without
    asking an admin to look it up."""
    summary = usage_ledger.my_summary(ident["username"], days=days)
    # Their own quota position travels with their own usage, so the screen
    # that answers "what have I spent" also answers "how much is left" --
    # which is the question actually being asked.
    summary["quota"] = limits_policy.quota_status(ident["username"],
                                                  auth.get_user(ident["username"]))
    return summary


@app.get("/api/usage/summary", dependencies=Dep_reader)
def usage_summary_view(days: int = usage_summary.DEFAULT_DAYS, username: Optional[str] = None,
                       manager_id: Optional[str] = None,
                       ident=Depends(auth.require_reader)):
    """The Usage tab's executive summary: questions, tokens, orgs, people,
    incidents, logs and answer feedback for the period, beside the period
    before it.

    One route for every role. An admin sees everyone, one account via
    `username`, or one manager's team via `manager_id`. A non-admin linked
    to a manager entry may ask for that team (and only that team); anyone
    else is pinned to themselves and the orgs they can see, whatever they
    pass -- so the same screen works for all of them without a second,
    admin-only endpoint to keep in step.

    `teams` in the response lists the teams the caller may pick from, so
    the UI can show a team picker to exactly the people allowed one."""
    is_admin = ident["role"] == "admin"
    all_teams = managers_mod.with_teams()
    allowed = all_teams if is_admin else [
        t for t in all_teams if t.get("username") == ident["username"]]
    teams = [{"id": t["id"], "name": t["name"], "team_size": t["team_size"]} for t in allowed]

    team = None
    if manager_id:
        t = next((t for t in allowed if t["id"] == manager_id), None)
        if not t:
            raise HTTPException(403 if not is_admin else 404,
                                "You can only view your own team." if not is_admin else "No such manager.")
        team = {"id": t["id"], "name": t["name"], "members": t["team"]}

    if is_admin:
        users = auth.list_users()
        if team:
            out = usage_summary.summary(days=days, registry=storage.load_registry(), users=users,
                                        include_people=True, team=team, managers=all_teams)
        else:
            out = usage_summary.summary(days=days, username=username or None,
                                        registry=storage.load_registry(), users=users,
                                        include_people=not username,
                                        managers=None if username else all_teams)
    elif team:
        users = auth.list_users()
        out = usage_summary.summary(days=days, registry=org_access.visible_orgs(ident),
                                    users=users, include_people=True, team=team,
                                    managers=allowed, restrict_orgs=True)
    else:
        out = usage_summary.summary(days=days, username=ident["username"],
                                    registry=org_access.visible_orgs(ident),
                                    users=None, include_people=False)
    out["teams"] = teams
    return out


# ---------- answer feedback (app/feedback.py) ----------

class FeedbackRequest(BaseModel):
    turn_id: str
    rating: str


@app.post("/api/chats/{chat_id}/feedback", dependencies=Dep_reader)
def rate_answer(chat_id: str, req: FeedbackRequest, ident=Depends(auth.require_reader)):
    """Rate one answer in one of your own conversations. Only the owner can:
    the lookup is inside the caller's own chat directory, so somebody else's
    chat id is simply not found."""
    try:
        return feedback_mod.set_rating(ident["username"], chat_id, req.turn_id, req.rating)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize() + ".")


# ---------- activity analytics (app/activity.py) ----------
#
# usage.py counts LLM tokens; this counts actions, on every channel. An
# engineer who only ever drives the tools from Claude Desktop over MCP, or who
# only uses the log parser, is invisible to the token ledger and fully
# visible here.

class UiEventsRequest(BaseModel):
    events: list = []


@app.post("/api/activity/events", dependencies=Dep_reader)
def post_ui_events(req: UiEventsRequest, ident=Depends(auth.require_reader)):
    """Browser-only interactions (tab switches, palette, tours, copy buttons)
    that never reach a route of their own. Allowlisted server-side."""
    return {"accepted": activity.ingest_ui_events(ident, req.events)}


@app.get("/api/activity/me", dependencies=Dep_reader)
def my_activity(days: int = activity.DEFAULT_DAYS, ident=Depends(auth.require_reader)):
    """Your own activity on every channel. Not admin-gated, same reasoning as
    /api/usage/me."""
    return activity.my_report(
        ident["username"], days=days,
        llm_records=usage_ledger.load_records(days, username=ident["username"]),
        registry=org_access.visible_orgs(ident))


@app.get("/api/admin/activity", dependencies=Dep_admin)
def admin_activity(days: int = activity.DEFAULT_DAYS, username: Optional[str] = None):
    """Adoption, channels, features, MCP tools and clients, the log parser,
    per user / org / account -- one payload for the whole screen."""
    return activity.report(days=days, username=username or None,
                           llm_records=usage_ledger.load_records(days, username=username or None),
                           registry=storage.load_registry())


@app.get("/api/admin/activity/export", dependencies=Dep_admin)
def export_activity(days: int = activity.DEFAULT_DAYS, username: Optional[str] = None):
    """Raw events as CSV, for anyone who wants to pivot it in Excel/Power BI."""
    body = activity.export_csv(days=days, username=username or None)
    fname = f"ts-activity-{days}d{('-' + username) if username else ''}.csv"
    return Response(content=body, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---------- home page + onboarding guide ----------
#
# See app/guide.py. The guide document is per account and holds nothing
# sensitive -- what has been clicked, what has been seen, a few preferences --
# so every role may read and write its own, and nobody else's.

class GuideUpdateRequest(BaseModel):
    visit: bool = False
    event: Optional[str] = None
    tour_done: Optional[str] = None
    tab_seen: Optional[str] = None
    welcome_seen: bool = False
    checklist_dismissed: Optional[bool] = None
    seen_version: Optional[str] = None
    reset: bool = False
    prefs: Optional[dict] = None


@app.get("/api/me/guide", dependencies=Dep_reader)
def get_guide(ident=Depends(auth.require_reader)):
    return guide_mod.guide_payload(ident)


@app.post("/api/me/guide", dependencies=Dep_reader)
def post_guide(req: GuideUpdateRequest, ident=Depends(auth.require_reader)):
    try:
        # Every field's default already means "leave it alone", so the plain
        # attribute read is enough -- no dependence on pydantic's dump API.
        change = {k: getattr(req, k) for k in (
            "visit", "event", "tour_done", "tab_seen", "welcome_seen",
            "checklist_dismissed", "seen_version", "reset", "prefs")}
        return guide_mod.update_guide(ident, change)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/home", dependencies=Dep_reader)
def home_summary(ident=Depends(auth.require_reader)):
    """Everything the home page needs beyond /api/orgs, in one request:
    incident and known-issue counts per visible org, the latest recorded
    fixes, whether you have an API token yet, and -- for admins -- a small
    health strip."""
    return guide_mod.home_payload(ident)


@app.get("/api/triage/known", dependencies=Dep_reader)
def triage_known(q: str, ident=Depends(auth.require_reader)):
    """Free-text "have we seen this before?" across every org the caller can
    see. Used by the home page's What's broken? bar with a pasted exception
    message; respects org visibility exactly like every other read."""
    return {"query": q, "matches": guide_mod.match_known(ident, q)}


# ---------- chat ----------

class NewChatRequest(BaseModel):
    org_id: Optional[str] = None
    title: Optional[str] = None
    model: Optional[str] = None


class SendMessageRequest(BaseModel):
    content: str
    org_id: Optional[str] = None
    model: Optional[str] = None
    confirm_tool_ids: Optional[list] = None


class ShareRequest(BaseModel):
    include_tools: bool = False


@app.get("/api/chats", dependencies=Dep_reader)
def list_chats(ident=Depends(auth.require_reader)):
    return chat_store.list_chats(ident["username"])


def _resolve_model(ident, requested, stored, required=True):
    """Which model this turn actually runs on.

    Two bugs live here if it is done inline, and both did.

    First, the fallback must come from `effective_state`, not from the
    caller's personal key record. A user with no personal key -- now the
    normal case -- has no `default_model` of their own, so reading the
    personal record meant the server's own TS_LLM_DEFAULT_MODEL never reached
    a turn and the request failed with "Pick a model first". The browser
    masked it by always sending a model explicitly; an API or MCP client got
    a flat 400.

    Second, TS_LLM_LOCK_MODEL has to be enforced *here*. Refusing the
    "remember my model" route alone is theatre: a client that puts `model` in
    the turn body, or in the body of `POST /api/chats`, bypasses the pin
    entirely and spends the shared key on whatever it likes. When the model
    is locked the request's own value is ignored outright rather than
    rejected, so an older client that keeps sending one still works -- it
    just does not get to choose.

    `required=False` for creating a conversation: the UI's flow is to open a
    chat and then pick a model, so a null there is legitimate. A turn, by
    contrast, cannot run without one.
    """
    state = secrets_store.effective_state(ident)
    if state["model_locked"]:
        if not state["default_model"]:
            raise HTTPException(
                500, "This server pins the model (TS_LLM_LOCK_MODEL) but has not said which "
                     "one (TS_LLM_DEFAULT_MODEL is unset). An administrator needs to set it.")
        return state["default_model"]
    model = requested or stored or state["default_model"]
    if not model and required:
        raise HTTPException(400, "Pick a model first.")
    return model


@app.post("/api/chats", dependencies=Dep_user)
def create_chat(req: NewChatRequest, ident=Depends(auth.require_user)):
    if req.org_id:
        org_access.assert_can_view(req.org_id, ident)
    # Resolved rather than taken verbatim, so a pinned model cannot be
    # sidestepped by naming a different one at creation time.
    return chat_store.create_chat(ident["username"], org_id=req.org_id,
                                  title=req.title,
                                  model=_resolve_model(ident, req.model, None, required=False))


@app.get("/api/chats/{chat_id}", dependencies=Dep_reader)
def get_chat(chat_id: str, ident=Depends(auth.require_reader)):
    meta = chat_store.load_meta(ident["username"], chat_id)
    if not meta:
        raise HTTPException(404, "No such conversation.")
    return {"meta": meta, "messages": chat_store.load_messages(ident["username"], chat_id)}


@app.delete("/api/chats/{chat_id}", dependencies=Dep_reader)
def delete_chat(chat_id: str, ident=Depends(auth.require_reader)):
    if not chat_store.delete_chat(ident["username"], chat_id):
        raise HTTPException(404, "No such conversation.")
    return {"ok": True}


@app.post("/api/chats/{chat_id}/messages", dependencies=Dep_user)
async def send_message(chat_id: str, req: SendMessageRequest, request: Request,
                       ident=Depends(auth.require_user)):
    """Run one turn, streamed as Server-Sent Events.

    Note the manual visibility check. The generic `_org_view_dep` gate reads
    `org_id` out of the PATH, and this route carries it in the body, so the
    gate would never fire -- it has to be called explicitly or an org the user
    cannot see would be reachable through chat.
    """
    meta = chat_store.load_meta(ident["username"], chat_id)
    if not meta:
        raise HTTPException(404, "No such conversation.")
    if not (req.content or "").strip():
        raise HTTPException(400, "Type a question first.")

    org_id = req.org_id or meta.get("org_id")
    org_label = None
    if org_id:
        entry = org_access.assert_can_view(org_id, ident)
        org_label = entry.get("name")

    model = _resolve_model(ident, req.model, meta.get("model"))

    # The MCP tools loop back into this app's HTTP API and need a real Bearer
    # token to do it. The caller's own session token is exactly right: same
    # user, same role, same org visibility, nothing new to mint or expire.
    ident = dict(ident)
    ident["_raw_token"] = auth.raw_token_from_request(request)

    stream = chat_agent.run_turn(ident, chat_id, req.content.strip(), org_id, org_label,
                                 model, confirmed_tool_ids=req.confirm_tool_ids)
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # nginx buffers proxied responses by default, which would hold the
            # whole turn back and deliver it in one lump at the end.
            "X-Accel-Buffering": "no",
        },
    )


# ---------- Congaroo (Conga product knowledge for chat) ----------
#
# See app/congaroo.py. Per user: the toggle is the `congaroo_enabled` pref
# (Chat settings), the sign-in is the user's own Conga identity via OAuth.
# Any signed-in role may connect -- it grants nothing inside this app.

def _congaroo_payload(ident):
    st = congaroo.status(ident["username"])
    prefs = (storage.load_guide(ident["username"]) or {}).get("prefs") or {}
    st["enabled"] = bool(prefs.get("congaroo_enabled")) and st["available"]
    return st


_CONGAROO_WARMUPS = set()


@app.get("/api/congaroo/status", dependencies=Dep_reader)
async def congaroo_status(request: Request, ident=Depends(auth.require_reader)):
    payload = _congaroo_payload(ident)
    if payload["available"] and not payload["connected"]:
        # Get discovery + client registration out of the way while the user
        # is still reading the settings, so the Connect popup is not left on
        # a blank page for the ~15 s the first one took.
        task = asyncio.create_task(congaroo.warm(str(request.base_url)))
        _CONGAROO_WARMUPS.add(task)
        task.add_done_callback(_CONGAROO_WARMUPS.discard)
    return payload


@app.post("/api/congaroo/connect", dependencies=Dep_reader)
async def congaroo_connect(request: Request, ident=Depends(auth.require_reader)):
    """Start the sign-in. Returns the URL the browser should open."""
    try:
        url = await congaroo.start_authorization(ident["username"], str(request.base_url))
    except congaroo.CongarooError as e:
        raise HTTPException(403 if e.code == "congaroo_disabled" else 502, str(e))
    return {"authorize_url": url, "redirect_uri": congaroo.redirect_uri(str(request.base_url))}


@app.post("/api/congaroo/disconnect", dependencies=Dep_reader)
async def congaroo_disconnect(ident=Depends(auth.require_reader)):
    await congaroo.disconnect(ident["username"])
    return _congaroo_payload(ident)


def _congaroo_done_page(ok, message):
    import html as _html
    title = "Congaroo connected" if ok else "Congaroo sign-in failed"
    payload = json.dumps({"type": "congaroo-oauth", "ok": ok})
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;margin:0;display:grid;place-items:center;min-height:100vh;
background:#f6f7f9;color:#1d2330}}main{{max-width:420px;padding:28px;background:#fff;border-radius:10px;
box-shadow:0 1px 4px rgba(0,0,0,.08)}}h1{{font-size:17px;margin:0 0 8px;color:{'#137a3a' if ok else '#b42318'}}}
a{{color:#2563eb}}</style></head><body><main><h1>{_html.escape(title)}</h1>
<p>{_html.escape(message)}</p><p><a href="/">Back to the TS Intelligent Debug Helper</a></p></main>
<script>
try {{ if (window.opener) window.opener.postMessage({payload}, location.origin); }} catch (e) {{}}
{"setTimeout(function(){ if (window.opener) window.close(); else location.href = '/'; }, 1200);" if ok else ""}
</script></body></html>"""


@app.get("/api/congaroo/oauth/callback")
async def congaroo_callback(request: Request, code: Optional[str] = None, state: Optional[str] = None,
                            error: Optional[str] = None, error_description: Optional[str] = None):
    """Where Workato sends the browser back. Deliberately carries no auth
    dependency: it is reached by a cross-site redirect, and the single-use
    `state` -- issued only to a signed-in user -- is what identifies them."""
    if error:
        return HTMLResponse(_congaroo_done_page(False, f"{error}: {error_description or ''}".strip()),
                            status_code=400)
    if not code or not state:
        return HTMLResponse(_congaroo_done_page(False, "The sign-in response was incomplete."),
                            status_code=400)
    ident = auth.current_identity(request)
    try:
        await congaroo.complete_authorization(state, code, (ident or {}).get("username"))
    except congaroo.CongarooError as e:
        return HTMLResponse(_congaroo_done_page(False, str(e)), status_code=400)
    return HTMLResponse(_congaroo_done_page(
        True, "You can close this window. Chat can now look up Conga product knowledge."))


# ---------- shared transcripts ----------

@app.post("/api/chats/{chat_id}/share", dependencies=Dep_reader)
def share_chat(chat_id: str, req: ShareRequest, ident=Depends(auth.require_reader)):
    """Mint (or re-fetch) a public link to a transcript.

    `include_tools` defaults to false and should stay false for anything
    leaving Conga: tool results carry org internals -- component cards, field
    maps, incident packs -- and an anonymous viewer has no org visibility to
    evaluate them against."""
    result = chat_store.create_share(ident["username"], chat_id,
                                     include_tools=req.include_tools)
    if not result:
        raise HTTPException(404, "No such conversation.")
    return {"token": result["token"], "url": f"/shared/{result['token']}",
            "include_tools": result["include_tools"]}


@app.delete("/api/chats/{chat_id}/share", dependencies=Dep_reader)
def unshare_chat(chat_id: str, ident=Depends(auth.require_reader)):
    meta = chat_store.load_meta(ident["username"], chat_id)
    if not meta:
        raise HTTPException(404, "No such conversation.")
    if meta.get("share_token"):
        chat_store.revoke_share(meta["share_token"])
    return {"ok": True}


@app.get("/api/shared/{token}")
def read_shared(token: str):
    """Public, unauthenticated, read-only. A revoked token is indistinguishable
    from one that never existed."""
    result = chat_store.resolve_share(token)
    if not result:
        raise HTTPException(404, "This shared conversation is not available.")
    return result


@app.get("/shared/{token}")
def shared_page(token: str):
    return FileResponse(os.path.join(STATIC_DIR, "shared.html"))


# ---------- frontend ----------

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))
