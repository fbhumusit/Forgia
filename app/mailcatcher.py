# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Mail catcher (Mailpit) for staging and development, as on Odoo.sh.

Odoo outside production sends through forgia-mailpit (odoo.mail_args): neutralization turns off the
mail servers copied from production, so Odoo falls back to its default server, which is the catcher.
Each branch signs in to the catcher with its own user name, and Mailpit tags every message with it
(MP_TAGS_USERNAME): that is how the console shows one branch's mail only.

- Collaborators read a branch's mail in the console (tab "Email"), with the same role rules as the
  branch's logs and shell: Tester development + staging, Developer development only. Forgia never
  hands them Mailpit itself, which shows every branch: it reads Mailpit's API for them.
- Forgia Admins can also open Mailpit's own page at https://console.<domain>/mail/, behind the same
  short-lived cookie gate as Adminer (/db/).
Production never uses the catcher: its mail is really sent."""
import hashlib
import hmac
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from . import names, odoo
from .auth import Actor, audit, current_actor, need, require_admin
from .config import settings
from .db import get_session
from .models import Branch
from .runtime import get_runtime

router = APIRouter(prefix="/api")
COOKIE = "forgia_mail"
PATH = "/mail"
TTL = 8 * 3600


def client() -> httpx.Client:
    """Mailpit's API on the forgia network (tests replace this)."""
    return httpx.Client(base_url=settings.mail_catcher_api.rstrip("/") + "/api/v1", timeout=10)


def _call(method: str, path: str, **kw) -> httpx.Response:
    if not settings.mail_catcher:
        raise HTTPException(503, "mail catcher not active in this installation")
    try:
        with client() as c:
            r = c.request(method, path, **kw)
    except httpx.HTTPError:
        raise HTTPException(503, "mail catcher not reachable") from None
    if r.status_code == 404:
        raise HTTPException(404, "email not found")
    if r.status_code >= 400:
        raise HTTPException(502, f"the mail catcher answered {r.status_code}")
    return r


def _branch(s: Session, bid: int, actor: Actor) -> Branch:
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, f"Branch {bid} not found")
    need(actor, b.project, b.stage)
    if b.stage == "prod":
        raise HTTPException(400, "in production emails are really sent: the mail catcher does not catch them")
    return b


def _query(tag: str) -> str:
    return f'tag:"{tag}"'


def _addr(a: dict | None) -> str:
    if not a:
        return ""
    return f'{a.get("Name")} <{a.get("Address")}>' if a.get("Name") else a.get("Address", "")


def _summary(m: dict) -> dict:
    return {"id": m["ID"], "from": _addr(m.get("From")), "to": [_addr(x) for x in m.get("To") or []],
            "subject": m.get("Subject", ""), "created": m.get("Created") or m.get("Date"),
            "read": m.get("Read", False), "size": m.get("Size", 0),
            "attachments": m.get("Attachments") if isinstance(m.get("Attachments"), int) else len(m.get("Attachments") or []),
            "snippet": m.get("Snippet", "")}


def _own(b: Branch, mid: str) -> dict:
    """The message, only if this branch sent it (ids of other branches' mail answer 404)."""
    m = _call("GET", f"/message/{mid}").json()
    if m.get("Username") != odoo.mail_tag(b.project, b):
        raise HTTPException(404, "email not found")
    return m


def catching(b: Branch) -> bool:
    """True when the branch's Odoo runs with the catcher as its outgoing server (built after the
    catcher arrived); an older container keeps its old command line until the next build."""
    cmd = get_runtime().command(names.container(b.project.name, b.name)) or []
    return bool(settings.mail_catcher) and settings.mail_catcher in cmd


@router.get("/branches/{bid}/mails")
def list_mails(bid: int, limit: int = 100, start: int = 0, actor: Actor = Depends(current_actor),
               s: Session = Depends(get_session)):
    b = _branch(s, bid, actor)
    r = _call("GET", "/search", params={"query": _query(odoo.mail_tag(b.project, b)),
                                        "limit": max(1, min(limit, 500)), "start": max(0, start)}).json()
    tag = odoo.mail_tag(b.project, b)
    msgs = [m for m in r.get("messages") or [] if m.get("Username") == tag]
    return {"catching": catching(b), "total": r.get("messages_count", len(msgs)),
            "unread": r.get("messages_unread", 0), "messages": [_summary(m) for m in msgs]}


@router.get("/branches/{bid}/mails/{mid}")
def read_mail(bid: int, mid: str, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    b = _branch(s, bid, actor)
    m = _own(b, mid)
    audit(actor, "branch.mail", f"{b.project.name}/{b.name}", (m.get("Subject") or "")[:200])
    return {**_summary(m), "cc": [_addr(x) for x in m.get("Cc") or []],
            "reply_to": [_addr(x) for x in m.get("ReplyTo") or []], "date": m.get("Date"),
            "text": m.get("Text", ""), "html": m.get("HTML", ""),
            "files": [{"part": a.get("PartID"), "name": a.get("FileName") or a.get("PartID"),
                       "type": a.get("ContentType", ""), "size": a.get("Size", 0)}
                      for a in (m.get("Attachments") or [])]}


@router.get("/branches/{bid}/mails/{mid}/part/{part}")
def mail_attachment(bid: int, mid: str, part: str, actor: Actor = Depends(current_actor),
                    s: Session = Depends(get_session)):
    b = _branch(s, bid, actor)
    m = _own(b, mid)
    att = next((a for a in m.get("Attachments") or [] if a.get("PartID") == part), None)
    if att is None:
        raise HTTPException(404, "attachment not found")
    r = _call("GET", f"/message/{mid}/part/{part}")
    name = (att.get("FileName") or f"allegato-{part}").replace('"', "")
    # always a download, never shown in the console's own page (an attachment may be HTML)
    return Response(r.content, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "X-Content-Type-Options": "nosniff"})


@router.delete("/branches/{bid}/mails", status_code=204)
def clear_mails(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    b = _branch(s, bid, actor)
    _call("DELETE", "/search", params={"query": _query(odoo.mail_tag(b.project, b))})
    audit(actor, "branch.mail_clear", f"{b.project.name}/{b.name}")
    return Response(status_code=204)


# ---------- Mailpit's own page, for Forgia Admins (same gate as Adminer) ----------
def _sign(exp: int) -> str:
    return hmac.new(settings.api_token.encode(), f"mailcatcher:{exp}".encode(), hashlib.sha256).hexdigest()


def _valid(value: str | None) -> bool:
    try:
        exp, sig = (value or "").split(".", 1)
        return int(exp) > time.time() and hmac.compare_digest(sig, _sign(int(exp)))
    except ValueError:
        return False


@router.post("/mailcatcher/session")
def open_session(request: Request, response: Response, actor: Actor = Depends(require_admin)):
    """Sets the cookie that opens /mail/ (every branch's mail) for a few hours."""
    if not settings.mail_catcher:
        raise HTTPException(503, "mail catcher not active in this installation")
    exp = int(time.time()) + TTL
    https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(COOKIE, f"{exp}.{_sign(exp)}", max_age=TTL, path=PATH, httponly=True,
                        secure=https, samesite="strict")
    audit(actor, "system.mailcatcher", "Mailpit")
    return {"url": f"{PATH}/", "expires_in": TTL}


@router.get("/mailcatcher/check", include_in_schema=False)
def check(request: Request):
    """Called by Traefik before every request to /mail/: the browser's cookies come along."""
    if _valid(request.cookies.get(COOKIE)):
        return PlainTextResponse("ok")
    return PlainTextResponse("Accesso negato: apri le email dalla console di Forgia (Sistema > Apri email).\n"
                             "Access denied: open the emails from the Forgia console (System > Open emails).\n"
                             "Acceso denegado: abre los correos desde la consola de Forgia (Sistema > Abrir correos).\n"
                             "Accès refusé : ouvrez les e-mails depuis la console Forgia (Système > Ouvrir les e-mails).",
                             status_code=401)
