# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Sign-in (password, two-step verification, GitHub), users and the audit log."""
import hashlib
import hmac
import re
import secrets
import time
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .auth import (Actor, _bearer, _ip, audit, check_password, end_sessions, hash_password, new_session,
                   require_admin, require_token, totp_check, totp_secret, totp_uri)
from .config import settings
from .db import get_session
from .models import USER_KINDS, AuditEvent, ProjectMember, SshKey, User, UserSession, utcnow
from .version import VERSION

router = APIRouter(prefix="/api")

USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{2,39}$")
GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
MIN_PASSWORD = 10

# Failed sign-ins: after 5 in 10 minutes for the same name (20 from the same address), wait.
_FAILS: dict[str, list[float]] = defaultdict(list)
FAIL_WINDOW = 600


def _too_many(*keys: str) -> bool:
    now = time.time()
    for k in keys:
        _FAILS[k] = [t for t in _FAILS[k] if now - t < FAIL_WINDOW]
        if len(_FAILS[k]) >= (5 if k.startswith("u:") else 20):
            return True
    return False


def _failed(*keys: str) -> None:
    for k in keys:
        _FAILS[k].append(time.time())


class LoginIn(BaseModel):
    username: str
    password: str
    code: str = ""          # two-step verification code, when the user has it on


class PasswordIn(BaseModel):
    current: str
    new: str


class CodeIn(BaseModel):
    code: str


class UserCreate(BaseModel):
    username: str
    password: str
    role: str = "user"
    github_login: str | None = None


class UserUpdate(BaseModel):
    role: str | None = None
    active: bool | None = None
    password: str | None = None
    github_login: str | None = None     # "" removes it
    reset_2fa: bool = False


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    role: str
    active: bool
    created_at: datetime
    last_login: datetime | None = None
    github_login: str | None = None
    totp_enabled: bool = False
    projects: int = 0
    ssh_keys: int = 0


def _check_password_rules(pw: str) -> None:
    if len(pw) < MIN_PASSWORD:
        raise HTTPException(422, "the password must be at least 10 characters long")


def _check_kind(role: str) -> None:
    if role not in USER_KINDS:
        raise HTTPException(422, "invalid role")


def _github_login(s: Session, value: str | None, user_id: int | None) -> str | None:
    """Validate a GitHub username for a user: unique, case-insensitive like GitHub's."""
    v = (value or "").strip().lstrip("@")
    if not v:
        return None
    if not GITHUB_LOGIN.match(v):
        raise HTTPException(422, "invalid GitHub username")
    other = s.scalar(select(User).where(func.lower(User.github_login) == v.lower()))
    if other is not None and other.id != user_id:
        raise HTTPException(409, "this GitHub account is already linked to another user")
    return v


def _out(s: Session, u: User) -> UserOut:
    out = UserOut.model_validate(u)
    out.totp_enabled = bool(u.totp_enabled)
    out.projects = s.scalar(select(func.count()).select_from(ProjectMember).where(ProjectMember.user_id == u.id))
    out.ssh_keys = s.scalar(select(func.count()).select_from(SshKey).where(SshKey.user_id == u.id))
    return out


def _signed_in(s: Session, u: User, ip: str, how: str) -> dict:
    u.last_login = utcnow()
    s.commit()
    token, expires = new_session(u)
    audit(Actor(u.username, u.role, u.id, ip), "login", "", how)
    return {"token": token, "expires_at": expires, "user": {"username": u.username, "role": u.role}}


# ---------- sign-in ----------
@router.get("/auth/options")
def auth_options():
    """What the sign-in window offers (public: no secret in it)."""
    return {"github": bool(settings.github_client_id and settings.github_client_secret)}


@router.post("/auth/login")
def login(data: LoginIn, request: Request, s: Session = Depends(get_session)):
    name, ip = data.username.strip().lower(), _ip(request)
    if _too_many("u:" + name, "ip:" + ip):
        raise HTTPException(429, "too many attempts: try again in a few minutes")
    u = s.scalar(select(User).where(User.username == name))
    if u is None or not u.active or not check_password(data.password, u.password_hash):
        _failed("u:" + name, "ip:" + ip)
        audit(None, "login.failed", name, ip=ip)
        raise HTTPException(401, "invalid username or password")
    if u.totp_enabled:
        if not data.code:
            return {"need_code": True}  # password right: now the code from the app
        step = totp_check(u.totp_secret, data.code, u.totp_last or 0)
        if step is None:
            _failed("u:" + name, "ip:" + ip)
            audit(None, "login.failed", name, "codice della verifica in due passaggi", ip=ip)
            raise HTTPException(401, "invalid code: use the one the app shows now")
        u.totp_last = step
    _FAILS.pop("u:" + name, None)
    return _signed_in(s, u, ip, "password + 2FA" if u.totp_enabled else "password")


@router.get("/auth/me")
def me(actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    u = s.get(User, actor.user_id) if actor.user_id else None
    return {"username": actor.username, "role": actor.role, "emergency": actor.emergency,
            "totp_enabled": bool(u and u.totp_enabled), "github_login": u.github_login if u else None,
            "version": VERSION}


@router.post("/auth/logout", status_code=204)
def logout(actor: Actor = Depends(require_token), cred: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    if not actor.emergency and cred:
        end_sessions(actor.user_id, token=cred.credentials)
        audit(actor, "logout")


def _own_user(actor: Actor, s: Session) -> User:
    if actor.emergency:
        raise HTTPException(400, "the emergency token has no user to change")
    return s.get(User, actor.user_id)


@router.post("/auth/password", status_code=204)
def change_own_password(data: PasswordIn, actor: Actor = Depends(require_token),
                        cred: HTTPAuthorizationCredentials | None = Depends(_bearer),
                        s: Session = Depends(get_session)):
    u = _own_user(actor, s)
    if not check_password(data.current, u.password_hash):
        raise HTTPException(400, "the current password is wrong")
    _check_password_rules(data.new)
    u.password_hash = hash_password(data.new)
    s.commit()
    end_sessions(u.id, keep=cred.credentials if cred else None)  # other browsers sign in again
    audit(actor, "user.password", u.username)


# ---------- two-step verification ----------
@router.post("/auth/2fa/setup")
def totp_setup(actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    """A new secret to scan with the authenticator app. It counts only after /auth/2fa/enable."""
    u = _own_user(actor, s)
    if u.totp_enabled:
        raise HTTPException(409, "two-step verification is already on")
    u.totp_secret = totp_secret()
    s.commit()
    uri = totp_uri(u.totp_secret, u.username)
    svg = ""
    try:
        import segno
        svg = segno.make(uri, error="m").svg_inline(scale=5, border=2)
    except Exception:  # noqa: BLE001 - without the QR the key can still be typed by hand
        pass
    return {"secret": u.totp_secret, "uri": uri, "qr_svg": svg}


@router.post("/auth/2fa/enable", status_code=204)
def totp_enable(data: CodeIn, actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    u = _own_user(actor, s)
    if not u.totp_secret:
        raise HTTPException(400, "generate the QR code first")
    step = totp_check(u.totp_secret, data.code, 0)
    if step is None:
        raise HTTPException(400, "invalid code: use the one the app shows now")
    u.totp_enabled, u.totp_last = True, step
    s.commit()
    audit(actor, "user.2fa", u.username, "attivata")


@router.post("/auth/2fa/disable", status_code=204)
def totp_disable(data: PasswordIn, actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    """Turn it off: needs the password (`current`) and a code from the app (`new`)."""
    u = _own_user(actor, s)
    if not check_password(data.current, u.password_hash):
        raise HTTPException(400, "the current password is wrong")
    if u.totp_enabled and totp_check(u.totp_secret, data.new, 0) is None:
        raise HTTPException(400, "invalid code: use the one the app shows now")
    u.totp_enabled, u.totp_secret, u.totp_last = False, None, 0
    s.commit()
    audit(actor, "user.2fa", u.username, "disattivata")


# ---------- sign-in with GitHub (OAuth App) ----------
STATE_COOKIE = "forgia_gh_state"


def _gh_on() -> None:
    if not (settings.github_client_id and settings.github_client_secret):
        raise HTTPException(404, "sign-in with GitHub is not configured")


def _base(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    return f"{proto}://{host}"


def _state_sig(state: str) -> str:
    return hmac.new(settings.api_token.encode(), f"gh:{state}".encode(), hashlib.sha256).hexdigest()


@router.get("/auth/github/start", include_in_schema=False)
def github_start(request: Request):
    _gh_on()
    state = secrets.token_urlsafe(24)
    q = urlencode({"client_id": settings.github_client_id, "redirect_uri": _base(request) + "/api/auth/github/callback",
                   "scope": "read:user", "state": state, "allow_signup": "false"})
    r = RedirectResponse("https://github.com/login/oauth/authorize?" + q, status_code=302)
    r.set_cookie(STATE_COOKIE, f"{state}.{_state_sig(state)}", max_age=600, httponly=True, samesite="lax",
                 secure=_base(request).startswith("https"), path="/api/auth/github")
    return r


async def _github_user(code: str, redirect_uri: str) -> str:
    """Exchange the code for a token and return the GitHub username. Tests replace this."""
    import httpx
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post("https://github.com/login/oauth/access_token", headers={"Accept": "application/json"},
                         data={"client_id": settings.github_client_id, "client_secret": settings.github_client_secret,
                               "code": code, "redirect_uri": redirect_uri})
        tok = r.json().get("access_token")
        if not tok:
            raise ValueError("GitHub did not grant access")
        u = await c.get("https://api.github.com/user", headers={"Authorization": f"Bearer {tok}",
                                                                 "Accept": "application/vnd.github+json"})
        return u.json()["login"]


@router.get("/auth/github/callback", include_in_schema=False)
async def github_callback(request: Request, code: str = "", state: str = "", s: Session = Depends(get_session)):
    """GitHub sends the browser back here. The console gets its session in the address fragment
    (#login=...), which never reaches a server log; on failure #login-error=<reason>."""
    _gh_on()
    ip, base = _ip(request), _base(request)

    def back(frag: str) -> RedirectResponse:
        r = RedirectResponse(f"{base}/#{frag}", status_code=302)
        r.delete_cookie(STATE_COOKIE, path="/api/auth/github")
        return r

    saved = request.cookies.get(STATE_COOKIE, "")
    st, _, sig = saved.partition(".")
    if not code or not state or st != state or not hmac.compare_digest(sig, _state_sig(state)):
        return back("login-error=state")
    if _too_many("ip:" + ip):
        return back("login-error=throttled")
    try:
        gh = await _github_user(code, base + "/api/auth/github/callback")
    except Exception:  # noqa: BLE001
        return back("login-error=github")
    u = s.scalar(select(User).where(func.lower(User.github_login) == gh.lower()))
    if u is None or not u.active:
        _failed("ip:" + ip)
        audit(None, "login.failed", gh, "GitHub: account non collegato a un utente attivo", ip=ip)
        return back("login-error=unknown")
    out = _signed_in(s, u, ip, f"GitHub {gh}")
    return back("login=" + out["token"])


# ---------- users (Admin) ----------
@router.get("/users", response_model=list[UserOut])
def list_users(_: Actor = Depends(require_admin), s: Session = Depends(get_session)):
    return [_out(s, u) for u in s.scalars(select(User).order_by(User.username))]


@router.post("/users", response_model=UserOut, status_code=201)
def create_user(data: UserCreate, actor: Actor = Depends(require_admin), s: Session = Depends(get_session)):
    name = data.username.strip().lower()
    if not USERNAME.match(name) or name == "token":
        raise HTTPException(422, "invalid username: 3-40 characters, lowercase letters, digits, dot, hyphen")
    _check_kind(data.role)
    _check_password_rules(data.password)
    if s.scalar(select(User).where(User.username == name)):
        raise HTTPException(409, "username already in use")
    u = User(username=name, password_hash=hash_password(data.password), role=data.role,
             github_login=_github_login(s, data.github_login, None))
    s.add(u)
    s.commit()
    audit(actor, "user.create", name, data.role)
    return _out(s, u)


@router.patch("/users/{uid}", response_model=UserOut)
def update_user(uid: int, data: UserUpdate, actor: Actor = Depends(require_admin), s: Session = Depends(get_session)):
    u = s.get(User, uid)
    if u is None:
        raise HTTPException(404, "user not found")
    if u.id == actor.user_id and ((data.role and data.role != "admin") or data.active is False):
        raise HTTPException(400, "you cannot remove your own Admin role or deactivate yourself")
    changes, sign_out = [], False
    if data.role is not None and data.role != u.role:
        _check_kind(data.role)
        changes.append(f"ruolo {u.role} -> {data.role}")
        u.role, sign_out = data.role, True
    if data.active is not None and data.active != u.active:
        changes.append("attivato" if data.active else "disattivato")
        u.active, sign_out = data.active, True
    if data.password:
        _check_password_rules(data.password)
        u.password_hash = hash_password(data.password)
        changes.append("password reimpostata")
        sign_out = True
    if data.github_login is not None:
        gh = _github_login(s, data.github_login, u.id)
        if gh != u.github_login:
            changes.append(f"GitHub {gh}" if gh else "GitHub scollegato")
            u.github_login = gh
    if data.reset_2fa and u.totp_enabled:
        u.totp_enabled, u.totp_secret, u.totp_last = False, None, 0
        changes.append("verifica in due passaggi azzerata")
    s.commit()
    if sign_out:
        end_sessions(u.id)  # the new role or password applies from the next sign-in
    if changes:
        audit(actor, "user.update", u.username, ", ".join(changes))
    return _out(s, u)


@router.delete("/users/{uid}", status_code=204)
def delete_user(uid: int, actor: Actor = Depends(require_admin), s: Session = Depends(get_session)):
    u = s.get(User, uid)
    if u is None:
        raise HTTPException(404, "user not found")
    if u.id == actor.user_id:
        raise HTTPException(400, "you cannot delete your own user")
    s.execute(delete(UserSession).where(UserSession.user_id == u.id))
    s.execute(delete(ProjectMember).where(ProjectMember.user_id == u.id))
    s.execute(delete(SshKey).where(SshKey.user_id == u.id))
    s.delete(u)
    s.commit()
    audit(actor, "user.delete", u.username)


# ---------- audit log (Admin) ----------
@router.get("/audit")
def audit_log(limit: int = 200, before: int | None = None, user: str = "",
              _: Actor = Depends(require_admin), s: Session = Depends(get_session)):
    q = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(max(1, min(limit, 1000)))
    if before:
        q = q.where(AuditEvent.id < before)
    if user:
        q = q.where(AuditEvent.username == user)
    return [{"id": e.id, "ts": e.ts, "username": e.username, "role": e.role, "action": e.action,
             "target": e.target, "detail": e.detail, "ip": e.ip} for e in s.scalars(q)]
