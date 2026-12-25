# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Automatic updates of Odoo, one schedule per Odoo version.

What an update does, in this order:
  1. Enterprise modules: the latest release of github.com/odoo/enterprise (see enterprise.py)
  2. Community: `docker pull odoo:<version>`, the official image with Odoo itself
  3. only if 1 or 2 brought something new: rebuild the development branches, or development and
     staging, of the projects on that version. Production is NEVER rebuilt automatically: running
     instances keep what they have until someone presses Rebuild (after trying it in staging).

The job shares enterprise.JOB with the manual Enterprise download, so only one runs at a time."""
import asyncio
import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from . import builder, changelog, enterprise, notify, odoo
from .config import settings
from .db import SessionLocal
from .models import Project, UpdatePlan, utcnow
from .runtime import get_runtime

log = logging.getLogger("forgia.updates")
FREQUENCIES = ("off", "daily", "weekly")
REBUILD = {"none": (), "dev": ("dev",), "staging": ("dev", "staging")}
TICK = 120  # seconds between two checks of the schedules


def _vkey(v: str) -> list[int]:
    return [int(n) if n.isdigit() else 0 for n in v.split(".")]


def slot(plan, now_local: datetime) -> datetime:
    """The most recent scheduled moment (server local time) at or before now."""
    at = now_local.replace(hour=plan.hour, minute=0, second=0, microsecond=0)
    if plan.frequency == "weekly":
        at -= timedelta(days=(now_local.weekday() - plan.weekday) % 7)
        if at > now_local:
            at -= timedelta(days=7)
    elif at > now_local:
        at -= timedelta(days=1)
    return at


def due(plan, now_local: datetime, now_utc: datetime) -> bool:
    """A scheduled run is due when its last slot came after the last run and after the schedule
    was saved (turning it on at 15:00 with hour 4 waits for tomorrow at 4, it does not run now).
    A slot missed while the server was off is caught up at the next check."""
    if plan.frequency not in ("daily", "weekly"):
        return False
    at_utc = now_utc - (now_local - slot(plan, now_local))
    since = max(x for x in (plan.last_scheduled_at, plan.armed_at, datetime.min) if x is not None)
    return at_utc > since


def _versions(s) -> dict[str, dict]:
    """Every Odoo version Forgia knows: in use by a project, downloaded, or with a saved schedule."""
    out: dict[str, dict] = {}
    for p in s.scalars(select(Project)).all():
        v = out.setdefault(p.odoo_version, {"projects": [], "enterprise_projects": []})
        v["projects"].append(p.name)
        if p.edition == "enterprise":
            v["enterprise_projects"].append(p.name)
        for b in p.branches:  # development branches on another version (like Odoo.sh)
            bv = odoo.branch_version(p, b)
            if bv != p.odoo_version:
                v = out.setdefault(bv, {"projects": [], "enterprise_projects": []})
                v["projects"].append(f"{p.name}/{b.name}")
                if p.edition == "enterprise":
                    v["enterprise_projects"].append(f"{p.name}/{b.name}")
    for plan in s.scalars(select(UpdatePlan)).all():
        out.setdefault(plan.version, {"projects": [], "enterprise_projects": []})
    return out


DEFAULT = {"frequency": "off", "weekday": 6, "hour": 4, "enterprise": True, "community": False, "rebuild": "none",
           "changelog": True, "last_run_at": None, "last_trigger": "", "last_status": "", "last_message": "", "last_enterprise": "",
           "last_community": "", "last_rebuilt": 0, "last_log": ""}
_task: asyncio.Task | None = None


def _plan_out(plan: UpdatePlan | None, version: str) -> dict:
    if plan is None:
        return dict(DEFAULT)
    return {k: getattr(plan, k) for k in ("frequency", "weekday", "hour", "enterprise", "community", "rebuild", "changelog",
                                         "last_run_at", "last_trigger", "last_status", "last_message",
                                         "last_enterprise", "last_community", "last_rebuilt", "last_log")}


def overview() -> dict:
    ent = {r["version"]: r for r in enterprise.releases()} if enterprise.root() else {}
    now = datetime.now()
    with SessionLocal() as s:
        versions = _versions(s)
        for v in ent:
            versions.setdefault(v, {"projects": [], "enterprise_projects": []})
        rows = []
        for v in sorted(versions, key=_vkey):
            plan = s.get(UpdatePlan, v)
            row = {"version": v, **versions[v], "enterprise_release": ent.get(v),
                   "image": f"{settings.odoo_image}:{v}", **_plan_out(plan, v),
                   "changes": {src: {k: rep.get(k) for k in ("counts", "total", "truncated", "since", "until", "at")}
                               for src, rep in ((plan.last_changes or {}) if plan else {}).items() if rep}}
            if plan and plan.frequency != "off":
                nxt = slot(plan, now) + (timedelta(days=7) if plan.frequency == "weekly" else timedelta(days=1))
                row["next_run"] = nxt.isoformat(timespec="minutes")
            rows.append(row)
    return {"enterprise_enabled": enterprise.root() is not None,
            "server_time": now.isoformat(timespec="minutes"), "server_tz": time.strftime("%Z") or "UTC",
            "versions": rows, "job": dict(enterprise.JOB)}


def save_plan(version: str, data: dict) -> dict:
    with SessionLocal() as s:
        plan = s.get(UpdatePlan, version)
        if plan is None:
            plan = UpdatePlan(version=version, **{k: DEFAULT[k] for k in ("frequency", "weekday", "hour")})
            s.add(plan)
            s.flush()
        before = (plan.frequency, plan.weekday, plan.hour)
        for k, v in data.items():
            setattr(plan, k, v)
        if (plan.frequency, plan.weekday, plan.hour) != before:
            plan.armed_at = utcnow()
        s.commit()
        return _plan_out(plan, version)


def _summary_line(rep: dict) -> str:
    c = rep["counts"]
    return (f"Novita' {rep['source']}: {rep['total']} commit - {c['security']} sicurezza, {c['fix']} correzioni "
            f"({c['important']} importanti), {c['improvement']} migliorie, {c['other']} altro")


def _any_token(version: str) -> str | None:
    """A GitHub token for the public odoo/odoo API (higher rate limit): any project's will do."""
    with SessionLocal() as s:
        ps = s.scalars(select(Project).where(Project.git_token.is_not(None))).all()
    ps.sort(key=lambda p: p.odoo_version != version)
    return next((p.git_token for p in ps if p.git_token), None)


def changes(version: str) -> dict:
    with SessionLocal() as s:
        plan = s.get(UpdatePlan, version)
        return dict(plan.last_changes or {}) if plan else {}


def _rebuild(version: str, stages: tuple, enterprise_only: bool, say) -> int:
    n = 0
    with SessionLocal() as s:
        for p in s.scalars(select(Project)).all():
            if enterprise_only and p.edition != "enterprise":
                continue
            for b in p.branches:
                if b.stage not in stages or odoo.branch_version(p, b) != version:
                    continue
                if odoo.pin_active(b):
                    say(f"{p.name}/{b.name}: revisione di Odoo bloccata, non lo ricostruisco")
                    continue
                if not b.auto_build:
                    say(f"{p.name}/{b.name}: build automatica disattivata, non lo ricostruisco")
                    continue
                builder.queue_build(s, b, "update", message=f"aggiornamento di Odoo {version}", author="Forgia")
                say(f"{p.name}/{b.name}: ricostruzione avviata")
                n += 1
    return n


async def _run(version: str, trigger: str, say) -> None:
    with SessionLocal() as s:
        plan = s.get(UpdatePlan, version)
        cfg = _plan_out(plan, version)
        info = _versions(s).get(version, {"projects": [], "enterprise_projects": []})
    ent_state = com_state = ""
    changes: dict = {}
    message = ""
    ent_wanted = cfg["enterprise"] and enterprise.root() is not None and (
        info["enterprise_projects"] or (enterprise.root() / version / "web_enterprise").is_dir())
    if ent_wanted:
        say(f"== Moduli Enterprise {version} ==")
        res: dict = {"changelog": cfg["changelog"]}
        rc = await asyncio.to_thread(enterprise._download, version, say, res)
        if res.get("changes"):
            changes["enterprise"] = res["changes"]
            say(_summary_line(res["changes"]))
        ent_state = "failed" if rc else ("updated" if res.get("changed") else "unchanged")
        if rc:
            message = "download dei moduli Enterprise non riuscito"
    if cfg["community"]:
        ref = f"{settings.odoo_image}:{version}"
        say(f"== Immagine Odoo Community {ref} ==")
        rt = get_runtime()
        try:
            old_rel = await asyncio.to_thread(rt.image_release, ref)
            old, new = await asyncio.to_thread(rt.pull_image, ref)
            if old == new:
                com_state = "unchanged"
                say("Gia' aggiornata: Docker Hub non ha un'immagine piu' recente")
            else:
                com_state = "updated"
                say(f"Nuova immagine {new[7:19]}" + (f" (prima {old[7:19]})" if old else ""))
                say("Quella precedente resta finche' qualche istanza la usa, poi compare in Pulizia")
                if cfg["changelog"]:
                    new_rel = await asyncio.to_thread(rt.image_release, ref)
                    try:
                        rep = await asyncio.to_thread(changelog.community, version, old_rel, new_rel, _any_token(version))
                        if rep:
                            changes["community"] = rep
                            say(_summary_line(rep))
                        else:
                            say("Novita' di Odoo Community non disponibili: data dell'immagine precedente sconosciuta")
                    except Exception as e:  # noqa: BLE001 - the update itself went fine
                        say(f"Elenco delle novita' di Odoo Community non disponibile ({str(e)[:200]})")
        except Exception as e:  # noqa: BLE001
            com_state = "failed"
            say(f"ERRORE: {e}")
            message = message or "download dell'immagine di Odoo non riuscito"
    if not ent_state and not com_state:
        say("Niente da aggiornare per questa versione: scegli Enterprise e/o Community")
    rebuilt = 0
    changed = "updated" in (ent_state, com_state)
    stages = REBUILD.get(cfg["rebuild"], ())
    if changed and stages:
        say("== Ricostruzione ==")
        rebuilt = _rebuild(version, stages, com_state != "updated", say)  # in the loop: builds are tasks
    if changed:
        say("La produzione non viene ricostruita in automatico: premi Ricostruisci quando hai provato "
            "l'aggiornamento" + (" in staging" if "staging" in stages else ""))
    status = "failed" if "failed" in (ent_state, com_state) else ("updated" if changed else "unchanged")
    with SessionLocal() as s:
        plan = s.get(UpdatePlan, version)
        if plan is None:
            plan = UpdatePlan(version=version)
            s.add(plan)
        plan.last_run_at = utcnow()
        if trigger == "scheduled":
            plan.last_scheduled_at = plan.last_run_at
        plan.last_trigger = trigger
        plan.last_status, plan.last_enterprise, plan.last_community = status, ent_state, com_state
        plan.last_rebuilt, plan.last_message = rebuilt, message
        plan.last_log = "\n".join(enterprise.JOB.get("lines", []))[-20000:]
        if changes:  # the last report with something new stays visible after runs with nothing new
            at = utcnow().isoformat(timespec="minutes")
            plan.last_changes = {k: {**v, "at": at} for k, v in changes.items()}
        s.commit()
    enterprise.JOB["rc"] = 1 if status == "failed" else 0
    if status == "failed":
        await notify.send("update", key=version, version=version,
                          reason=message or notify.last_error(enterprise.JOB.get("lines", [])))


async def start(version: str, trigger: str = "manual") -> dict:
    job = enterprise.JOB
    if job.get("running"):
        raise RuntimeError(f"e' gia' in corso l'aggiornamento di Odoo {job['version']}")
    job.clear()
    job.update(version=version, running=True, lines=[], rc=None, started=time.time(), kind="update",
               trigger=trigger)

    def say(line: str) -> None:
        job["lines"].append(f"{datetime.now():%H:%M:%S} {line}")

    async def go():
        try:
            await _run(version, trigger, say)
        except Exception as e:  # noqa: BLE001
            log.exception("Odoo %s update failed", version)
            say(f"ERRORE: {e}")
            job["rc"] = 1
            await notify.send("update", key=version, version=version, reason=str(e)[:300])
        finally:
            job["running"] = False
    global _task
    _task = asyncio.get_running_loop().create_task(go())
    return dict(job)


async def scheduled_updates() -> None:
    now_local, now_utc = datetime.now(), utcnow()
    with SessionLocal() as s:
        todo = [p.version for p in s.scalars(select(UpdatePlan)).all() if due(p, now_local, now_utc)]
    for v in sorted(todo, key=_vkey):
        if enterprise.JOB.get("running"):
            return  # one at a time: the others at the next check
        await start(v, "scheduled")
        if _task:
            await asyncio.shield(_task)


async def scheduler() -> None:
    while True:
        try:
            await scheduled_updates()
        except Exception:
            log.exception("update scheduler error")
        await asyncio.sleep(TICK)
