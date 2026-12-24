# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
import asyncio
import logging
import re
import secrets
import shutil
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from . import backups, builder, bus, names
from .auth import (Actor, audit, current_actor, need, project_role, require_admin, require_token, stage_allowed,
                   visible_projects, ws_authorized)
from .config import settings
from .db import SessionLocal, get_session
from .models import Backup, Branch, Build, Project, ProjectMember, User, utcnow
from .runtime import get_runtime
from .schemas import (BackupCreate, BackupOut, BranchCreate, BranchOut, BranchRename, BranchUpdate, BuildDetail,
                      BuildOut, OffsiteIn, ProjectCreate, ProjectOut, ProjectUpdate, RestoreIn,
                      UpgradeIn, UpgradeProdIn)
from .tasks import spawn

router = APIRouter(prefix="/api", dependencies=[Depends(require_token)])
ws_router = APIRouter(prefix="/api/ws")
log = logging.getLogger("forgia")


# ---------- helpers ----------
def _get(s: Session, model, id_: int):
    obj = s.get(model, id_)
    if obj is None:
        raise HTTPException(404, f"{model.__name__} {id_} non trovato")
    return obj


def branch_out(b: Branch) -> BranchOut:
    out = BranchOut.model_validate(b)
    out.url = names.url(b.project.name, b.name, b.stage)
    out.container = names.container(b.project.name, b.name)   # also the SSH user (app/sshgate.py)
    out.container_status = get_runtime().status(out.container)
    out.public = bool(b.public_token) and b.stage != "prod"
    # not b.builds: the console asks every few seconds, and that would read the whole history with its logs
    s = object_session(b)
    last = s.scalar(select(Build).where(Build.branch_id == b.id).order_by(Build.id.desc()).limit(1))
    upgrades = s.execute(select(Build.id, Build.trigger, Build.status).where(
        Build.branch_id == b.id, Build.trigger.in_(("upgrade", "upgrade-prod"))).order_by(Build.id.desc())).all()
    out.last_build = BuildOut.model_validate(last) if last else None
    from . import odoo
    out.effective_version = odoo.branch_version(b.project, b)
    if odoo.pin_active(b):
        out.pinned_until = odoo.pin_until(b)
        out.pin_label = b.pin_image + (f" · Enterprise {b.pin_enterprise}" if b.pin_enterprise else "")
    from . import upgrade
    out.upgrade_report = next((x.id for x in upgrades if upgrade.report_path(b.project.name, x.id)), None)
    tried = next((x for x in upgrades if x.trigger == "upgrade"), None)
    out.upgrade_ready = bool(b.stage == "dev" and b.upgraded_db and tried and last
                             and tried.status in ("success", "warning") and last.status in ("success", "warning")
                             and out.effective_version != b.project.odoo_version)
    return out


def project_out(p: Project, actor: Actor | None = None, role: str | None = "admin") -> ProjectOut:
    out = ProjectOut.model_validate(p, from_attributes=True)
    if actor is not None and role is None:
        role = project_role(actor, p.id)
    out.my_role = role or ""
    if role != "admin":  # project settings are for the project's Admins (as on Odoo.sh)
        out.webhook_secret = ""
    out.offsite = backups.offsite_public(p.offsite)
    out.backup_frequency = p.backup_frequency or "daily"
    out.backup_hour = 3 if p.backup_hour is None else p.backup_hour
    out.backup_keep_days = p.backup_keep_days or 14
    out.backup_staging = bool(p.backup_staging)
    out.branches = [branch_out(b) for b in p.branches]
    return out


async def destroy_branch(project: str, branch: str) -> list[str]:
    """Remove container, database, files and sources of a branch. Every step is tried even if
    an earlier one fails, so nothing is left behind by a single error. Returns the errors."""
    rt = get_runtime()
    cname = names.container(project, branch)
    steps = [(f"container {n}", rt.remove, n) for n in (cname, cname + "-task", cname + "-fs", cname + "-ide", cname + "-ide-own")]
    steps += [(f"database {names.db_name(project, branch)}", rt.drop_db, names.db_name(project, branch)),
              (f"file {names.volume(project, branch)}", rt.remove_volume, names.volume(project, branch)),
              ("sorgenti", shutil.rmtree, names.src_dir(project, branch))]
    errors = []
    for what, fn, arg in steps:
        try:
            await asyncio.to_thread(fn, arg)
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            errors.append(f"{what}: {str(e)[:200]}")
    if errors:
        log.warning("eliminazione di %s/%s incompleta: %s", project, branch, "; ".join(errors))
    return errors


SECOND_PASS_S = 60  # a thread of an interrupted build may still be finishing its last step


# ---------- projects ----------
@router.get("/projects", response_model=list[ProjectOut])
def list_projects(actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """Admins see every project; a collaborator only the projects they are on."""
    mine = visible_projects(actor)
    return [project_out(p, actor, "admin" if mine is None else mine[p.id])
            for p in s.scalars(select(Project).order_by(Project.name)) if mine is None or p.id in mine]


@router.post("/projects", response_model=ProjectOut, status_code=201)
async def create_project(data: ProjectCreate, actor: Actor = Depends(require_admin),
                         s: Session = Depends(get_session)):
    if s.scalar(select(Project).where(Project.name == data.name)):
        raise HTTPException(409, "nome già in uso")
    made = None
    if data.create_repo:
        # the repository is created on GitHub first: if that fails, nothing is saved
        if not data.repo or not data.git_token:
            raise HTTPException(400, "per creare il repository servono il nome owner/nome e un token GitHub")
        from . import github
        try:
            made = await github.create_repo(data.git_token, data.repo, data.repo_private, data.production_branch,
                                            f"Odoo {data.odoo_version} · Forgia")
        except github.RepoError as e:
            raise HTTPException(e.status, e.message) from None
    p = Project(**data.model_dump(exclude={"production_branch", "create_repo", "repo_private"}),
                webhook_secret=secrets.token_urlsafe(24))
    b = Branch(name=data.production_branch, stage="prod")
    p.branches.append(b)
    s.add(p)
    s.commit()
    if made is not None:
        from . import github
        try:   # the push webhook, as "Fix" does in the GitHub tab; the project works without it
            code, _ = await github.fix(p, None)
        except Exception:  # noqa: BLE001
            code = 0
        audit(actor, "project.repo_create", p.name, f"{p.repo} ({'privato' if made['private'] else 'pubblico'}), "
              f"webhook {'ok' if code in (200, 201) else 'non creato'}")
    builder.queue_build(s, b, "create", message="creazione istanza")
    s.refresh(p)
    audit(actor, "project.create", p.name, f"Odoo {p.odoo_version} {p.edition}")
    return project_out(p)


@router.get("/projects/{pid}", response_model=ProjectOut)
def get_project(pid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    p = _get(s, Project, pid)
    return project_out(p, actor, need(actor, p))


@router.patch("/projects/{pid}", response_model=ProjectOut)
def update_project(pid: int, data: ProjectUpdate, actor: Actor = Depends(current_actor),
                   s: Session = Depends(get_session)):
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    fields = data.model_dump(exclude_unset=True)
    off = fields.pop("offsite", None)
    for k, v in fields.items():
        setattr(p, k, v)
    if off is not None:
        p.offsite = backups.merge_destinations(p.offsite, off if isinstance(off, list) else [off])
    s.commit()
    audit(actor, "project.update", p.name, ", ".join(sorted(k for k in fields if k != "git_token")
                                                     + (["git_token"] if "git_token" in fields else [])
                                                     + (["offsite"] if off is not None else [])))
    return project_out(p, actor, "admin")


@router.post("/projects/{pid}/offsite/test")
async def test_offsite(pid: int, data: OffsiteIn | None = None, actor: Actor = Depends(current_actor),
                       s: Session = Depends(get_session)):
    """Try one off-site destination (the one being edited, even if not saved: an empty secret uses
    the stored one with the same id), or, without a body, every stored destination."""
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    if data is not None:
        cfgs = backups.merge_destinations(p.offsite, [data.model_dump()])
        if not cfgs:
            return {"ok": False, "message": "nessuna destinazione configurata", "results": []}
    else:
        cfgs = backups.destinations(p.offsite)
        if not cfgs:
            return {"ok": False, "message": "nessuna destinazione configurata", "results": []}
    results = []
    for cfg in cfgs:
        ok, msg = await backups.test_offsite(cfg)
        results.append({"id": cfg["id"], "name": backups.dest_label(cfg), "ok": ok, "message": msg})
    first = results[0]
    if len(results) == 1:
        return {"ok": first["ok"], "message": first["message"], "results": results}
    bad = [r for r in results if not r["ok"]]
    return {"ok": not bad, "message": "Connessione riuscita" if not bad else "; ".join(
        f"{r['name']}: {r['message']}" for r in bad), "results": results}


@router.delete("/projects/{pid}", status_code=204)
async def delete_project(pid: int, confirm: str = "", with_backups: bool = False,
                         actor: Actor = Depends(require_admin), s: Session = Depends(get_session)):
    """Delete a project with all its instances: containers, databases, files and sources.
    `confirm` must repeat the project name. With `with_backups` its backups go too."""
    p = _get(s, Project, pid)
    if confirm != p.name:
        raise HTTPException(400, "per eliminare il progetto scrivi esattamente il suo nome")
    pname, branches, branch_ids = p.name, [b.name for b in p.branches], [b.id for b in p.branches]
    await builder.stop_builds(branch_ids)
    s.expire_all()
    p = _get(s, Project, pid)
    rels = [bk.rel_path for bk in p.backups]
    s.execute(ProjectMember.__table__.delete().where(ProjectMember.project_id == p.id))
    s.delete(p)
    s.commit()
    audit(actor, "project.delete", pname, "con i backup" if with_backups else "")

    async def cleanup():
        for b in branches:
            await destroy_branch(pname, b)
        if with_backups:
            for rel in rels:
                backups.delete_files(rel)
            folder = names.backups_dir() / pname
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        await asyncio.sleep(SECOND_PASS_S)
        with SessionLocal() as s2:  # second pass, unless a new project took the same name
            if s2.scalar(select(Project).where(Project.name == pname)):
                return
        for b in branches:
            await destroy_branch(pname, b)

    spawn(cleanup())


# ---------- collaborators ----------
class MemberIn(BaseModel):
    role: str = "developer"


@router.get("/projects/{pid}/members")
def list_members(pid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """The project's collaborators, and the people who could be added (project Admins only)."""
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    rows = s.execute(select(ProjectMember, User).join(User, User.id == ProjectMember.user_id)
                     .where(ProjectMember.project_id == pid).order_by(User.username)).all()
    taken = {u.id for _, u in rows}
    others = s.scalars(select(User).where(User.active.is_(True), User.role != "admin").order_by(User.username))
    return {"members": [{"user_id": u.id, "username": u.username, "role": m.role, "active": u.active}
                        for m, u in rows],
            "candidates": [{"user_id": u.id, "username": u.username} for u in others if u.id not in taken]}


@router.put("/projects/{pid}/members/{uid}")
def set_member(pid: int, uid: int, data: MemberIn, actor: Actor = Depends(current_actor),
               s: Session = Depends(get_session)):
    """Add a collaborator or change their role in the project."""
    from .models import ROLES
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    if data.role not in ROLES:
        raise HTTPException(422, "ruolo non valido")
    u = s.get(User, uid)
    if u is None:
        raise HTTPException(404, "utente non trovato")
    if u.role == "admin":
        raise HTTPException(400, "gli Admin di Forgia vedono gia' tutti i progetti")
    if uid == actor.user_id:
        raise HTTPException(400, "non puoi cambiare il tuo ruolo nel progetto")
    m = s.scalar(select(ProjectMember).where(ProjectMember.project_id == pid, ProjectMember.user_id == uid))
    old = m.role if m else None
    if m is None:
        m = ProjectMember(project_id=pid, user_id=uid, role=data.role)
        s.add(m)
    m.role = data.role
    s.commit()
    if old != data.role:
        audit(actor, "member.set", f"{p.name}/{u.username}", data.role if old is None else f"{old} -> {data.role}")
    return {"user_id": uid, "username": u.username, "role": m.role}


@router.delete("/projects/{pid}/members/{uid}", status_code=204)
def remove_member(pid: int, uid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    m = s.scalar(select(ProjectMember).where(ProjectMember.project_id == pid, ProjectMember.user_id == uid))
    if m is None:
        raise HTTPException(404, "collaboratore non trovato")
    if uid == actor.user_id:
        raise HTTPException(400, "non puoi toglierti da solo dal progetto")
    u = s.get(User, uid)
    s.delete(m)
    s.commit()
    audit(actor, "member.remove", f"{p.name}/{u.username if u else uid}")


# ---------- branches ----------
@router.post("/projects/{pid}/branches", response_model=BranchOut, status_code=201)
async def create_branch(pid: int, data: BranchCreate, actor: Actor = Depends(current_actor),
                        s: Session = Depends(get_session)):
    p = _get(s, Project, pid)
    need(actor, p, data.stage)
    if any(b.name == data.name for b in p.branches):
        raise HTTPException(409, "branch già presente")
    b = Branch(project_id=p.id, name=data.name, stage=data.stage)
    s.add(b)
    s.commit()
    builder.queue_build(s, b, "create", message="nuovo branch")
    s.refresh(b)
    audit(actor, "branch.create", f"{p.name}/{b.name}", b.stage)
    return branch_out(b)


@router.patch("/branches/{bid}", response_model=BranchOut)
async def update_branch(bid: int, data: BranchUpdate, actor: Actor = Depends(current_actor),
                        s: Session = Depends(get_session)):
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    if data.stage:
        need(actor, b.project, data.stage)
    if data.stage and (data.stage == "prod") != (b.stage == "prod"):
        raise HTTPException(400, "la produzione non si sposta: unisci il branch con /merge")
    if data.stage and data.stage != b.stage:
        b.stage = data.stage
        # the editor's address follows the stage: it is opened again from the console
        await asyncio.to_thread(get_runtime().remove, names.container(b.project.name, b.name) + "-ide")
        b.refresh_from_prod = data.stage == "staging"
        if b.stage != "dev":  # staging follows production's Odoo
            b.odoo_version, b.pin_image, b.pin_enterprise, b.pinned_at = "", "", "", None
            b.upgraded_db, b.dev_db = False, "new"
    if data.refresh_from_prod is not None:
        b.refresh_from_prod = data.refresh_from_prod
    if data.auto_build is not None:
        b.auto_build = data.auto_build
    if data.auto_restart is not None:
        b.auto_restart = data.auto_restart    
    if data.dev_db is not None and data.dev_db != (b.dev_db or "new"):
        if b.stage != "dev":
            raise HTTPException(400, "la scelta del database vale solo per i branch di sviluppo")
        if data.dev_db == "prod":
            need(actor, b.project, "prod")  # the copy carries production's data
            b.refresh_from_prod = True      # the next build makes the copy
        b.dev_db = data.dev_db
    for k in ("install_mode", "install_modules", "test_mode", "test_tags"):
        if getattr(data, k) is not None:
            setattr(b, k, getattr(data, k))
    if b.install_mode == "list" and not (b.install_modules or "").strip():
        raise HTTPException(400, "scrivi almeno un modulo da installare")
    from . import odoo
    version_changed = None
    if data.odoo_version is not None or data.pin_odoo is not None:
        if b.stage != "dev":
            raise HTTPException(400, "versione e revisione di Odoo si scelgono solo sui branch di sviluppo")
    if data.odoo_version is not None:
        before = odoo.branch_version(b.project, b)
        b.odoo_version = "" if data.odoo_version == b.project.odoo_version else data.odoo_version
        after = odoo.branch_version(b.project, b)
        if after != before:
            if builder.busy(b.id):
                raise HTTPException(409, "c'e' una build in corso su questo branch: aspetta che finisca")
            version_changed = after
            b.pin_image, b.pin_enterprise, b.pinned_at = "", "", None
    if data.pin_odoo is False:
        b.pin_image, b.pin_enterprise, b.pinned_at = "", "", None
    elif data.pin_odoo and not odoo.pin_active(b):
        b.pin_image, b.pin_enterprise = await asyncio.to_thread(_pin, b.project, b)
        b.pinned_at = utcnow()
    slow_changed = data.slow_ms is not None and data.slow_ms != (b.slow_ms or 0)
    if slow_changed:
        if 0 < data.slow_ms < 50:
            raise HTTPException(400, "soglia delle query lente troppo bassa: almeno 50 ms")
        b.slow_ms = data.slow_ms
    relabel = False
    if data.domains is not None and data.domains != names.domain_list(b.domains):
        need(actor, b.project, admin=True)
        _check_domains(s, b, data.domains)
        b.domains, relabel = ",".join(data.domains), True
    s.commit()
    if slow_changed:
        from . import slowlog
        try:
            await asyncio.to_thread(slowlog.apply, names.db_name(b.project.name, b.name), b.slow_ms)
        except Exception as e:  # saved anyway: the next build applies it
            log.warning("soglia delle query lente di %s/%s salvata ma non applicata: %s",
                        b.project.name, b.name, e)
    if relabel:
        # Traefik reads the routing from the container's labels: recreate it with the new ones
        try:
            await asyncio.to_thread(get_runtime().relabel, names.container(b.project.name, b.name),
                                    odoo.labels(b.project, b))
        except Exception as e:  # the domains are saved anyway: the next build applies them
            log.warning("domini di %s/%s salvati, ma il container non e' stato aggiornato: %s",
                        b.project.name, b.name, e)
    audit(actor, "branch.update", f"{b.project.name}/{b.name}",
          ", ".join(f"{k}={v}" for k, v in data.model_dump(exclude_unset=True).items()))
    if version_changed:
        # a database cannot run on another Odoo version: the branch starts again from an empty one
        builder.queue_build(s, b, "reset", message=f"Odoo {version_changed}: database ricreato da zero",
                            reset_db=True)
        s.refresh(b)
    return branch_out(b)


def _pin(p: Project, b: Branch) -> tuple[str, str]:
    """Keep the Odoo revision the branch would use now: the image gets a local tag (an update of
    odoo:<version> does not replace it) and the Enterprise release in use is remembered."""
    from pathlib import Path
    from . import odoo
    version = odoo.branch_version(p, b)
    ref = f"{settings.odoo_image}:{version}"
    rt = get_runtime()
    try:
        iid = rt.image_id(ref)
        tag = f"forgia-odoo-pin:{version}-{iid.split(':')[-1][:12]}"
        rt.tag_image(ref, tag)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"immagine di Odoo {version} non disponibile: {e}")
    ent = ""
    if p.edition == "enterprise" and settings.enterprise_dir:
        cur = Path(settings.enterprise_dir) / version
        if cur.is_symlink() and "@" in cur.resolve().name:
            ent = cur.resolve().name
    return tag, ent


def _resolve(host: str) -> set[str]:
    import socket
    try:
        return {a[4][0] for a in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)}
    except OSError:
        return set()


@router.get("/branches/{bid}/domains/check")
async def check_domains(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """Where the custom domains of a branch point: to this server (ok), elsewhere, or nowhere yet.
    Also says how the certificate is made, so the console can warn when it cannot be public."""
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    target = names.hostname(b.project.name, b.name, b.stage)
    mine = await asyncio.to_thread(_resolve, target)
    out = []
    for d in names.domain_list(b.domains):
        ips = await asyncio.to_thread(_resolve, d)
        state = "missing" if not ips else ("ok" if mine and ips <= mine else "other")
        out.append({"domain": d, "ips": sorted(ips), "state": state})
    return {"target": target, "target_ips": sorted(mine), "cert": settings.cert_resolver or "",
            "port": settings.public_port or "", "http_port": settings.http_port or "", "domains": out}


def _check_domains(s: Session, b: Branch, domains: list[str]) -> None:
    base = settings.base_domain.lower()
    for d in domains:
        if d == base or d.endswith("." + base):
            raise HTTPException(400, f"{d} e' un indirizzo di Forgia: usa un dominio tuo")
    for other in s.scalars(select(Branch).where(Branch.id != b.id, Branch.domains != "")):
        taken = set(names.domain_list(other.domains)) & set(domains)
        if taken:
            raise HTTPException(409, f"il dominio {sorted(taken)[0]} e' gia' usato da un altro branch")


@router.delete("/branches/{bid}", status_code=204)
async def delete_branch(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    if b.stage == "prod":
        raise HTTPException(400, "il branch di produzione non si elimina")
    pname, bname = b.project.name, b.name
    # a build still running would recreate the database or the container after the deletion
    await builder.stop_builds([b.id])
    s.delete(b)
    s.commit()
    audit(actor, "branch.delete", f"{pname}/{bname}")
    spawn(destroy_branch(pname, bname))


@router.post("/branches/{bid}/rename", response_model=BuildOut, status_code=202)
async def rename_branch(bid: int, data: BranchRename, actor: Actor = Depends(current_actor),
                        s: Session = Depends(get_session)):
    """Follow a branch renamed on GitHub: the instance (database, files, history, backups) moves to
    the new name, after a safety backup. The new branch must already exist on GitHub."""
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    new = data.name.strip()
    if new == b.name:
        raise HTTPException(400, "il nome e' gia' questo")
    if ".." in new or new.endswith((".lock", "/", ".")):
        raise HTTPException(422, "nome di branch non valido")
    if builder.busy(b.id):
        raise HTTPException(409, "c'e' una build in corso su questo branch: aspetta che finisca")
    other = next((x for x in b.project.branches if x.name == new), None)
    if other is not None:
        if other.stage == "prod" or not data.replace:
            raise HTTPException(409, f"esiste gia' un branch {new} in Forgia"
                                     + ("" if other.stage == "prod" else ": confermi di sostituirlo?"))
        pname = b.project.name
        await builder.stop_builds([other.id])
        s.delete(s.get(Branch, other.id))
        s.commit()
        await destroy_branch(pname, new)
        s.refresh(b)
    bd = Build(branch_id=b.id, message=f"rinomina {b.name} -> {new}"[:300], trigger="rename")
    s.add(bd)
    s.commit()
    audit(actor, "branch.rename", f"{b.project.name}/{b.name}", new)
    builder.track(b.id, spawn(builder.run_rename(bd.id, new)))
    return BuildOut.model_validate(bd)


# ---------- GitHub webhook check (like Odoo.sh's "Webhook" check in the project settings) ----------
@router.get("/projects/{pid}/webhook")
async def webhook_check(pid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    from . import github
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    return await github.check(p)


class HookIn(BaseModel):
    hook_id: int | None = None


@router.post("/projects/{pid}/webhook/ping")
async def webhook_ping(pid: int, data: HookIn, actor: Actor = Depends(current_actor),
                       s: Session = Depends(get_session)):
    from . import github
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    if not p.repo or not p.git_token or not data.hook_id:
        raise HTTPException(400, "serve il webhook di Forgia su GitHub e un token del progetto")
    code = await github.ping(p, data.hook_id)
    if code != 204 and not (settings.runtime == "fake" and code < 300):
        raise HTTPException(502, f"GitHub non ha mandato il ping (risposta {code})")
    audit(actor, "project.webhook_ping", p.name)
    return {"ok": True}


@router.post("/projects/{pid}/webhook/fix")
async def webhook_fix(pid: int, data: HookIn, actor: Actor = Depends(current_actor),
                      s: Session = Depends(get_session)):
    """Point the repository's webhook at this Forgia, with the project's secret (created if missing)."""
    from . import github
    p = _get(s, Project, pid)
    need(actor, p, admin=True)
    if not p.repo or not p.git_token:
        raise HTTPException(400, "serve il webhook di Forgia su GitHub e un token del progetto")
    code, _ = await github.fix(p, data.hook_id)
    if code not in (200, 201):
        raise HTTPException(502, f"GitHub ha rifiutato la modifica (risposta {code}): il token deve avere "
                                 "il permesso 'Webhooks: read and write'")
    audit(actor, "project.webhook_fix", p.name, f"hook {data.hook_id or 'nuovo'}")
    return await github.check(p)


@router.post("/branches/{bid}/merge", response_model=BuildOut, status_code=202)
async def merge_into_production(bid: int, actor: Actor = Depends(current_actor),
                                s: Session = Depends(get_session)):
    """Promote a branch: merge it into the production branch on GitHub, then deploy."""
    b = _get(s, Branch, bid)
    p = b.project
    need(actor, p, admin=True)
    prod = next((x for x in p.branches if x.stage == "prod"), None)
    if b.stage == "prod" or prod is None:
        raise HTTPException(400, "serve un branch diverso dalla produzione")
    if not p.repo:
        raise HTTPException(400, "il progetto non ha un repository")
    sha = None
    if settings.runtime != "fake":
        if not p.git_token:
            raise HTTPException(400, "serve un token GitHub con permesso di scrittura")
        import httpx

        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"https://api.github.com/repos/{p.repo}/merges",
                             headers={"Authorization": f"Bearer {p.git_token}",
                                      "Accept": "application/vnd.github+json"},
                             json={"base": prod.name, "head": b.name,
                                   "commit_message": f"Merge {b.name} in {prod.name} (Forgia)"})
        if r.status_code == 409:
            raise HTTPException(409, "conflitto di merge: risolvilo su GitHub")
        if r.status_code not in (201, 204):
            raise HTTPException(502, f"GitHub ha risposto {r.status_code}: {r.text[:200]}")
        sha = r.json()["sha"] if r.status_code == 201 else None
    bd = builder.queue_build(s, prod, "merge", commit=sha, message=f"merge di {b.name}")
    audit(actor, "branch.merge", f"{p.name}/{b.name}", f"-> {prod.name}")
    return BuildOut.model_validate(bd)


@router.get("/branches/{bid}/builds", response_model=list[BuildOut])
def list_builds(bid: int, limit: int = 30, actor: Actor = Depends(current_actor),
                s: Session = Depends(get_session)):
    need(actor, _get(s, Branch, bid).project)
    return s.scalars(select(Build).where(Build.branch_id == bid).order_by(Build.id.desc()).limit(limit)).all()


@router.post("/branches/{bid}/builds", response_model=BuildOut, status_code=202)
async def rebuild(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    bd = builder.queue_build(s, b, "manual", message="ricostruzione manuale")
    audit(actor, "branch.rebuild", f"{b.project.name}/{b.name}")
    return BuildOut.model_validate(bd)


@router.post("/branches/{bid}/reset", response_model=BuildOut, status_code=202)
async def reset_database(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """Drop the branch database (production: after a backup) and rebuild it from scratch."""
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    bd = builder.queue_build(s, b, "reset", message="database ricreato da zero", reset_db=True)
    audit(actor, "branch.reset", f"{b.project.name}/{b.name}")
    return BuildOut.model_validate(bd)


def _version_key(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


@router.post("/branches/{bid}/upgrade", response_model=BuildOut, status_code=202)
async def upgrade_database(bid: int, data: UpgradeIn, actor: Actor = Depends(current_actor),
                           s: Session = Depends(get_session)):
    """Like the Upgrade tab of Odoo.sh: a copy of production goes to Odoo's upgrade service (test
    mode) and comes back, upgraded to the branch's Odoo version, as this development branch's database."""
    from . import odoo
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    need(actor, b.project, "prod")  # the copy carries production's data
    if b.stage != "dev":
        raise HTTPException(400, "la migrazione si prova su un branch di sviluppo")
    target = odoo.branch_version(b.project, b)
    if _version_key(target) <= _version_key(b.project.odoo_version):
        raise HTTPException(400, "scegli prima per questo branch una versione di Odoo piu' recente "
                                 "di quella della produzione")
    prod = next((x for x in b.project.branches if x.stage == "prod"), None)
    if not prod or not await asyncio.to_thread(get_runtime().db_exists, names.db_name(b.project.name, prod.name)):
        raise HTTPException(400, "il database di produzione non c'e': niente da migrare")
    if builder.busy(b.id):
        raise HTTPException(409, "c'e' una build in corso su questo branch: aspetta che finisca")
    bd = builder.queue_build(s, b, "upgrade", message=f"migrazione di {prod.name} a Odoo {target}",
                             upgrade_contract=data.contract.strip())
    audit(actor, "branch.upgrade", f"{b.project.name}/{b.name}", f"Odoo {target}")
    return BuildOut.model_validate(bd)


@router.post("/branches/{bid}/upgrade-production", response_model=BuildOut, status_code=202)
async def upgrade_production(bid: int, data: UpgradeProdIn, actor: Actor = Depends(current_actor),
                             s: Session = Depends(get_session)):
    """Like "Upgrade production" on Odoo.sh, once the test on this development branch went well:
    production stops, its database as it is now goes to Odoo's service in production mode, comes back
    on the new version with the code tested here, and production starts again (builder._upgrade_production)."""
    from . import github, odoo
    b = _get(s, Branch, bid)
    p = b.project
    need(actor, p, admin=True)
    target = odoo.branch_version(p, b)
    if b.stage != "dev" or not b.upgraded_db or _version_key(target) <= _version_key(p.odoo_version):
        raise HTTPException(400, "serve un branch di sviluppo con la prova della migrazione su una versione più recente")
    builds = s.scalars(select(Build).where(Build.branch_id == b.id).order_by(Build.id.desc())).all()
    tried = next((x for x in builds if x.trigger == "upgrade"), None)
    last = builds[0] if builds else None
    if not tried or tried.status not in ("success", "warning") or not last or last.status not in ("success", "warning"):
        raise HTTPException(409, "la prova della migrazione e l'ultima build di questo branch devono essere riuscite")
    if data.confirm.strip() != p.name:
        raise HTTPException(400, "per confermare scrivi il nome del progetto")
    prod = next((x for x in p.branches if x.stage == "prod"), None)
    if not prod or not await asyncio.to_thread(get_runtime().db_exists, names.db_name(p.name, prod.name)):
        raise HTTPException(400, "il database di produzione non c'e': niente da migrare")
    if builder.busy(prod.id) or builder.busy(b.id):
        raise HTTPException(409, "c'e' una build in corso: aspetta che finisca")
    sha = last.commit or None
    if p.repo:
        if not p.git_token:
            raise HTTPException(400, "serve un token GitHub con permesso di scrittura")
        code, cmp = await github.call(p.git_token, "GET", f"/repos/{p.repo}/compare/{prod.name}...{sha}")
        state = cmp.get("status") if isinstance(cmp, dict) else None
        if settings.runtime != "fake" or state:
            if code != 200:
                raise HTTPException(502, f"GitHub ha risposto {code} al confronto dei branch")
            if state not in ("ahead", "identical"):
                raise HTTPException(409, "il branch provato non contiene tutti i commit della produzione: "
                                         "unisci prima la produzione nel branch e rifai la prova")
    bd = builder.queue_build(s, prod, "upgrade-prod", commit=sha, message=f"migrazione della produzione a Odoo {target}",
                             upgrade_contract=data.contract.strip(), upgrade_target=target)
    audit(actor, "project.upgrade", p.name, f"Odoo {p.odoo_version} -> {target} ({b.name})")
    return BuildOut.model_validate(bd)


@router.get("/builds/{build_id}/upgrade-report")
def upgrade_report(build_id: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    from fastapi.responses import FileResponse

    from . import upgrade
    bd = _get(s, Build, build_id)
    need(actor, bd.branch.project, bd.branch.stage)
    path = upgrade.report_path(bd.branch.project.name, bd.id) if bd.trigger in ("upgrade", "upgrade-prod") else None
    if not path:
        raise HTTPException(404, "rapporto della migrazione non trovato")
    return FileResponse(path, filename=f"{bd.branch.project.name}-upgrade-{bd.id}.html", media_type="text/html")


IMPORT_NAME = re.compile(r"^[\w.-]+\.zip$")


def _import_file(name: str):
    if not IMPORT_NAME.match(name) or name.startswith("."):
        raise HTTPException(400, "nome di file non valido")
    path = builder.imports_dir() / name
    if not path.is_file():
        raise HTTPException(404, "file non trovato: caricalo prima con importa-odoosh.cmd")
    return path


@router.get("/imports", dependencies=[Depends(require_admin)])
def list_imports():
    """Odoo.sh backups uploaded to the server, ready to import, and the free disk space."""
    d = builder.imports_dir()
    d.mkdir(parents=True, exist_ok=True)
    files = sorted((f for f in d.iterdir() if f.is_file() and f.suffix == ".zip"),
                   key=lambda f: f.stat().st_mtime, reverse=True)
    return {"files": [{"name": f.name, "size_bytes": f.stat().st_size,
                       "modified": datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).isoformat()}
                      for f in files],
            "free_bytes": shutil.disk_usage(d).free}


@router.delete("/imports/{name}", status_code=204)
def delete_import(name: str, actor: Actor = Depends(require_admin)):
    _import_file(name).unlink()
    audit(actor, "import.delete", name)


# Upload from the console in chunks: a multi-GB zip survives a dropped connection (the upload
# resumes from what the server already has) and no single request is long enough to time out.
UPLOAD_ID = re.compile(r"^[0-9a-f]{16}$")


class UploadStart(BaseModel):
    name: str
    size: int
    modified: int = 0


def _part(uid: str):
    if not UPLOAD_ID.match(uid):
        raise HTTPException(400, "caricamento non valido")
    return builder.imports_dir() / f".upload-{uid}.part"


@router.post("/imports/upload", dependencies=[Depends(require_admin)])
def upload_start(data: UploadStart):
    """Start (or resume) an upload: the same file gets the same id, and `received` says where to go on."""
    import hashlib
    import time
    if not data.name.lower().endswith(".zip"):
        raise HTTPException(400, "serve lo zip scaricato da Odoo.sh")
    d = builder.imports_dir()
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob(".upload-*.part"):  # abandoned uploads
        if time.time() - old.stat().st_mtime > 2 * 86400:
            old.unlink(missing_ok=True)
    uid = hashlib.sha1(f"{data.name}|{data.size}|{data.modified}".encode()).hexdigest()[:16]
    part = _part(uid)
    received = part.stat().st_size if part.exists() else 0
    if received > data.size:
        part.unlink()
        received = 0
    free = shutil.disk_usage(d).free
    if data.size - received > free - 512 * 1024**2:
        raise HTTPException(507, f"spazio insufficiente sul server: liberi {free / 1024**3:.1f} GB, "
                                 f"il file e' {data.size / 1024**3:.1f} GB")
    return {"id": uid, "received": received, "free_bytes": free}


@router.put("/imports/upload/{uid}", dependencies=[Depends(require_admin)])
async def upload_chunk(uid: str, request: Request, offset: int):
    part = _part(uid)
    have = part.stat().st_size if part.exists() else 0
    if offset != have:  # out of step (e.g. a retried chunk that had already arrived): tell where we are
        return {"received": have, "resync": True}
    with open(part, "ab") as f:
        async for chunk in request.stream():
            f.write(chunk)
    return {"received": part.stat().st_size}


@router.post("/imports/upload/{uid}/finish")
def upload_finish(uid: str, actor: Actor = Depends(require_admin)):
    import zipfile
    from datetime import datetime as dt
    part = _part(uid)
    if not part.exists():
        raise HTTPException(404, "caricamento non trovato")
    try:
        with zipfile.ZipFile(part) as z:
            names = z.namelist()
    except zipfile.BadZipFile:
        part.unlink()
        raise HTTPException(400, "il file non e' uno zip valido (caricamento incompleto?)") from None
    if not any(n.rsplit("/", 1)[-1] == "dump.sql" or n.endswith(".dump") for n in names):
        part.unlink()
        raise HTTPException(400, "nello zip non c'e' dump.sql: serve un backup scaricato da Odoo.sh")
    name = f"odoosh-{dt.now():%Y%m%d-%H%M%S}.zip"
    part.rename(builder.imports_dir() / name)
    audit(actor, "import.upload", name)
    return {"name": name, "filestore": any(n.startswith("filestore/") for n in names)}


class ImportIn(BaseModel):
    file: str
    delete_after: bool = True


@router.post("/branches/{bid}/import", response_model=BuildOut, status_code=202)
async def import_odoosh(bid: int, data: ImportIn, actor: Actor = Depends(require_admin),
                        s: Session = Depends(get_session)):
    """Replace the branch database and files with an Odoo.sh backup (always neutralized)."""
    b = _get(s, Branch, bid)
    _import_file(data.file)
    bd = builder.queue_build(s, b, "import", message=f"importazione da Odoo.sh ({data.file})",
                             import_file=data.file, delete_import=data.delete_after)
    audit(actor, "branch.import", f"{b.project.name}/{b.name}", data.file)
    return BuildOut.model_validate(bd)


@router.get("/builds/{build_id}", response_model=BuildDetail)
def get_build(build_id: int, after: int | None = None, actor: Actor = Depends(current_actor),
              s: Session = Depends(get_session)):
    """With ?after=N only the log lines from N on: a long build log is not resent every poll."""
    bd = _get(s, Build, build_id)
    need(actor, bd.branch.project)
    out = BuildDetail.model_validate(bd)
    lines = list(builder.ACTIVE[build_id].lines) if build_id in builder.ACTIVE else (bd.log or "").split("\n")
    if lines == [""]:
        lines = []
    start = min(max(after or 0, 0), len(lines))
    out.log, out.offset, out.total_lines = "\n".join(lines[start:]), start, len(lines)
    return out


@router.get("/branches/{bid}/logs")
def runtime_logs(bid: int, tail: int = 200, actor: Actor = Depends(current_actor),
                 s: Session = Depends(get_session)):
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    return {"logs": get_runtime().logs(names.container(b.project.name, b.name), min(tail, 5000))}


@router.get("/branches/{bid}/slow-queries")
async def slow_queries(bid: int, hours: int = 24, actor: Actor = Depends(current_actor),
                       s: Session = Depends(get_session)):
    """Queries of the branch's database slower than its threshold, from Postgres's log, with a summary
    of the same queries grouped (like pg_slow_queries.log on Odoo.sh)."""
    from . import slowlog
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    hours = max(1, min(hours, 168))
    out = {"threshold_ms": b.slow_ms or 0, "hours": hours, "entries": [], "summary": []}
    if b.slow_ms:
        out.update(await asyncio.to_thread(slowlog.read, names.db_name(b.project.name, b.name), b.slow_ms, hours))
    return out


@router.get("/branches/{bid}/metrics")
def metrics(bid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    return get_runtime().stats(names.container(b.project.name, b.name))


@router.get("/branches/{bid}/metrics/history")
async def metrics_history(bid: int, frm: str | None = None, to: str | None = None,
                          actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    from . import metrics, system
    b = _get(s, Branch, bid)
    need(actor, b.project, b.stage)
    start, end = system._range(frm, to)
    return await asyncio.to_thread(metrics.history, f"b:{bid}", start, end)


# ---------- backups ----------
def _backup_stage(bk: Backup) -> str:
    """Stage of the branch a backup was taken from; a branch that no longer exists counts as production."""
    b = next((x for x in bk.project.branches if x.name == bk.branch_name), None)
    return b.stage if b else "prod"


@router.get("/projects/{pid}/backups", response_model=list[BackupOut])
def list_backups(pid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    p = _get(s, Project, pid)
    need(actor, p)
    return p.backups


@router.get("/projects/{pid}/backups/running")
def running_backups(pid: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    """Backups of the project in progress and how far they are, for the console's progress bar."""
    p = _get(s, Project, pid)
    need(actor, p)
    return backups.running(p.id)


@router.post("/projects/{pid}/backups", response_model=BackupOut, status_code=201)
async def create_backup(pid: int, data: BackupCreate | None = None, actor: Actor = Depends(current_actor),
                        s: Session = Depends(get_session)):
    p = _get(s, Project, pid)
    bid = data.branch_id if data else None
    b = _get(s, Branch, bid) if bid else next((x for x in p.branches if x.stage == "prod"), None)
    if b is None or b.project_id != p.id:
        raise HTTPException(400, "branch non valido")
    need(actor, p, b.stage)
    if backups.busy(p.id, b.name):
        raise HTTPException(409, "backup gia' in corso su questo branch")
    try:
        backup_id = await backups.backup(p.id, p.name, b.name, "manual")
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    audit(actor, "backup.create", f"{p.name}/{b.name}", f"backup {backup_id}")
    s.expire_all()
    return s.get(Backup, backup_id)


@router.post("/backups/{backup_id}/restore", response_model=BuildOut, status_code=202)
async def restore_backup(backup_id: int, data: RestoreIn | None = None, actor: Actor = Depends(current_actor),
                         s: Session = Depends(get_session)):
    bk = _get(s, Backup, backup_id)
    need(actor, bk.project, _backup_stage(bk))  # the data of the backup...
    if bk.status != "done":
        raise HTTPException(400, "backup non completo")
    if data and data.branch_id:
        target = _get(s, Branch, data.branch_id)
    else:
        target = next((x for x in bk.project.branches if x.name == bk.branch_name), None)
    if target is None or target.project_id != bk.project_id:
        raise HTTPException(400, "branch di destinazione non valido")
    need(actor, bk.project, target.stage)  # ...and the branch it goes into
    bd = builder.queue_build(s, target, "restore", message=f"ripristino backup {bk.id}",
                             restore_backup_id=bk.id)
    audit(actor, "backup.restore", f"{bk.project.name}/{target.name}", f"backup {bk.id} ({bk.branch_name})")
    return BuildOut.model_validate(bd)


@router.get("/backups/{backup_id}/download")
def download_backup(backup_id: int, part: str = "db", actor: Actor = Depends(current_actor),
                    s: Session = Depends(get_session)):
    """The database dump (part=db, pg_dump custom format) or the files (part=files, .tgz) of a backup,
    e.g. to work locally on a copy of the (neutralized) staging data."""
    from fastapi.responses import FileResponse
    bk = _get(s, Backup, backup_id)
    need(actor, bk.project, _backup_stage(bk))
    if bk.status != "done":
        raise HTTPException(400, "backup non completo")
    ext = {"db": ".dump", "files": ".tgz"}.get(part)
    if not ext:
        raise HTTPException(400, "part deve essere db o files")
    path = names.backups_dir() / (bk.rel_path + ext)
    if not path.is_file():
        raise HTTPException(404, "file del backup non trovato sul server")
    audit(actor, "backup.download", f"{bk.project.name}/{bk.branch_name}", f"backup {bk.id} {part}")
    return FileResponse(path, filename=f"{bk.project.name}-{names.slug(bk.branch_name)}-{bk.id}{ext}",
                        media_type="application/octet-stream")


@router.delete("/backups/{backup_id}", status_code=204)
def delete_backup(backup_id: int, actor: Actor = Depends(current_actor), s: Session = Depends(get_session)):
    bk = _get(s, Backup, backup_id)
    need(actor, bk.project, admin=True)
    backups.delete_files(bk.rel_path)
    s.delete(bk)
    s.commit()
    audit(actor, "backup.delete", f"{bk.project.name}/{bk.branch_name}", f"backup {bk.id}")


# ---------- websockets ----------
@ws_router.websocket("/builds/{build_id}")
async def ws_build_log(ws: WebSocket, build_id: int):
    """Sends the log so far, then new lines live; closes when the build ends."""
    await ws.accept()
    if not (actor := await ws_authorized(ws)):
        return
    with SessionLocal() as s:
        bd = s.get(Build, build_id)
        if bd is not None and project_role(actor, bd.branch.project_id) is None:
            await ws.close(code=4403)
            return
    try:
        while (live := builder.ACTIVE.get(build_id)) is None:
            with SessionLocal() as s:
                bd = s.get(Build, build_id)
                status, text = (bd.status, bd.log) if bd else ("missing", "")
            if status != "queued":  # finished (or unknown): send the stored log
                if text:
                    await ws.send_text(text)
                await ws.close()
                return
            await asyncio.sleep(0.5)  # waiting for another build on the same branch
    except WebSocketDisconnect:
        return
    q = bus.subscribe(live.channel)  # same tick as the snapshot: no lines lost
    try:
        if live.lines:
            await ws.send_text("\n".join(live.lines))
        while (msg := await q.get()) != builder.END:
            await ws.send_text(msg)
        await ws.close()
    except WebSocketDisconnect:
        pass
    finally:
        bus.unsubscribe(live.channel, q)


@ws_router.websocket("/branches/{bid}/shell")
async def ws_shell(ws: WebSocket, bid: int):
    """One command per message, run with bash inside the branch container."""
    await ws.accept()
    if not (actor := await ws_authorized(ws)):
        return
    with SessionLocal() as s:
        b = s.get(Branch, bid)
        if b is not None and not stage_allowed(project_role(actor, b.project_id), b.stage):
            await ws.close(code=4403)
            return
        target = f"{b.project.name}/{b.name}" if b else ""
        cname = names.container(b.project.name, b.name) if b else None
        # psql works out of the box: psql -c "select ..." on this branch's database
        env = {"PGHOST": settings.pg_container, "PGUSER": settings.pg_user, "PGPASSWORD": settings.pg_password,
               "PGDATABASE": names.db_name(b.project.name, b.name), "PAGER": "cat"} if b else {}
    if cname is None:
        await ws.close(code=4404)
        return
    try:
        while True:
            cmd = (await ws.receive_text()).strip()
            if not cmd:
                continue
            audit(actor, "branch.shell", target, cmd)
            code, out = await asyncio.to_thread(get_runtime().exec, cname, cmd, env)
            await ws.send_json({"cmd": cmd, "exit_code": code, "output": out[-200_000:]})
    except WebSocketDisconnect:
        pass
