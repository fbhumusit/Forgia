# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Email alerts for whoever runs Forgia: failed builds, backups, off-site copies and Odoo updates.

Odoo.sh tells project admins by email when something needs them; Forgia had nothing like it. Here a
Forgia Admin sets an SMTP server and the recipients in System > Notifications, chooses which events
send an email, and can send a test email. Messages are written in the language chosen there.

Sending never makes the operation fail: an alert that cannot leave is written in Forgia's log.
The same alert for the same branch is sent at most once every few hours (a scheduled backup that
keeps failing is retried every five minutes: one email is enough)."""
import asyncio
import logging
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from typing import Literal

from .auth import Actor, audit, require_admin
from .config import settings
from .db import SessionLocal
from .models import NotifySettings, utcnow

log = logging.getLogger("forgia")
router = APIRouter(prefix="/api/system/notify", dependencies=[Depends(require_admin)])

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
REPEAT_S = 6 * 3600          # same alert (event + target) at most once in this window; builds excepted
_last: dict[tuple, float] = {}
SENT: list[dict] = []        # fake runtime: what would have been sent (tests, demo)

STAGES = {"prod": ("produzione", "production", "producción", "production"),
          "staging": ("staging", "staging", "staging", "staging"),
          "dev": ("sviluppo", "development", "desarrollo", "développement")}
LANGS = ("it", "en", "es", "fr")

# subject, first line; {p} project, {b} branch, {s} stage, {k} backup kind, {v} Odoo version
TEXTS = {
    "build": (("[Forgia] Build fallita: {p} / {b} ({s})",
               "La build del branch {b} ({s}) del progetto {p} è fallita."),
              ("[Forgia] Build failed: {p} / {b} ({s})",
               "The build of branch {b} ({s}) in project {p} failed."),
              ("[Forgia] Build fallida: {p} / {b} ({s})",
               "La build del branch {b} ({s}) del proyecto {p} ha fallado."),
              ("[Forgia] Échec du build : {p} / {b} ({s})",
               "Le build de la branche {b} ({s}) du projet {p} a échoué.")),
    "backup": (("[Forgia] Backup non riuscito: {p} / {b}",
                "Il backup {k} del branch {b} del progetto {p} non è riuscito."),
               ("[Forgia] Backup failed: {p} / {b}",
                "The {k} backup of branch {b} in project {p} failed."),
               ("[Forgia] Copia de seguridad fallida: {p} / {b}",
                "La copia de seguridad {k} del branch {b} del proyecto {p} ha fallado."),
               ("[Forgia] Échec de la sauvegarde : {p} / {b}",
                "La sauvegarde {k} de la branche {b} du projet {p} a échoué.")),
    "offsite": (("[Forgia] Copia fuori sede non riuscita: {p} / {b}",
                 "Il backup del branch {b} del progetto {p} è stato fatto, ma la copia fuori sede non è riuscita."),
                ("[Forgia] Off-site copy failed: {p} / {b}",
                 "The backup of branch {b} in project {p} was made, but the off-site copy failed."),
                ("[Forgia] Copia externa fallida: {p} / {b}",
                 "La copia de seguridad del branch {b} del proyecto {p} se ha hecho, pero la copia externa ha fallado."),
                ("[Forgia] Échec de la copie externe : {p} / {b}",
                 "La sauvegarde de la branche {b} du projet {p} a été faite, mais la copie externe a échoué.")),
    "update": (("[Forgia] Aggiornamento di Odoo {v} non riuscito",
                "L'aggiornamento di Odoo {v} non è riuscito."),
               ("[Forgia] Odoo {v} update failed",
                "The Odoo {v} update failed."),
               ("[Forgia] Actualización de Odoo {v} fallida",
                "La actualización de Odoo {v} ha fallado."),
               ("[Forgia] Échec de la mise à jour d'Odoo {v}",
                "La mise à jour d'Odoo {v} a échoué.")),
    "test": (("[Forgia] Email di prova",
              "Questa è un'email di prova: le notifiche di Forgia arrivano a questo indirizzo."),
             ("[Forgia] Test email",
              "This is a test email: Forgia notifications reach this address."),
             ("[Forgia] Correo de prueba",
              "Este es un correo de prueba: las notificaciones de Forgia llegan a esta dirección."),
             ("[Forgia] E-mail de test",
              "Ceci est un e-mail de test : les notifications Forgia arrivent à cette adresse.")),
}
LABELS = {  # detail lines
    "reason": ("Motivo", "Reason", "Motivo", "Cause"),
    "commit": ("Commit", "Commit", "Commit", "Commit"),
    "open": ("Apri la console", "Open the console", "Abrir la consola", "Ouvrir la console"),
    "footer": ("Messaggio automatico di Forgia ({d}). Le notifiche si cambiano in Sistema › Notifiche.",
               "Automatic message from Forgia ({d}). Notifications are set in System › Notifications.",
               "Mensaje automático de Forgia ({d}). Las notificaciones se cambian en Sistema › Notificaciones.",
               "Message automatique de Forgia ({d}). Les notifications se règlent dans Système › Notifications."),
}
KINDS = {"manual": ("manuale", "manual", "manual", "manuelle"),
         "scheduled": ("pianificato", "scheduled", "programada", "planifiée"),
         "daily": ("giornaliero", "daily", "diaria", "quotidienne"),
         "pre-deploy": ("prima del deploy", "pre-deploy", "previa al despliegue", "avant déploiement"),
         "pre-rename": ("prima della rinomina", "pre-rename", "previa al cambio de nombre", "avant renommage")}


def console_url() -> str:
    scheme = "https" if settings.cert_resolver else "http"
    port = f":{settings.public_port}" if settings.public_port else ""
    return f"{scheme}://console.{settings.base_domain}{port}"


def _get(s) -> NotifySettings:
    row = s.get(NotifySettings, 1)
    if row is None:
        row = NotifySettings(id=1)
        s.add(row)
        s.flush()
    return row


def _snapshot() -> dict | None:
    with SessionLocal() as s:
        row = s.get(NotifySettings, 1)
        if row is None:
            return None
        return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def recipients(raw: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,;\s]+", raw or "") if x.strip()]


def wanted(cfg: dict | None, event: str, stage: str = "") -> bool:
    if not cfg or not cfg.get("enabled") or not cfg.get("host") or not recipients(cfg.get("recipients", "")):
        return False
    if event == "build":
        scope = cfg.get("on_build") or "off"
        return {"prod": stage == "prod", "prod_staging": stage in ("prod", "staging"), "all": True}.get(scope, False)
    return bool(cfg.get({"backup": "on_backup", "offsite": "on_offsite", "update": "on_update"}.get(event, ""), False))


def compose(cfg: dict, event: str, project: str = "", branch: str = "", stage: str = "", kind: str = "",
            version: str = "", reason: str = "", commit: str = "", link: str = "") -> tuple[str, str]:
    li = LANGS.index(cfg.get("lang") if cfg.get("lang") in LANGS else "it")
    subject, first = TEXTS[event][li]
    vals = {"p": project, "b": branch, "s": STAGES.get(stage, (stage,) * 4)[li],
            "k": KINDS.get(kind, (kind,) * 4)[li], "v": version}
    lines = [first.format(**vals), ""]
    if commit:
        lines.append(f"{LABELS['commit'][li]}: {commit}")
    if reason:
        lines.append(f"{LABELS['reason'][li]}: {reason}")
    lines += ["", f"{LABELS['open'][li]}: {link or console_url()}", "", "-- ",
              LABELS["footer"][li].format(d=settings.base_domain)]
    return subject.format(**vals), "\n".join(lines)


def _smtp_send(cfg: dict, to: list[str], subject: str, body: str) -> None:
    msg = EmailMessage()
    sender = cfg.get("sender") or cfg.get("username") or f"forgia@{settings.base_domain}"
    msg["From"], msg["To"], msg["Subject"] = sender, ", ".join(to), subject
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain=settings.base_domain)
    msg.set_content(body)
    if settings.runtime == "fake":
        SENT.append({"to": to, "subject": subject, "body": body})
        return
    host, port, sec = cfg["host"], int(cfg.get("port") or 587), cfg.get("security") or "starttls"
    ctx = ssl.create_default_context()
    if sec == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=30, context=ctx)
    else:
        smtp = smtplib.SMTP(host, port, timeout=30)
    with smtp:
        smtp.ehlo()
        if sec == "starttls":
            smtp.starttls(context=ctx)
            smtp.ehlo()
        if cfg.get("username"):
            smtp.login(cfg["username"], cfg.get("password") or "")
        smtp.send_message(msg)


async def send(event: str, key: str = "", **ctx) -> bool:
    """Send one alert if it is enabled. Never raises. Returns whether an email left."""
    try:
        cfg = await asyncio.to_thread(_snapshot)
        if not wanted(cfg, event, ctx.get("stage", "")):
            return False
        if event != "build":
            k = (event, key)
            if time.monotonic() - _last.get(k, -REPEAT_S) < REPEAT_S:
                return False
            _last[k] = time.monotonic()
        subject, body = compose(cfg, event, **ctx)
        await asyncio.to_thread(_smtp_send, cfg, recipients(cfg["recipients"]), subject, body)
        return True
    except Exception as e:  # noqa: BLE001 - an alert must never break what it reports on
        log.warning("notification %s not sent: %s", event, e)
        return False


def last_error(lines: list[str]) -> str:
    """The most telling line of a failed build or update, for the email."""
    for rx in (r"(?:ERRORE|ERROR): (.+)", r" (?:ERROR|CRITICAL) .*?: (.+)", r"(\w*(?:Error|Exception)\b:.+)"):
        for line in reversed(lines):
            m = re.search(rx, line)
            if m:
                return m.group(1).strip()[:300]
    return ""


# ---------- settings (System > Notifications, Forgia Admins) ----------
class NotifyIn(BaseModel):
    enabled: bool = False
    host: str = Field("", max_length=200)
    port: int = Field(587, ge=1, le=65535)
    security: Literal["starttls", "ssl", "none"] = "starttls"
    username: str = Field("", max_length=200)
    password: str | None = Field(None, max_length=300)   # None or empty: keep the stored one
    clear_password: bool = False
    sender: str = Field("", max_length=200)
    recipients: str = Field("", max_length=1000)
    lang: Literal["it", "en", "es", "fr"] = "it"
    on_build: Literal["off", "prod", "prod_staging", "all"] = "prod"
    on_backup: bool = True
    on_offsite: bool = True
    on_update: bool = True

    @field_validator("host", "username", "sender")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("recipients")
    @classmethod
    def _recipients(cls, v: str) -> str:
        found = recipients(v)
        bad = [x for x in found if not EMAIL_RE.match(x)]
        if bad:
            raise ValueError("indirizzo email non valido: " + bad[0][:80])
        return ", ".join(found)

    @field_validator("sender")
    @classmethod
    def _sender(cls, v: str) -> str:
        addr = re.search(r"<([^>]+)>", v).group(1) if "<" in v and ">" in v else v
        if v and not EMAIL_RE.match(addr.strip()):
            raise ValueError("indirizzo del mittente non valido")
        return v


def _out(row: NotifySettings | None) -> dict:
    d = {c.name: getattr(row, c.name) for c in NotifySettings.__table__.columns} if row else \
        {c.name: c.default.arg if c.default is not None and not callable(c.default.arg) else None
         for c in NotifySettings.__table__.columns}
    d["has_password"] = bool(d.pop("password", ""))
    d.pop("id", None)
    d["updated_at"] = d["updated_at"].isoformat() + "Z" if d.get("updated_at") else None
    d["console_url"] = console_url()
    return d


@router.get("")
def get_settings():
    with SessionLocal() as s:
        return _out(s.get(NotifySettings, 1))


@router.put("")
def put_settings(data: NotifyIn, actor: Actor = Depends(require_admin)):
    if data.enabled and not data.host:
        raise HTTPException(400, "serve il server SMTP")
    if data.enabled and not recipients(data.recipients):
        raise HTTPException(400, "serve almeno un destinatario")
    with SessionLocal() as s:
        row = _get(s)
        for k, v in data.model_dump(exclude={"password", "clear_password"}).items():
            setattr(row, k, v)
        if data.clear_password:
            row.password = ""
        elif data.password:
            row.password = data.password
        row.updated_at = utcnow()
        s.commit()
        out = _out(row)
    audit(actor, "notify.update", "", f"enabled={data.enabled}, host={data.host}, to={data.recipients}"[:500])
    return out


@router.post("/test")
async def test_email(actor: Actor = Depends(require_admin)):
    cfg = await asyncio.to_thread(_snapshot)
    if not cfg or not cfg.get("host"):
        raise HTTPException(400, "serve il server SMTP")
    to = recipients(cfg.get("recipients", ""))
    if not to:
        raise HTTPException(400, "serve almeno un destinatario")
    subject, body = compose(cfg, "test")
    try:
        await asyncio.to_thread(_smtp_send, cfg, to, subject, body)
    except Exception as e:  # noqa: BLE001 - shown to the Admin as it is
        audit(actor, "notify.test", "", f"non riuscita: {e}"[:500])
        return {"ok": False, "message": f"invio non riuscito: {str(e)[:300]}"}
    audit(actor, "notify.test", "", ", ".join(to)[:500])
    return {"ok": True, "message": "email di prova inviata"}
