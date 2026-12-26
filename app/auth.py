# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Who is calling, and what they may do.

Every request carries a bearer token. It is either the token of a signed-in user (a session that
expires) or FORGIA_API_TOKEN from .env: that one stays as emergency access and for scripts, and
counts as an Admin named "token".

An admin user sees every project and the server. Any other user sees only the projects they
collaborate on, with a role per project as on Odoo.sh: admin (everything in that project), tester
(development and staging branches), developer (development branches only). Collaborators can all
see the project, its branches and the build history."""
import base64
import hashlib
import hmac
import logging
import random
import secrets
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Depends, HTTPException, Request, WebSocket, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import delete, select

from .config import settings
from .db import SessionLocal
from .models import AuditEvent, Project, ProjectMember, User, UserSession, utcnow

log = logging.getLogger("forgia")
_bearer = HTTPBearer(auto_error=False)

SESSION_HOURS = 12
AUDIT_KEEP_DAYS = 365


@dataclass(frozen=True)
class Actor:
    username: str
    role: str
    user_id: int | None = None
    ip: str = ""

    @property
    def emergency(self) -> bool:
        return self.user_id is None


# ---------- passwords (scrypt from the standard library: no extra package) ----------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$16384$8$1$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, h = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(h)))
        return hmac.compare_digest(got, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_session(user: User) -> tuple[str, object]:
    token = secrets.token_urlsafe(32)
    expires = utcnow() + timedelta(hours=SESSION_HOURS)
    with SessionLocal() as s:
        s.add(UserSession(token_hash=_digest(token), user_id=user.id, expires_at=expires))
        s.execute(delete(UserSession).where(UserSession.expires_at < utcnow()))
        s.commit()
    return token, expires


def end_sessions(user_id: int, token: str | None = None, keep: str | None = None) -> None:
    """Sign out one browser (token) or every browser of a user (except `keep`)."""
    with SessionLocal() as s:
        q = delete(UserSession).where(UserSession.user_id == user_id)
        if token:
            q = q.where(UserSession.token_hash == _digest(token))
        if keep:
            q = q.where(UserSession.token_hash != _digest(keep))
        s.execute(q)
        s.commit()


def _ip(conn) -> str:
    fwd = conn.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() or (conn.client.host if conn.client else ""))[:64]


def actor_from_token(token: str | None, ip: str = "") -> Actor | None:
    if not token:
        return None
    if secrets.compare_digest(token, settings.api_token):
        return Actor("token", "admin", None, ip)
    with SessionLocal() as s:
        row = s.execute(select(UserSession, User).join(User, User.id == UserSession.user_id)
                        .where(UserSession.token_hash == _digest(token))).first()
        if row is None:
            return None
        us, u = row
        if us.expires_at < utcnow() or not u.active:
            s.delete(us)
            s.commit()
            return None
        return Actor(u.username, u.role, u.id, ip)


# ---------- FastAPI dependencies ----------
def require_token(request: Request, cred: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> Actor:
    actor = actor_from_token(cred.credentials if cred else None, _ip(request))
    if actor is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token mancante o non valido",
                            headers={"WWW-Authenticate": "Bearer"})
    request.state.actor = actor
    return actor


current_actor = require_token


def require_admin(actor: Actor = Depends(require_token)) -> Actor:
    if actor.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "serve il ruolo Admin")
    return actor


def project_role(actor: Actor, project_id: int) -> str | None:
    """The actor's role in a project: admin for Forgia admins, else their collaborator role, or None."""
    if actor.role == "admin":
        return "admin"
    with SessionLocal() as s:
        return s.scalar(select(ProjectMember.role).where(ProjectMember.project_id == project_id,
                                                          ProjectMember.user_id == actor.user_id))


def visible_projects(actor: Actor) -> dict[int, str] | None:
    """Project id -> role for a collaborator; None for an admin (every project)."""
    if actor.role == "admin":
        return None
    with SessionLocal() as s:
        return dict(s.execute(select(ProjectMember.project_id, ProjectMember.role)
                              .where(ProjectMember.user_id == actor.user_id)).all())


def stage_allowed(role: str | None, stage: str) -> bool:
    if role == "admin":
        return True
    if role == "tester":
        return stage in ("dev", "staging")
    return role == "developer" and stage == "dev"


def need(actor: Actor, project: Project, stage: str | None = None, admin: bool = False) -> str:
    """Raise unless the actor may act on the project (on a branch of `stage`, or as project admin).
    A project the actor does not collaborate on answers 404, as if it did not exist."""
    role = project_role(actor, project.id)
    if role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "progetto non trovato")
    if admin and role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "serve il ruolo Admin del progetto")
    if stage is not None and not stage_allowed(role, stage):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "il tuo ruolo non permette questa operazione su questo branch")
    return role


async def ws_authorized(ws: WebSocket) -> Actor | None:
    """Browsers cannot set headers on websockets: the token comes as ?token=..."""
    actor = actor_from_token(ws.query_params.get("token"), _ip(ws))
    if actor is not None:
        return actor
    await ws.close(code=4401)
    return None


# ---------- audit log ----------
def audit(actor: Actor | None, action: str, target: str = "", detail: str = "", ip: str = "") -> None:
    """Record an action. Never makes the action fail: a broken log is reported, not raised."""
    try:
        with SessionLocal() as s:
            s.add(AuditEvent(username=actor.username if actor else "", role=actor.role if actor else "",
                             action=action[:40], target=(target or "")[:200], detail=(detail or "")[:500],
                             ip=(ip or (actor.ip if actor else ""))[:64]))
            if random.random() < 0.02:
                s.execute(delete(AuditEvent).where(AuditEvent.ts < utcnow() - timedelta(days=AUDIT_KEEP_DAYS)))
            s.commit()
    except Exception:  # noqa: BLE001
        log.exception("activity log: write failed (%s %s)", action, target)


# ---------- two-step verification (TOTP, RFC 6238: Google Authenticator, Authy, 1Password...) ----------
TOTP_STEP = 30


def totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    h = hmac.new(key, counter.to_bytes(8, "big"), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return f"{(int.from_bytes(h[o:o + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_check(secret: str, code: str, last_step: int = 0, now: float | None = None) -> int | None:
    """The time step the code belongs to (one step of clock drift allowed), or None. A step at or
    before `last_step` is refused, so a code cannot be used twice."""
    import time
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != 6:
        return None
    step = int((now if now is not None else time.time()) // TOTP_STEP)
    for st in (step - 1, step, step + 1):
        if st > last_step and hmac.compare_digest(_hotp(secret, st), code):
            return st
    return None


def totp_uri(secret: str, username: str) -> str:
    from urllib.parse import quote
    issuer = f"Forgia {settings.base_domain}"
    return (f"otpauth://totp/{quote(issuer)}:{quote(username)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits=6&period={TOTP_STEP}")
