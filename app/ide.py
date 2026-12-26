# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Online editor of a development or staging branch: JupyterLab next to its Odoo, like the editor of Odoo.sh.

What the user gets, at https://<branch host>/__forgia/ide/:
- the branch's code (the checkout Forgia built), editable, with a terminal (git included) in the same
  image and with the same files as the branch's Odoo;
- notebooks on the kernel "Odoo shell": `env` is a superuser environment on the branch database, as
  in `odoo shell` (changes are saved with env.cr.commit()).

How it runs:
1. POST /api/branches/{id}/ide checks the caller's role with the same rules as Open, Shell and Logs
   (Admin everything, Tester development + staging, Developer development only); production is
   refused. The first time, Forgia builds the image forgia-ide:<hash> FROM the branch's own Odoo image
   (with its Python libraries) adding JupyterLab in /opt/forgia/jupyter and the kernel in
   /opt/forgia/kernel (a venv that also sees Odoo's own libraries). This takes a few minutes, in the
   background: the console asks again until the answer is "ready".
2. The container <instance>-ide runs as the odoo user with the branch's volumes; the code is mounted
   read-write (the Odoo container keeps it read-only) and handed to the odoo user before each start.
   JupyterLab has a random token derived from FORGIA_API_TOKEN, unknown to the browser: nobody reaches
   it directly, not even from the other containers on the "forgia" network.
3. Traefik routes /__forgia/ide/ on the branch host to that container through forwardAuth:
   GET /api/ide/check. With ?forgia_t=<one-time ticket> (valid one minute, made by step 1 and written
   in the activity log) it answers with a signed cookie for that path and a redirect; afterwards it
   checks the cookie (user still active, role still allowed, same branch) and gives Traefik the
   Authorization header with JupyterLab's token.
4. After 30 minutes without activity JupyterLab stops by itself; a build of the branch closes it too
   (the build replaces the code, and an open kernel would hold the database), and it is removed with
   the branch.

Edits are made on the build's checkout, as on Odoo.sh: the next build replaces the tracked files with
the repository's, so changes are kept by committing and pushing them (the checkout has no token: the
user pushes with their own credentials)."""
import asyncio
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

from . import names, odoo
from .auth import Actor, audit, current_actor, need, project_role, stage_allowed
from .config import settings
from .db import SessionLocal, get_session
from .models import Branch, User
from .runtime import get_runtime

router = APIRouter(prefix="/api")
public = APIRouter()

PREFIX = "/__forgia/ide/"
PORT = 8888
IDLE = 1800                       # seconds without activity before JupyterLab stops itself
MEM = "2g"                        # JupyterLab, the kernels and an `odoo-update` of the modules
COOKIE = "forgia_ide"
COOKIE_TTL = 8 * 3600
TICKET_TTL = 60
CHECK_CACHE = 30                  # seconds a positive check is remembered (every file and websocket asks)
STAGES = ("dev", "staging")

# Installs JupyterLab (isolated venv) and the kernel (venv that sees Odoo's libraries) in an Odoo image.
INSTALL_SCRIPT = r"""#!/bin/sh
set -e
NEED=""
python3 -c 'import ensurepip' 2>/dev/null || NEED="$NEED python3-venv"
command -v git >/dev/null || NEED="$NEED git"
if [ -n "$NEED" ]; then
  apt-get update && apt-get install -y --no-install-recommends $NEED && rm -rf /var/lib/apt/lists/*
fi
python3 -m venv /opt/forgia/jupyter
/opt/forgia/jupyter/bin/pip install --no-cache-dir 'jupyterlab>=4.2,<5'
python3 -m venv --system-site-packages /opt/forgia/kernel
/opt/forgia/kernel/bin/pip install --no-cache-dir ipykernel
mkdir -p /opt/forgia/jupyter/share/jupyter/kernels/odoo
cp /tmp/forgia-ide/kernel.json /opt/forgia/jupyter/share/jupyter/kernels/odoo/kernel.json
cp /tmp/forgia-ide/odoo_env.py /opt/forgia/odoo_env.py
cp /tmp/forgia-ide/odoo-update /usr/local/bin/odoo-update && chmod 755 /usr/local/bin/odoo-update
rm -rf /tmp/forgia-ide
"""

# Run by the kernel "Odoo shell" before the first cell: the same environment as `odoo shell`.
ODOO_ENV = r'''
import json as _json
import os as _os


def _forgia_odoo():
    import odoo
    from odoo import api
    from odoo.modules.registry import Registry
    from odoo.service import server
    from odoo.tools import config
    args = _json.loads(_os.environ.get("FORGIA_ODOO_ARGS") or "[]")
    # like the entrypoint of the official image: the database server from the environment
    for opt, var in (("--db_host", "HOST"), ("--db_user", "USER"), ("--db_password", "PASSWORD")):
        if _os.environ.get(var):
            args.append(f"{opt}={_os.environ[var]}")
    try:
        config.parse_config(args, setup_logging=True)
    except TypeError:  # Odoo 17
        config.parse_config(args)
    server.start(preload=[], stop=True)
    db = config["db_name"]
    db = db[0] if isinstance(db, (list, tuple)) else db
    registry = Registry(db)
    cr = registry.cursor()
    uid = api.SUPERUSER_ID
    env = api.Environment(cr, uid, api.Environment(cr, uid, {})["res.users"].context_get())
    cr.rollback()
    return odoo, env, db


odoo, env, _db = _forgia_odoo()
self = env.user
print(f"Odoo shell: env -> {_db}  |  env.cr.commit()")
'''

# Terminal command: updates modules of the branch database with the code as it is now, in a new process
# (the running Odoo keeps the old Python code until "Restart Odoo" in the console).
ODOO_UPDATE = r'''#!/usr/bin/python3
import json
import os
import sys
if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
    print("odoo-update <module[,module...]>")
    sys.exit(2)
args = ["odoo", *json.loads(os.environ.get("FORGIA_ODOO_ARGS") or "[]"), "-u", sys.argv[1], "--stop-after-init", "--no-http"]
for opt, var in (("--db_host", "HOST"), ("--db_user", "USER"), ("--db_password", "PASSWORD")):
    if os.environ.get(var):
        args.append(f"{opt}={os.environ[var]}")
os.execvp("odoo", args)
'''

KERNEL = {
    "argv": ["/opt/forgia/kernel/bin/python", "-m", "ipykernel_launcher", "-f", "{connection_file}",
             "--IPKernelApp.exec_files=/opt/forgia/odoo_env.py"],
    "display_name": "Odoo shell",
    "language": "python",
    "env": {"PYTHONUNBUFFERED": "1"},
}


def dockerfile(base: str) -> str:
    return (f"FROM {base}\nUSER root\nCOPY install-ide.sh kernel.json odoo_env.py odoo-update /tmp/forgia-ide/\n"
            "RUN sh /tmp/forgia-ide/install-ide.sh\nUSER odoo\n")


def image_files(base: str) -> dict[str, bytes]:
    return {"Dockerfile": dockerfile(base).encode(), "install-ide.sh": INSTALL_SCRIPT.encode(),
            "kernel.json": json.dumps(KERNEL, indent=1).encode(), "odoo_env.py": ODOO_ENV.encode(),
            "odoo-update": ODOO_UPDATE.encode()}


def image_tag(base: str, base_id: str) -> str:
    recipe = (base.encode() + base_id.encode() + INSTALL_SCRIPT.encode() + ODOO_ENV.encode() + ODOO_UPDATE.encode()
              + json.dumps(KERNEL).encode())
    return "forgia-ide:" + hashlib.sha1(recipe).hexdigest()[:12]


def container(p, b) -> str:
    return names.container(p.name, b.name) + "-ide"


def token(cname: str) -> str:
    """JupyterLab's own token: only Traefik adds it, after Forgia's check."""
    return hmac.new(settings.api_token.encode(), f"ide-token:{cname}".encode(), hashlib.sha256).hexdigest()


def root_dir(p) -> str:
    return "/mnt/repo" if p.addons_subdir else "/mnt/extra-addons"


def volumes(p, b) -> dict:
    v = odoo.volumes(p, b)
    for spec in v.values():
        if spec["bind"] == "/mnt/extra-addons":
            spec["mode"] = "rw"
    if p.addons_subdir:
        v[str(names.src_dir(p.name, b.name))] = {"bind": "/mnt/repo", "mode": "rw"}
    return v


def command(p, b) -> list[str]:
    return ["/opt/forgia/jupyter/bin/jupyter", "lab", "--ip=0.0.0.0", f"--port={PORT}", "--no-browser",
            f"--ServerApp.base_url={PREFIX}", f"--ServerApp.root_dir={root_dir(p)}",
            "--ServerApp.allow_remote_access=True", "--ServerApp.trust_xheaders=True",
            f"--ServerApp.shutdown_no_activity_timeout={IDLE}",
            f"--MappingKernelManager.cull_idle_timeout={IDLE}", "--MappingKernelManager.cull_interval=300",
            f"--TerminalManager.cull_inactive_timeout={IDLE}", "--TerminalManager.cull_interval=300",
            "--KernelSpecManager.allowed_kernelspecs=odoo", "--MappingKernelManager.default_kernel_name=odoo",
            "--LabApp.news_url=", "--LabApp.check_for_updates_class=jupyterlab.NeverCheckForUpdate"]


def env(p, b, cname: str) -> dict:
    return {**odoo.env(), "HOME": "/var/lib/odoo", "JUPYTER_TOKEN": token(cname), "SHELL": "/bin/bash",
            "FORGIA_ODOO_ARGS": json.dumps(odoo.base_args(p, b))}


def labels(p, b) -> dict:
    n = container(p, b)
    host = names.hostname(p.name, b.name, b.stage)
    lab = {"traefik.enable": "true", "traefik.docker.network": settings.network,
           "forgia.project": p.name, "forgia.branch": b.name, "forgia.stage": b.stage, "forgia.ide": "1",
           f"traefik.http.routers.{n}.rule": f"Host(`{host}`) && PathPrefix(`{PREFIX}`)",
           f"traefik.http.routers.{n}.priority": "20000",
           f"traefik.http.routers.{n}.entrypoints": "websecure" if settings.cert_resolver else "web",
           f"traefik.http.routers.{n}.service": n,
           f"traefik.http.routers.{n}.middlewares": f"{n}-auth",
           f"traefik.http.middlewares.{n}-auth.forwardauth.address": "http://forgia-api:8000/api/ide/check",
           f"traefik.http.middlewares.{n}-auth.forwardauth.authResponseHeaders": "Authorization",
           f"traefik.http.services.{n}.loadbalancer.server.port": str(PORT)}
    if settings.cert_resolver == "self":
        lab[f"traefik.http.routers.{n}.tls"] = "true"
    elif settings.cert_resolver:
        lab[f"traefik.http.routers.{n}.tls.certresolver"] = settings.cert_resolver
    return lab


# ---------- preparation (image + container), in the background ----------
_jobs: dict[int, dict] = {}       # branch id -> {"state": "preparing"|"error", "error": str, "step": str}


async def _prepare(p, b) -> None:
    rt, T = get_runtime(), asyncio.to_thread
    job = _jobs[b.id]
    lines: list[str] = []
    try:
        # the image the branch's Odoo runs (with the libraries of requirements.txt), else the official one
        base = await T(rt.image_of, names.container(p.name, b.name)) or odoo.image(p)
        tag = image_tag(base, await T(rt.image_id, base))
        if not await T(rt.image_exists, tag):
            job["step"] = "image"
            await T(rt.build_image, tag, image_files(base), lambda line: lines.append(line[-300:]))
        job["step"] = "start"
        own = await T(rt.odoo_uid, base)
        src = names.src_dir(p.name, b.name)
        script = f"chown -R {own} /src && chown {own} /fs"
        vols = {str(src): {"bind": "/src", "mode": "rw"}, names.volume(p.name, b.name): {"bind": "/fs", "mode": "rw"}}
        rc = await T(rt.run_task, container(p, b) + "-own", settings.helper_image, ["sh", "-c", script], {}, vols,
                     lines.append)
        if rc != 0:
            raise RuntimeError("file permissions not fixed")
        cname = container(p, b)
        await T(rt.start_service, cname, tag, command(p, b), env(p, b, cname), volumes(p, b), labels(p, b),
                user=own, mem_limit=MEM, restart="no")
        _jobs.pop(b.id, None)
    except Exception as e:  # noqa: BLE001
        # the message for the console (translated there) and the last technical line, as it is
        job.update(state="error", error=(str(e) or type(e).__name__)[:300], detail=(lines[-1] if lines else "")[:300])


def _sweep_tickets(now: float) -> None:
    for t in [t for t, v in _tickets.items() if v[3] < now]:
        _tickets.pop(t, None)


_tickets: dict[str, tuple[str, int, str, float]] = {}   # ticket -> (username, branch id, host, expiry)


def issue_ticket(username: str, bid: int, host: str) -> str:
    import secrets
    now = time.time()
    _sweep_tickets(now)
    t = secrets.token_urlsafe(32)
    _tickets[t] = (username, bid, host.lower(), now + TICKET_TTL)
    return t


def spend_ticket(t: str, host: str) -> tuple[str, int] | None:
    entry = _tickets.pop(t or "", None)
    if entry is None:
        return None
    username, bid, want, exp = entry
    if exp < time.time() or host.lower() != want:
        return None
    return username, bid


def _sign(payload: str) -> str:
    return hmac.new(settings.api_token.encode(), f"ide:{payload}".encode(), hashlib.sha256).hexdigest()


def make_cookie(username: str, bid: int, now: float | None = None) -> str:
    exp = int((now or time.time()) + COOKIE_TTL)
    payload = f"{bid}.{exp}.{username}"
    return f"{payload}.{_sign(payload)}"


def read_cookie(value: str | None) -> tuple[str, int] | None:
    try:
        payload, sig = (value or "").rsplit(".", 1)
        bid, exp, username = payload.split(".", 2)
        if int(exp) < time.time() or not hmac.compare_digest(sig, _sign(payload)):
            return None
        return username, int(bid)
    except ValueError:
        return None


def _actor(s: Session, username: str) -> Actor | None:
    if username == "token":
        return Actor("token", "admin", None)
    u = s.query(User).filter(User.username == username).one_or_none()
    return Actor(u.username, u.role, u.id) if u and u.active else None


def allowed(username: str, bid: int, host: str) -> str | None:
    """JupyterLab's container when the user may still use this branch's editor on this host, else None."""
    with SessionLocal() as s:
        b = s.get(Branch, bid)
        actor = _actor(s, username)
        if b is None or actor is None or b.stage not in STAGES:
            return None
        p = b.project
        if host.lower() != names.hostname(p.name, b.name, b.stage) or not stage_allowed(project_role(actor, p.id), b.stage):
            return None
        return container(p, b)


async def listening(cname: str) -> bool:
    """Whether JupyterLab answers inside the container (its /api needs no token)."""
    if settings.runtime == "fake":
        return True
    import httpx
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get(f"http://{cname}:{PORT}{PREFIX}api")
        return r.status_code == 200
    except httpx.HTTPError:
        return False


@router.post("/branches/{bid}/ide")
async def open_ide(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """Starts the branch's editor (building its image the first time) and, once it runs, gives a link that
    signs the browser in. The console calls it again every few seconds while the answer is "preparing"."""
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    p = b.project
    need(actor, p, b.stage)
    if b.stage not in STAGES:
        raise HTTPException(409, "l'editor online è disponibile solo per i branch di sviluppo e di staging")
    if not names.src_dir(p.name, b.name).is_dir():
        raise HTTPException(409, "il branch non ha ancora una build: costruiscilo prima di aprire l'editor")
    job = _jobs.get(bid)
    if job and job["state"] == "preparing":
        return {"state": "preparing", "step": job.get("step", "")}
    if job and job["state"] == "error":
        _jobs.pop(bid, None)
        return {"state": "error", "error": job["error"], "detail": job.get("detail", "")}
    rt = get_runtime()
    if rt.status(container(p, b)) != "running":
        from .builder import busy, snapshot
        if busy(bid):
            raise HTTPException(409, "c'è una build in corso su questo branch: riprova quando è finita")
        ps, bs = snapshot(p), snapshot(b)
        odoo.apply_branch(ps, bs)
        _jobs[bid] = {"state": "preparing", "step": "image"}
        asyncio.get_running_loop().create_task(_prepare(ps, bs))
        audit(actor, "branch.ide.start", f"{p.name}/{b.name}")
        return {"state": "preparing", "step": "image"}
    if not await listening(container(p, b)):
        # the container runs but JupyterLab is still starting: Traefik would answer Bad Gateway
        return {"state": "preparing", "step": "start"}
    base = names.url(p.name, b.name, b.stage)
    host = urlsplit(base).hostname or ""
    ticket = issue_ticket(actor.username, bid, host)
    audit(actor, "branch.ide", f"{p.name}/{b.name}")
    return {"state": "ready", "url": f"{base}{PREFIX}lab?forgia_t={ticket}", "expires_in": TICKET_TTL}


@router.delete("/branches/{bid}/ide")
async def close_ide(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    need(actor, b.project, b.stage)
    await asyncio.to_thread(get_runtime().remove, container(b.project, b))
    audit(actor, "branch.ide.stop", f"{b.project.name}/{b.name}")
    return {"state": "absent"}


@router.get("/branches/{bid}/ide")
def ide_status(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    need(actor, b.project, b.stage)
    job = _jobs.get(bid)
    if job:
        return {"state": job["state"], "step": job.get("step", ""), "error": job.get("error", "")}
    running = get_runtime().status(container(b.project, b)) == "running"
    return {"state": "running" if running else "absent"}


@router.post("/branches/{bid}/restart")
async def restart_odoo(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """Restart the branch's Odoo as it is: it reads the Python code again (after changes in the editor)."""
    from .builder import busy
    b = s.get(Branch, bid)
    if b is None:
        raise HTTPException(404, "branch non trovato")
    p = b.project
    need(actor, p, b.stage)
    if busy(bid):
        raise HTTPException(409, "c'è una build in corso su questo branch: riprova quando è finita")
    if not await asyncio.to_thread(get_runtime().restart, names.container(p.name, b.name)):
        raise HTTPException(409, "l'istanza Odoo non c'è: ricostruisci il branch")
    audit(actor, "branch.restart", f"{p.name}/{b.name}")
    return {"ok": True}


DENIED = ("Editor non disponibile: aprilo dalla console di Forgia (pulsante Editor del branch).\n"
          "Editor not available: open it from the Forgia console (the branch's Editor button).\n"
          "Editor no disponible: ábrelo desde la consola de Forgia (botón Editor del branch).\n"
          "Éditeur indisponible : ouvrez-le depuis la console Forgia (bouton Éditeur de la branche).")

_checked: dict[str, tuple[float, str]] = {}   # cookie -> (until, container)


@public.get("/api/ide/check", include_in_schema=False)
def check(request: Request):
    """Called by Traefik (forwardAuth) before every request to /__forgia/ide/ on a branch host."""
    h = request.headers
    host = (h.get("x-forwarded-host") or h.get("host") or "").split(",")[0].strip()
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    uri = h.get("x-forwarded-uri") or "/"
    nocache = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    t = next((v for k, v in query if k == "forgia_t"), None)
    if t is not None:
        got = spend_ticket(t, host)
        if got is None or allowed(*got, host) is None:
            return PlainTextResponse(DENIED, status_code=403, headers=nocache)
        rest = urlencode([(k, v) for k, v in query if k != "forgia_t"])
        path = parts.path if parts.path.startswith(PREFIX) else PREFIX + "lab"
        https = h.get("x-forwarded-proto", request.url.scheme) == "https"
        # absolute: Traefik would resolve a relative Location against forgia-api's own address
        port = (h.get("x-forwarded-port") or "").strip()
        port = "" if not port or port == ("443" if https else "80") else ":" + port
        origin = f"{'https' if https else 'http'}://{host}{port}"
        resp = RedirectResponse(origin + path + ("?" + rest if rest else ""), status_code=303, headers=nocache)
        resp.set_cookie(COOKIE, make_cookie(*got), max_age=COOKIE_TTL, path=PREFIX, httponly=True,
                        secure=https, samesite="lax")
        return resp
    value = request.cookies.get(COOKIE)
    now = time.time()
    key = f"{host}|{value or ''}"
    hit = _checked.get(key)
    if hit and hit[0] > now:
        cname = hit[1]
    else:
        got = read_cookie(value)
        cname = allowed(*got, host) if got else None
        if cname is None:
            _checked.pop(key, None)
            return PlainTextResponse(DENIED, status_code=401, headers=nocache)
        if len(_checked) > 1000:
            _checked.clear()
        _checked[key] = (now + CHECK_CACHE, cname)
    return PlainTextResponse("ok", headers={"Authorization": f"token {token(cname)}"})


async def close_for_build(p, b, log) -> None:
    """A build replaces the code and the database the editor works on: it closes the editor first."""
    rt = get_runtime()
    n = names.container(p.name, b.name) + "-ide"
    if await asyncio.to_thread(rt.status, n) == "running":
        log("Online editor closed for the build: reopen it from the console when the build is finished")
    await asyncio.to_thread(rt.remove, n)
