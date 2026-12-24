# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import OperationalError

from . import accounts, api, assistant, backups, builder, connect, dbadmin, ide, mailcatcher, metrics, names, notify, register, sshgate, standby, system, tls, updates, watchdog, webhooks
from .config import settings
from .db import SessionLocal, add_missing_columns, engine, is_locked
from .models import Base
from .runtime import get_runtime
from .tasks import spawn
from .version import VERSION

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("forgia")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.role == "standby":
        # standby server: its copy of the console's database is replaced at every sync and nothing runs
        # here until it is promoted. Only the status page and the Promote button (app/standby.py).
        log.info("server di riserva: in attesa, nessuna istanza avviata")
        yield
        return
    Base.metadata.create_all(engine)
    for col in add_missing_columns(Base):
        log.info("database: aggiunta colonna %s", col)
    # Postgres (another user) writes dumps here, so the folder must be writable by it
    bdir = names.backups_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "imports").mkdir(exist_ok=True)
    try:
        os.chmod(bdir, 0o777)
    except PermissionError:
        log.warning("impossibile rendere scrivibile %s", bdir)
    with SessionLocal() as s:  # builds cut short by a restart: failed, the newest of each branch queued again
        for bid in builder.recover_interrupted(s):
            log.info("build %s: rimessa in coda dopo il riavvio", bid)
    try:
        get_runtime().ensure_network()
    except Exception:
        log.exception("Docker non raggiungibile: controlla /var/run/docker.sock")
    sched = spawn(backups.scheduler())
    sampler = spawn(metrics.sampler())
    upd = spawn(updates.scheduler())
    wdog = spawn(watchdog.loop())  # auto-restart of branches that have it turned on
    renew = spawn(tls.renewer()) if tls.enabled() else None
    if settings.ssh_listen > 0:
        try:
            sshgate.start()
        except Exception:  # noqa: BLE001 - the console works without it
            log.exception("SSH per i collaboratori non avviato (porta %s)", settings.ssh_listen)
    if standby.revive_pending():  # this server was a standby and has just been promoted
        log.warning("riserva promossa: riavvio le istanze con i dati replicati")
        spawn(standby.revive_all())
    yield
    sshgate.stop()
    sched.cancel()
    sampler.cancel()
    upd.cancel()
    wdog.cancel()
    if renew:
        renew.cancel()


app = FastAPI(title="Forgia", version=VERSION, lifespan=lifespan,
              description="Hosting gestito per Odoo: progetti, branch, build, backup.")


@app.exception_handler(OperationalError)
async def database_busy(request: Request, e: OperationalError):
    """Forgia's database still busy after the wait: say so, instead of a bare 500."""
    if not is_locked(e):
        raise e
    log.error("database occupato: %s %s non riuscita", request.method, request.url.path)
    return JSONResponse({"detail": "il database di Forgia è occupato: riprova tra qualche secondo"}, 503)


@app.get("/api/tls/ca.crt", include_in_schema=False)
def forgia_ca():
    """Forgia's private certificate authority, public on purpose: installing it removes the warning."""
    from fastapi import HTTPException
    from fastapi.responses import Response
    pem = tls.ca_pem()
    if pem is None:
        raise HTTPException(404, "autorita' privata non attiva in questa installazione")
    return Response(pem, media_type="application/x-x509-ca-cert",
                    headers={"Content-Disposition": f'attachment; filename="forgia-ca-{settings.base_domain}.crt"'})


app.include_router(accounts.router)
app.include_router(api.router)
app.include_router(system.router)
app.include_router(notify.router)
app.include_router(register.router)
app.include_router(assistant.router)
app.include_router(assistant.admin)
app.include_router(api.ws_router)
app.include_router(webhooks.router)
app.include_router(dbadmin.router)
app.include_router(mailcatcher.router)
app.include_router(standby.router)
app.include_router(standby.public)
app.include_router(connect.router)
app.include_router(connect.public)
app.include_router(ide.router)
app.include_router(ide.public)
app.include_router(sshgate.router)


@app.get("/api/health", tags=["system"])
def health():
    return {"ok": True, "runtime": settings.runtime, "role": settings.role}


_web = Path(__file__).resolve().parent.parent / "web"
if _web.is_dir():
    app.mount("/", StaticFiles(directory=_web, html=True), name="web")