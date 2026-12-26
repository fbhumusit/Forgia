# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Optional registration for news about Forgia (updates, important fixes, new features).

The first time a Forgia Admin signs in to the console, Forgia asks once whether they want to
register: email (required), name and company (optional) and an explicit privacy consent. The Admin
can register, answer "later" (asked again in 30 days) or "never". Nothing is sent without the
consent, nothing is sent in the background and nothing is collected about the server: the only
request leaves when the Admin presses Register, and it carries exactly what the form shows.

The data goes to the address in FORGIA_REGISTER_URL (a Formspree form: it accepts a JSON POST and
emails each sign-up to Forgia's author). The Admin can withdraw at any time in System > Registration:
Forgia sends a deletion request to the same address and forgets the data it kept here."""
import asyncio
import logging
import re
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from .auth import Actor, audit, require_admin
from .config import settings
from .db import SessionLocal
from .models import Registration, utcnow

log = logging.getLogger("forgia")
router = APIRouter(prefix="/api/system/register", dependencies=[Depends(require_admin)])

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
LATER_DAYS = 30
SENT: list[dict] = []        # fake runtime: what would have been sent (tests, demo)


class RegisterIn(BaseModel):
    email: str = Field(max_length=200)
    name: str = Field("", max_length=120)
    company: str = Field("", max_length=120)
    lang: Literal["it", "en", "es", "fr"] = "it"
    consent: bool = False

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip()
        if not EMAIL_RE.match(v):
            raise ValueError("invalid email address")
        return v

    @field_validator("name", "company")
    @classmethod
    def _plain(cls, v: str) -> str:
        return " ".join(v.split())


class SkipIn(BaseModel):
    answer: Literal["later", "never"]


def _row(s) -> Registration:
    row = s.get(Registration, 1)
    if row is None:
        row = Registration(id=1)
        s.add(row)
    return row


def _iso(d):
    return d.isoformat() + "Z" if d else None


def _out(row: Registration | None) -> dict:
    status = row.status if row else ""
    available = bool(settings.register_url)
    ask = available and (status == "" or (status == "later" and (not row.ask_after or row.ask_after <= utcnow())))
    return {"available": available, "status": status, "ask": ask,
            "email": row.email if row else "", "name": row.name if row else "",
            "company": row.company if row else "", "lang": row.lang if row else "it",
            "consent_at": _iso(row.consent_at if row else None), "sent_at": _iso(row.sent_at if row else None),
            "ask_after": _iso(row.ask_after if row else None), "destination": settings.register_url}


def _post(payload: dict) -> None:
    """One JSON POST to the registration address; raises with a short reason when it is refused."""
    if settings.runtime == "fake":
        SENT.append(payload)
        return
    import httpx
    r = httpx.post(settings.register_url, json=payload, timeout=20, follow_redirects=True,
                   headers={"Accept": "application/json", "User-Agent": "Forgia"})
    if r.status_code >= 400:
        try:
            why = "; ".join(e.get("message", "") for e in r.json().get("errors", [])) or r.text
        except ValueError:
            why = r.text
        raise RuntimeError(f"{r.status_code} {why.strip()[:200]}")


@router.get("")
def get_registration():
    with SessionLocal() as s:
        return _out(s.get(Registration, 1))


@router.post("")
async def register(data: RegisterIn, actor: Actor = Depends(require_admin)):
    if not settings.register_url:
        raise HTTPException(400, "registration is not active in this installation")
    if not data.consent:
        raise HTTPException(400, "to register, your consent to the processing of your data is needed")
    now = utcnow()
    payload = {"email": data.email, "name": data.name, "company": data.company, "language": data.lang,
               "consent": "yes", "consent_at": _iso(now), "request": "register", "source": "console",
               "_subject": "Forgia: nuova registrazione"}
    try:
        await asyncio.to_thread(_post, payload)
    except Exception as e:  # noqa: BLE001 - shown to the Admin, nothing is saved
        log.warning("registration not sent: %s", e)
        raise HTTPException(502, f"registration not sent: {str(e)[:250]}") from None
    with SessionLocal() as s:
        row = _row(s)
        row.status, row.ask_after = "done", None
        row.email, row.name, row.company, row.lang = data.email, data.name, data.company, data.lang
        row.consent_at = row.sent_at = now
        row.username = actor.username
        s.commit()
        out = _out(row)
    audit(actor, "register.send", "", data.email)
    return out


@router.post("/skip")
def skip(data: SkipIn, actor: Actor = Depends(require_admin)):
    with SessionLocal() as s:
        row = _row(s)
        if row.status == "done":
            raise HTTPException(400, "this installation is already registered")
        row.status = data.answer
        row.ask_after = utcnow() + timedelta(days=LATER_DAYS) if data.answer == "later" else None
        row.username = actor.username
        s.commit()
        out = _out(row)
    audit(actor, "register.skip", "", data.answer)
    return out


@router.delete("")
async def withdraw(actor: Actor = Depends(require_admin)):
    """Withdraw the consent: a deletion request goes to the same address, then the local copy is erased."""
    with SessionLocal() as s:
        row = s.get(Registration, 1)
        if not row or row.status != "done":
            raise HTTPException(400, "this installation is not registered")
        email = row.email
    if settings.register_url:
        payload = {"email": email, "request": "delete", "source": "console", "requested_at": _iso(utcnow()),
                   "_subject": "Forgia: richiesta di cancellazione"}
        try:
            await asyncio.to_thread(_post, payload)
        except Exception as e:  # noqa: BLE001
            log.warning("deletion request not sent: %s", e)
            raise HTTPException(502, f"deletion request not sent: {str(e)[:250]}") from None
    with SessionLocal() as s:
        row = _row(s)
        row.status, row.ask_after = "withdrawn", None
        row.email = row.name = row.company = ""
        row.consent_at = row.sent_at = None
        row.username = actor.username
        s.commit()
        out = _out(row)
    audit(actor, "register.withdraw", "", email)
    return out

