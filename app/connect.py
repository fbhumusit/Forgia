# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Open a branch's Odoo already signed in as its administrator, like "Connect" on Odoo.sh.

A collaborator has a Forgia account but usually no Odoo account in the client's database. The Open
button therefore does not just link to the Odoo login page:

1. the console asks POST /api/branches/{id}/connect. Forgia checks the caller's role with the same
   rules as rebuild, logs and shell (Admin everything, Tester development + staging, Developer
   development only), then runs `odoo shell` inside the branch container: it writes a new Odoo web
   session for the database's administrator (base.user_admin, or the first active Settings user
   when that one is archived) into Odoo's own session store and prints its id;
2. Forgia keeps that id behind a random one-time ticket valid for one minute, writes the action in
   the activity log and answers with https://<instance>/__forgia/connect?t=<ticket>;
3. Traefik sends /__forgia/connect on every instance host to forgia-api (router forgia-connect in the
   compose files). The ticket is spent, the host must be the branch's own, and Forgia answers with
   the session_id cookie for that host and a redirect to /web: the browser is in Odoo as admin.

"Open as" (Connect as on Odoo.sh): GET /api/branches/{id}/odoo-users lists the active users of the
database (internal first, then portal), and POST .../connect with {"login": ...} writes the session for
that user instead of the administrator. The login reaches `odoo shell` as an environment variable.

Speed: `odoo shell` loads the whole registry, which takes from a few seconds to half a minute on a
database with many modules (a staging copy of production). So Forgia keeps one session ready ("spare")
for each branch and user: it is made in the background when the branch is shown in the console and
after every Open, and Open hands it out at once when it is still good (same build, made less than
SPARE_TTL ago, its file still in Odoo's session store). Each spare goes to one browser only.

Public demo link (development and staging only): a project Admin turns it on in the branch tab
(GET/PUT /api/branches/{id}/public) and chooses the Odoo user visitors become and an expiry. The link
https://<instance>/__forgia/connect/demo/<token> needs no Forgia account: every visit writes a new Odoo
session for that user, like Open, and goes to /web. It stops working when it expires, when it is turned
off or renewed ("New link"), and on production branches. Each opening is in the activity log.

Nothing is installed in Odoo and no password is read or changed: the session is the same kind Odoo
writes after a normal login, and it ends with Odoo's own logout."""
import asyncio
import html
import logging
import re
import secrets
import socket
import ssl
from datetime import timedelta
import shlex
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from . import names, odoo
from .auth import Actor, audit, current_actor, need
from .config import settings
from .db import SessionLocal, get_session
from .models import Branch, Build, utcnow
from .runtime import get_runtime

log = logging.getLogger("forgia")

router = APIRouter(prefix="/api")
public = APIRouter()

PATH = "/__forgia/connect"
TICKET_TTL = 60                  # seconds between the click and the browser reaching the instance
COOKIE_MAX_AGE = 7 * 24 * 3600   # Odoo's own session lifetime
_tickets: dict[str, tuple[str, str, float]] = {}   # ticket -> (Odoo session id, host, expiry)

# Runs in `odoo shell` (stdin): `env` is a superuser environment on the branch database.
# FORGIA_AS (environment, never pasted into the script) asks for one user by login, like
# "Connect as" on Odoo.sh; empty means the administrator.
SESSION_SCRIPT = r'''
import os
from odoo import http
U = env['res.users'].sudo()
wanted = os.environ.get('FORGIA_AS', '')
if wanted:
    user = U.search([('login', '=', wanted), ('active', '=', True)], limit=1)
else:
    user = env.ref('base.user_admin', raise_if_not_found=False)
    if not user or not user.active:
        user = next((u for u in U.search([('share', '=', False)], order='id', limit=200) if u._is_system()), None)
if not user:
    print('FORGIA_ERROR=' + ('nouser' if wanted else 'noadmin'))
else:
    store = http.root.session_store
    sess = store.new()
    sess.update(http.get_default_session())
    sess.update({'db': env.cr.dbname, 'login': user.login, 'uid': user.id,
                 'context': dict(env['res.users'].with_user(user).context_get()),
                 'session_token': user.with_user(user)._compute_session_token(sess.sid)})
    store.save(sess)
    print('FORGIA_SID=' + sess.sid)
    print('FORGIA_LOGIN=' + user.login)
'''


# The quick way (no registry: from a few hundred ms to two seconds instead of `odoo shell`'s 10-30 s on a
# database with many modules). Runs with the image's python3: reads the user and database.secret with
# SQL, computes Odoo's session token (HMAC-SHA256 of the session id, keyed with the str() of a tuple
# read from res_users and the secret: the columns and their order changed between versions, so a few
# known forms are tried), writes the session with Odoo's own session store, then asks the running
# instance whether it accepts it (GET /web: a refused session is sent to /web/login). Nothing is
# guessed into use: if no form is accepted it prints FORGIA_FALLBACK and Forgia uses `odoo shell`.
# FORGIA_ASSETS=1 also loads /web and its CSS/JS bundles once, so that after a build the first real
# opening does not wait for Odoo to load and to build the interface files.
FAST_SCRIPT = r'''
import hashlib, hmac, os, re, sys, time, urllib.error, urllib.request
t0 = time.time()
def out(k, v):
    print(f"{k}={v}", flush=True)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None
opener = urllib.request.build_opener(NoRedirect)
def accepted(sid):
    """(accepted, page): /web, following Odoo's own redirects (/web -> /odoo on recent versions)."""
    path = "/web"
    for _ in range(4):
        req = urllib.request.Request("http://127.0.0.1:8069" + path, headers={"Cookie": "session_id=" + sid})
        try:
            r = opener.open(req, timeout=180)
            return r.status == 200, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location", "") or ""
            if e.code not in (301, 302, 303, 307, 308) or "/login" in loc:
                return False, ""
            path = "/" + loc.split("://", 1)[-1].split("/", 1)[-1] if "://" in loc else loc
        except Exception as e:
            out("FORGIA_FALLBACK", "http:" + type(e).__name__); sys.exit(0)
    return False, ""
def load_assets(sid, page):
    """The CSS/JS bundles, then the menus with their app icons (Odoo builds them once and keeps them in
    memory: the first opening after a start would otherwise wait for them, icons last)."""
    urls = sorted(set(re.findall(r'(?:src|href)="(/web/assets/[^"]+)"', page)))[:20]
    menus = re.search(r'"load_menus"\s*:\s*"([0-9a-f]+)"', page)       # Odoo 16-18: /load_menus/<hash>
    urls.append("/web/webclient/load_menus" + ("/" + menus.group(1) if menus else ""))   # 19: no hash
    for u in urls:
        try:
            urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8069" + u,
                                   headers={"Cookie": "session_id=" + sid}), timeout=300).read()
        except Exception:
            pass
if os.environ.get("FORGIA_WARM_SID"):     # only warm up Odoo and its interface files with a session made by odoo shell
    ok, page = accepted(os.environ["FORGIA_WARM_SID"])
    if ok:
        load_assets(os.environ["FORGIA_WARM_SID"], page)
    out("FORGIA_WARMED", int(ok)); sys.exit(0)
try:
    import psycopg2
    from odoo.tools import config
    config.parse_config([])
    from odoo import http
except Exception as e:
    out("FORGIA_FALLBACK", "import:" + type(e).__name__); sys.exit(0)
db, want = os.environ["FORGIA_DB"], os.environ.get("FORGIA_AS", "")
major = int(os.environ.get("FORGIA_MAJOR", "17"))
cn = psycopg2.connect(dbname=db); cr = cn.cursor()
if want:
    cr.execute("SELECT id, login FROM res_users WHERE login = %s AND active", (want,))
else:
    cr.execute("SELECT u.id, u.login FROM ir_model_data d JOIN res_users u ON u.id = d.res_id "
               "WHERE d.module = 'base' AND d.name = 'user_admin' AND d.model = 'res.users' AND u.active")
row = cr.fetchone()
if not row:
    out("FORGIA_FALLBACK", "user"); sys.exit(0)
uid, login = row
cr.execute("SELECT value FROM ir_config_parameter WHERE key = 'database.secret'")
secret = (cr.fetchone() or [None])[0]
cr.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'res_users'")
cols = {r[0] for r in cr.fetchall()}
cr.execute("SELECT p.lang, p.tz FROM res_users u JOIN res_partner p ON p.id = u.partner_id WHERE u.id = %s", (uid,))
lang, tz = cr.fetchone() or (None, None)
# The signed fields: id, login, password, active, plus one field for each of these modules when installed
# (auth_totp: totp_secret, auth_oauth: oauth_access_token, auth_passkey: the user's passkey ids).
cr.execute("SELECT name FROM ir_module_module WHERE state IN ('installed', 'to upgrade') "
           "AND name IN ('auth_totp', 'auth_oauth', 'auth_passkey')")
mods = {r[0] for r in cr.fetchall()}
extra = {"auth_totp": "totp_secret", "auth_oauth": "oauth_access_token"}
fields = sorted(["active", "id", "login", "password"] + [c for m, c in extra.items() if m in mods and c in cols])
def values(names):
    cr.execute("SELECT " + ", ".join('"%s"' % f for f in names) + " FROM res_users WHERE id = %s", (uid,))
    return tuple(cr.fetchone())
v = values(fields)
pk = None
if "auth_passkey" in mods:
    cr.execute("SELECT id FROM auth_passkey_key WHERE create_uid = %s ORDER BY id DESC", (uid,))
    pk = [r[0] for r in cr.fetchall()] or None
# How each version builds the key it signs (str() of a tuple; res_users.py of 16.0, 17.0, 18.0, 19.0):
#   16, 17: the fields in name order, then database.secret
#   18:     database.secret, the fields in name order, then ARRAY_AGG of the passkey ids ([None] if none)
#   19:     ((column name, value), ...) in the order of 18, with the NULL values left out
named = (("database_secret", secret),) + tuple(zip(fields, v)) + ((("auth_passkey_key_ids", pk),) if "auth_passkey" in mods else ())
forms = [("f", v + (secret,)),
         ("s", (secret,) + v + (((pk or [None]),) if "auth_passkey" in mods else ())),
         ("n", tuple(kv for kv in named if kv[1] is not None))]
exact = "f" if major <= 17 else "s" if major == 18 else "n"
forms.sort(key=lambda f: f[0] != exact)
pref = os.environ.get("FORGIA_FORM", "")
forms.sort(key=lambda f: f[0] != pref)
store = http.root.session_store
sess = store.new()
sid = sess.sid
for name, tup in forms:
    token = hmac.new(str(tup).encode(), sid.encode(), hashlib.sha256).hexdigest()
    sess = store.get(sid)
    sess.sid = sid      # not saved yet: Odoo's store hands out a new session under another id (as Odoo does)
    sess.clear()
    sess.update(http.get_default_session())
    sess.update({"db": db, "login": login, "uid": uid, "session_token": token,
                 "context": {"lang": lang or "en_US", "tz": tz or False, "uid": uid}})
    store.save(sess)
    if time.time() - t0 > 240:
        break
    ok, page = accepted(sid)
    if ok:
        sess = store.get(sid)
        if sess.get("uid") != uid:      # logged out meanwhile (renewed under another id): not usable
            continue
        out("FORGIA_SID", sid); out("FORGIA_LOGIN", login); out("FORGIA_FORM", name)
        if os.environ.get("FORGIA_ASSETS") == "1":
            load_assets(sid, page)
        out("FORGIA_MS", int((time.time() - t0) * 1000))
        sys.exit(0)
try:
    store.delete(store.get(sid))
except Exception:
    pass
out("FORGIA_FALLBACK", "token, moduli " + (",".join(sorted(mods)) or "base") + ", forme " + ",".join(f[0] for f in forms))
'''


# Active users of the database for the "Open as" list: internal users first, then portal ones.
USERS_SCRIPT = r'''
import json
U = env['res.users'].sudo().with_context(active_test=True)
for u in U.search([], order='share, name', limit=LIMIT):
    print('FORGIA_USER=' + json.dumps({'login': u.login, 'name': u.name or u.login, 'portal': bool(u.share),
                                        'admin': bool(not u.share and u._is_system())}))
'''
USERS_LIMIT = 300


def shell_cmd(p, b, script: str = SESSION_SCRIPT) -> str:
    args = ["odoo", "shell", *odoo.base_args(p, b), "--no-http", "--log-level=error"]
    return " ".join(shlex.quote(a) for a in args) + " <<'FORGIA_EOF'\n" + script + "\nFORGIA_EOF\n"


def parse_users(out: str) -> list[dict]:
    import json
    users = []
    for line in out.splitlines():
        key, sep, val = line.strip().partition("=")
        if sep and key == "FORGIA_USER":
            try:
                u = json.loads(val)
            except ValueError:
                continue
            if isinstance(u, dict) and isinstance(u.get("login"), str):
                users.append({"login": u["login"][:200], "name": str(u.get("name") or u["login"])[:200],
                              "portal": bool(u.get("portal")), "admin": bool(u.get("admin"))})
    return users


def parse(out: str) -> dict[str, str]:
    found = {}
    for line in out.splitlines():
        key, sep, val = line.strip().partition("=")
        if sep and key in ("FORGIA_SID", "FORGIA_LOGIN", "FORGIA_ERROR", "FORGIA_FALLBACK", "FORGIA_FORM", "FORGIA_MS"):
            found[key] = val.strip()
    return found


def _sweep(now: float) -> None:
    for t in [t for t, (_, _, exp) in _tickets.items() if exp < now]:
        _tickets.pop(t, None)


def issue_ticket(sid: str, host: str) -> str:
    now = time.time()
    _sweep(now)
    t = secrets.token_urlsafe(32)
    _tickets[t] = (sid, host.lower(), now + TICKET_TTL)
    return t


def spend_ticket(t: str, host: str) -> str | None:
    """The Odoo session id behind a ticket, once only, and only on the host it was made for."""
    entry = _tickets.pop(t or "", None)
    if entry is None:
        return None
    sid, want, exp = entry
    if exp < time.time() or host.lower() != want:
        return None
    return sid


# ---------- sessions made ahead of time ----------
SPARE_TTL = 6 * 3600             # an unused Odoo session lives 7 days; a spare older than this is made again
SID_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_spares: dict[tuple[int, str], tuple[str, str, str, float]] = {}   # (branch, wanted login) -> (sid, login, build key, made)
_warming: set[tuple[int, str]] = set()
_warm_slots = None               # asyncio.Semaphore: at most two `odoo shell` at a time for spares


def _build_key(b: Branch) -> str:
    """Changes at every build: a new build can recreate the database (staging refresh, development)."""
    return str(object_session(b).scalar(select(func.max(Build.id)).where(Build.branch_id == b.id)) or 0)


def _env(want: str) -> dict:
    env = {"PGHOST": settings.pg_container, "PGUSER": settings.pg_user, "PGPASSWORD": settings.pg_password}
    if want:
        env["FORGIA_AS"] = want
    return env


_forms: dict[int, str] = {}       # branch -> token form its Odoo accepted last time (tried first)


def fast_cmd() -> str:
    return "python3 - <<'FORGIA_EOF'\n" + FAST_SCRIPT + "\nFORGIA_EOF\n"


async def make_session(p, b, want: str, assets: bool = False, shell: bool = True) -> tuple[int, str, dict]:
    """A new Odoo session in the branch's database: the quick way first, `odoo shell` if it is not
    accepted. The time it took goes in Forgia's log (docker logs forgia-api)."""
    rt, cname, t0 = get_runtime(), names.container(p.name, b.name), time.monotonic()
    env = _env(want) | {"FORGIA_DB": names.db_name(p.name, b.name), "FORGIA_MAJOR": str(odoo.major(odoo.branch_version(p, b))),
                        "FORGIA_FORM": _forms.get(b.id, ""), "FORGIA_ASSETS": "1" if assets else "0"}
    code, out = await asyncio.to_thread(rt.exec, cname, fast_cmd(), env)
    got = parse(out)
    if got.get("FORGIA_SID") and SID_RE.match(got["FORGIA_SID"]):
        _forms[b.id] = got.get("FORGIA_FORM", "")
        log.info("Odoo %s/%s: session for %s ready in %.1f s (fast method, form %s%s)", p.name, b.name,
                 got.get("FORGIA_LOGIN"), time.monotonic() - t0, got.get("FORGIA_FORM"), ", interface files loaded" if assets else "")
        return code, out, got
    why = got.get("FORGIA_FALLBACK") or (out.strip().splitlines() or ["?"])[-1][:120]
    if not shell:   # a head start in the background: never load the whole registry with odoo shell for it
        log.warning("Odoo %s/%s: fast method failed (%s), early session not prepared", p.name, b.name, why)
        return code, out, {}
    t1 = time.monotonic()
    code, out = await asyncio.to_thread(rt.exec, cname, shell_cmd(p, b), _env(want))
    got = parse(out)
    log.warning("Odoo %s/%s: fast method failed (%s), session via odoo shell in %.1f s", p.name, b.name, why,
                time.monotonic() - t1)
    if assets and got.get("FORGIA_SID") and SID_RE.match(got["FORGIA_SID"]):
        await asyncio.to_thread(rt.exec, cname, fast_cmd(), {"FORGIA_WARM_SID": got["FORGIA_SID"]})
    return code, out, got


def _session_file_ok(cname: str, sid: str) -> bool:
    """Odoo (16+) keeps each session in <data dir>/sessions/<first two characters>/<sid or its first part>;
    Odoo deletes it at logout and replaces it when it renews the session."""
    if not SID_RE.match(sid):
        return False
    # recent versions name the file after the first part of the id only: any file the id starts with
    code, _ = get_runtime().exec(cname, f'for f in /var/lib/odoo/sessions/{sid[:2]}/*; do n="${{f##*/}}"; '
                                        f'[ -s "$f" ] && case "{sid}" in "$n"*) exit 0;; esac; done; exit 1')
    return code == 0


async def take_spare(b: Branch, want: str) -> tuple[str, str] | None:
    """The ready session for this branch and login, once only, if it is still good."""
    got = _spares.pop((b.id, want), None)
    if got is None:
        return None
    sid, login, key, made = got
    if key != _build_key(b) or time.time() - made > SPARE_TTL:
        return None
    ok = await asyncio.to_thread(_session_file_ok, names.container(b.project.name, b.name), sid)
    return (sid, login) if ok else None


async def warm(bid: int, want: str = "") -> None:
    """Make the spare session of a branch for a login, unless there is one or it is being made."""
    global _warm_slots
    k = (bid, want)
    if k in _warming:
        return
    _warming.add(k)
    try:
        if _warm_slots is None:
            _warm_slots = asyncio.Semaphore(2)
        async with _warm_slots:
            with SessionLocal() as s:
                b = s.get(Branch, bid)
                if b is None or get_runtime().status(names.container(b.project.name, b.name)) != "running":
                    return
                old = _spares.get(k)
                if old and old[2] == _build_key(b) and time.time() - old[3] < SPARE_TTL:
                    return
                _code, _out, got = await make_session(b.project, b, want, assets=True, shell=False)
                if got.get("FORGIA_SID"):
                    _spares[k] = (got["FORGIA_SID"], got.get("FORGIA_LOGIN", ""), _build_key(b), time.time())
    except Exception:  # noqa: BLE001 - only a head start: Open makes the session itself if needed
        pass
    finally:
        _warming.discard(k)


class ConnectIn(BaseModel):
    login: str = Field("", max_length=200)   # empty: the database administrator


def _branch(s: Session, bid: int, actor: Actor) -> Branch:
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    need(actor, b.project, b.stage)
    if get_runtime().status(names.container(b.project.name, b.name)) != "running":
        raise HTTPException(409, "l'istanza Odoo non è in esecuzione")
    return b


@router.get("/branches/{bid}/odoo-users")
async def odoo_users(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """Active users of the branch's database, to open Odoo as one of them (Connect as on Odoo.sh)."""
    b = _branch(s, bid, actor)
    p = b.project
    env = {"PGHOST": settings.pg_container, "PGUSER": settings.pg_user, "PGPASSWORD": settings.pg_password}
    script = USERS_SCRIPT.replace("LIMIT", str(USERS_LIMIT))
    code, out = await asyncio.to_thread(get_runtime().exec, names.container(p.name, b.name), shell_cmd(p, b, script), env)
    users = parse_users(out)
    if code != 0 and not users:
        raise HTTPException(502, "elenco degli utenti di Odoo non disponibile: " + (out.strip().splitlines() or ["?"])[-1][:200])
    return {"users": users, "truncated": len(users) >= USERS_LIMIT}


TRAEFIK = "traefik"      # Traefik's service in docker-compose: it answers on 443 for every instance host
CERT_WAIT = "certificato HTTPS del dominio in preparazione: riprova tra qualche minuto"


def _served_cert(host: str) -> bytes | None:
    """The certificate Traefik serves for this host (DER), None if Traefik cannot be reached."""
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # only looked at, nothing is sent
    try:
        with socket.create_connection((TRAEFIK, 443), timeout=4) as sk, ctx.wrap_socket(sk, server_hostname=host) as t:
            return t.getpeercert(binary_form=True)
    except Exception:  # noqa: BLE001 - no answer says nothing about the certificate
        return None


async def cert_ready(host: str) -> bool:
    """False only while Traefik still serves its own default certificate for the host: Let's Encrypt has
    not issued the domain's one yet (a new branch or domain), and the browser would show a certificate
    error. With Traefik's own certificates (cert resolver "self"), plain HTTP or no answer: True."""
    if settings.cert_resolver in ("", "self") or not host:
        return True
    der = await asyncio.to_thread(_served_cert, host)
    return not (der and b"TRAEFIK DEFAULT CERT" in der)


@router.post("/branches/{bid}/connect")
async def connect(bid: int, tasks: BackgroundTasks, data: ConnectIn | None = None,
                  actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    want = (data.login if data else "").strip()
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    p = b.project
    need(actor, p, b.stage)
    rt = get_runtime()
    cname = names.container(p.name, b.name)
    if rt.status(cname) != "running":
        raise HTTPException(409, "l'istanza Odoo non è in esecuzione")
    base = names.url(p.name, b.name, b.stage)
    host = urlsplit(base).hostname or ""
    if not await cert_ready(host):
        raise HTTPException(409, CERT_WAIT)
    spare = await take_spare(b, want)
    if spare:
        sid, login = spare
    else:
        code, out, got = await make_session(p, b, want)
        if got.get("FORGIA_ERROR") == "noadmin":
            raise HTTPException(409, "nel database non c'è un utente amministratore attivo")
        if got.get("FORGIA_ERROR") == "nouser":
            raise HTTPException(404, "nel database non c'è un utente attivo con questo login")
        if not got.get("FORGIA_SID"):
            raise HTTPException(502, ("accesso come utente non riuscito: " if want else "accesso come amministratore non riuscito: ") + (out.strip().splitlines() or ["?"])[-1][:200])
        sid, login = got["FORGIA_SID"], got.get("FORGIA_LOGIN", "")
    tasks.add_task(warm, b.id, want)   # the next Open is immediate
    ticket = issue_ticket(sid, host)
    audit(actor, "branch.connect", f"{p.name}/{b.name}", f"Odoo: {login}")
    return {"url": f"{base}{PATH}?t={ticket}", "login": login, "expires_in": TICKET_TTL}


@router.post("/branches/{bid}/connect/warm")
async def connect_warm(bid: int, tasks: BackgroundTasks, actor: Actor = Depends(current_actor),
                       s: Session = Depends(get_session)):
    """The console shows the branch: get the administrator's session ready in the background."""
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    need(actor, b.project, b.stage)
    ready = (b.id, "") in _spares
    if not ready and get_runtime().status(names.container(b.project.name, b.name)) == "running":
        tasks.add_task(warm, b.id, "")
    return {"ready": ready}


DENIED = ("Link scaduto o già usato: premi di nuovo Apri nella console di Forgia.\n"
          "Link expired or already used: press Open again in the Forgia console.\n"
          "Enlace caducado o ya usado: pulsa de nuevo Abrir en la consola de Forgia.\n"
          "Lien expiré ou déjà utilisé : cliquez à nouveau sur Ouvrir dans la console Forgia.")


@public.get(PATH, include_in_schema=False)
def land(request: Request, t: str = ""):
    """Reached on the instance's own host (Traefik router forgia-connect): sets Odoo's cookie there."""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    sid = spend_ticket(t, host)
    nocache = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    if sid is None:
        return PlainTextResponse(DENIED, status_code=403, headers=nocache)
    https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp = RedirectResponse("/web", status_code=303, headers=nocache)
    resp.set_cookie("session_id", sid, max_age=COOKIE_MAX_AGE, path="/", httponly=True, secure=https, samesite="lax")
    return resp


# ---------- public demo link for clients ----------
DEMO = PATH + "/demo"
DEMO_RATE = (20, 600)                  # at most 20 openings in 10 minutes for each branch
DEMO_COOKIE = 24 * 3600
_opens: dict[int, list[float]] = {}


class PublicIn(BaseModel):
    enabled: bool
    login: str = Field("", max_length=200)      # Odoo user visitors become ("" = the administrator)
    days: int = Field(30, ge=0, le=365)         # 0 = no expiry
    new_link: bool = False                      # a new token: the old link stops working


def _public_out(b: Branch) -> dict:
    on = bool(b.public_token) and b.stage != "prod"
    until = b.public_until
    expired = bool(on and until and until < utcnow())
    url = f"{names.url(b.project.name, b.name, b.stage)}{DEMO}/{b.public_token}" if on else ""
    return {"enabled": on, "url": url, "login": b.public_login or "",
            "until": until.isoformat() + "Z" if until else None, "expired": expired, "stage": b.stage}


def _admin_branch(s: Session, bid: int, actor: Actor) -> Branch:
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    need(actor, b.project, admin=True)
    return b


@router.get("/branches/{bid}/public")
def public_get(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    return _public_out(_admin_branch(s, bid, actor))


@router.put("/branches/{bid}/public")
async def public_set(bid: int, data: PublicIn, tasks: BackgroundTasks, actor: Actor = Depends(current_actor),
                     s: Session = Depends(get_session)):
    """Turn the branch's public link on or off (project Admins). Production is never public."""
    b = _admin_branch(s, bid, actor)
    if data.enabled and b.stage == "prod":
        raise HTTPException(409, "il link pubblico non è disponibile per la produzione: usa un branch di staging o di sviluppo")
    if data.enabled:
        if data.new_link or not b.public_token:
            b.public_token = secrets.token_urlsafe(24)
        b.public_login = data.login.strip()
        b.public_until = utcnow() + timedelta(days=data.days) if data.days else None
        detail = (f"attivo, Odoo: {b.public_login or 'admin'}, " +
                  (f"fino al {b.public_until:%Y-%m-%d}" if b.public_until else "senza scadenza") +
                  (", nuovo link" if data.new_link else ""))
    else:
        b.public_token, b.public_login, b.public_until = "", "", None
        detail = "disattivato"
    s.commit()
    _opens.pop(b.id, None)
    if data.enabled:
        tasks.add_task(warm, b.id, b.public_login or "")
    audit(actor, "branch.public", f"{b.project.name}/{b.name}", detail)
    return _public_out(b)


PUBLIC_MSG = {
    "denied": ("Link non valido o scaduto: chiedi un nuovo link a chi te l'ha mandato.",
               "This link is not valid or has expired: ask whoever sent it for a new one.",
               "Enlace no válido o caducado: pide uno nuevo a quien te lo envió.",
               "Lien non valide ou expiré : demandez-en un nouveau à la personne qui vous l'a envoyé."),
    "stopped": ("La demo è ferma in questo momento: riprova tra qualche minuto.",
                "The demo is not running right now: try again in a few minutes.",
                "La demo está detenida en este momento: inténtalo de nuevo en unos minutos.",
                "La démo est arrêtée pour le moment : réessayez dans quelques minutes."),
    "busy": ("Troppe aperture in poco tempo: riprova tra qualche minuto.",
             "Too many openings in a short time: try again in a few minutes.",
             "Demasiadas aperturas en poco tiempo: inténtalo de nuevo en unos minutos.",
             "Trop d'ouvertures en peu de temps : réessayez dans quelques minutes."),
    "failed": ("Non è stato possibile aprire la demo: riprova tra qualche minuto.",
               "The demo could not be opened: try again in a few minutes.",
               "No se ha podido abrir la demo: inténtalo de nuevo en unos minutos.",
               "Impossible d'ouvrir la démo : réessayez dans quelques minutes."),
}
_LANGS = ("it", "en", "es", "fr")


def _page(kind: str, status: int, accept_lang: str = "") -> HTMLResponse:
    """A small page for visitors in the browser's language first, then the other three."""
    first = next((i for i, l in enumerate(_LANGS) if accept_lang.lower().strip().startswith(l)), 1)
    order = [first] + [i for i in range(4) if i != first]
    lines = "".join(f'<p lang="{_LANGS[i]}"{"" if i == first else " class=o"}>{html.escape(PUBLIC_MSG[kind][i])}</p>'
                    for i in order)
    body = ('<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<meta name="robots" content="noindex"><title>Odoo</title><style>body{font-family:system-ui,sans-serif;'
            'max-width:34rem;margin:15vh auto;padding:0 1.2rem;color:#222}p{font-size:1.05rem;line-height:1.5}'
            '.o{color:#777;font-size:.9rem}</style></head><body>' + lines + '</body></html>')
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                                           "X-Robots-Tag": "noindex"})


def _host_of(request: Request) -> str:
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _rate_ok(bid: int, now: float) -> bool:
    n, window = DEMO_RATE
    seen = [t for t in _opens.get(bid, []) if t > now - window]
    if len(seen) >= n:
        _opens[bid] = seen
        return False
    seen.append(now)
    _opens[bid] = seen
    return True


@public.get(DEMO + "/{token}", include_in_schema=False)
async def demo(token: str, request: Request, tasks: BackgroundTasks, s: Session = Depends(get_session)):
    """The client's link: no Forgia account, Odoo opens signed in as the chosen user."""
    lang = request.headers.get("accept-language", "")
    b = s.scalar(select(Branch).where(Branch.public_token == token)) if len(token) >= 20 else None
    if b is None or b.stage == "prod" or (b.public_until and b.public_until < utcnow()):
        return _page("denied", 403, lang)
    p = b.project
    base = names.url(p.name, b.name, b.stage)
    if _host_of(request).lower() != (urlsplit(base).hostname or "").lower():
        return _page("denied", 403, lang)
    rt = get_runtime()
    cname = names.container(p.name, b.name)
    if rt.status(cname) != "running":
        return _page("stopped", 503, lang)
    if not _rate_ok(b.id, time.time()):
        return _page("busy", 429, lang)
    spare = await take_spare(b, b.public_login or "")
    if spare:
        got = {"FORGIA_SID": spare[0], "FORGIA_LOGIN": spare[1]}
    else:
        _code, _out, got = await make_session(p, b, b.public_login or "")
    tasks.add_task(warm, b.id, b.public_login or "")
    ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else ""))
    if not got.get("FORGIA_SID"):
        audit(None, "branch.public_open", f"{p.name}/{b.name}", "non riuscito: " + (got.get("FORGIA_ERROR") or "errore"), ip)
        return _page("failed", 502, lang)
    audit(None, "branch.public_open", f"{p.name}/{b.name}", f"Odoo: {got.get('FORGIA_LOGIN', '')}", ip)
    https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp = RedirectResponse("/web", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    # the visitor's browser keeps the session one day at most, and never past the link's expiry
    left = int((b.public_until - utcnow()).total_seconds()) if b.public_until else DEMO_COOKIE
    resp.set_cookie("session_id", got["FORGIA_SID"], max_age=max(60, min(DEMO_COOKIE, left)), path="/", httponly=True,
                    secure=https, samesite="lax")
    return resp
