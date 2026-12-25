# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Database + filestore backups, filestore helpers and the daily backup scheduler."""
import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select

from . import names, notify
from .config import settings
from .db import SessionLocal
from .models import Backup, Project, utcnow
from .runtime import get_runtime
from .tasks import spawn

log = logging.getLogger("forgia")
_quiet: Callable[[str], None] = lambda _l: None


def _helper(name: str, script: str, volumes: dict, out: Callable[[str], None]) -> None:
    rc = get_runtime().run_task(name, settings.helper_image, ["sh", "-c", script], {}, volumes, out)
    if rc != 0:
        raise RuntimeError(f"filestore operation failed ({rc})")


def _owner(project: str) -> str:
    """uid:gid of the odoo user of the project's Odoo version: the files must belong to it, not to root.
    (Project images with extra libraries derive from the official one, so its user is the same.)"""
    with SessionLocal() as s:
        p = s.scalar(select(Project).where(Project.name == project))
        version = p.odoo_version if p else "19.0"
    return get_runtime().odoo_uid(f"{settings.odoo_image}:{version}")


async def copy_filestore(src_project: str, src_branch: str, dst_project: str, dst_branch: str,
                         out: Callable[[str], None] = _quiet) -> None:
    sdb, ddb = names.db_name(src_project, src_branch), names.db_name(dst_project, dst_branch)
    own = await asyncio.to_thread(_owner, dst_project)
    script = (f"rm -rf /dst/filestore/{ddb} && mkdir -p /dst/filestore && "
              f"if [ -d /src/filestore/{sdb} ]; then cp -a /src/filestore/{sdb} /dst/filestore/{ddb}; fi && "
              f"chown {own} /dst && chown -R {own} /dst/filestore")
    vols = {names.volume(src_project, src_branch): {"bind": "/src", "mode": "ro"},
            names.volume(dst_project, dst_branch): {"bind": "/dst", "mode": "rw"}}
    await asyncio.to_thread(_helper, names.container(dst_project, dst_branch) + "-fs", script, vols, out)


async def fix_filestore_owner(project: str, branch: str, out: Callable[[str], None] = _quiet) -> None:
    """Give the branch's files back to the odoo user (files left by root make Odoo fail with
    'Permission denied' when it updates an attachment)."""
    own = await asyncio.to_thread(_owner, project)
    script = f"chown {own} /fs && if [ -d /fs/filestore ]; then chown -R {own} /fs/filestore; fi"
    vols = {names.volume(project, branch): {"bind": "/fs", "mode": "rw"}}
    await asyncio.to_thread(_helper, names.container(project, branch) + "-fs", script, vols, out)


async def restore_filestore(project: str, branch: str, rel: str, out: Callable[[str], None] = _quiet) -> None:
    db = names.db_name(project, branch)
    own = await asyncio.to_thread(_owner, project)
    script = (f"rm -rf /fs/filestore/{db} && mkdir -p /fs/filestore/{db} && "
              f"tar xzf /backups/{rel}.tgz -C /fs/filestore/{db} && chown {own} /fs && chown -R {own} /fs/filestore")
    vols = {names.volume(project, branch): {"bind": "/fs", "mode": "rw"},
            str(names.backups_dir()): {"bind": "/backups", "mode": "ro"}}
    await asyncio.to_thread(_helper, names.container(project, branch) + "-fs", script, vols, out)


async def merge_filestore(project: str, branch: str, new_dir, out: Callable[[str], None] = _quiet) -> None:
    """Add to the branch's files those that an upgrade created (new_dir, under the backups folder)."""
    from pathlib import Path
    new_dir = Path(new_dir)
    if not new_dir.is_dir() or not any(new_dir.iterdir()):
        return
    db = names.db_name(project, branch)
    own = await asyncio.to_thread(_owner, project)
    rel = new_dir.relative_to(names.backups_dir())
    script = (f"mkdir -p /fs/filestore/{db} && cp -a /backups/{rel}/. /fs/filestore/{db}/ && "
              f"chown {own} /fs && chown -R {own} /fs/filestore")
    vols = {names.volume(project, branch): {"bind": "/fs", "mode": "rw"},
            str(names.backups_dir()): {"bind": "/backups", "mode": "ro"}}
    await asyncio.to_thread(_helper, names.container(project, branch) + "-fs", script, vols, out)
    out("Attachment files created by the migration added to those of production")


async def _tar_filestore(project: str, branch: str, rel: str, out: Callable[[str], None]) -> None:
    db = names.db_name(project, branch)
    # the first line says how big the files are, so the console can show how far the archive is
    script = (f"mkdir -p $(dirname /backups/{rel}) /tmp/empty && "
              f"if [ -d /fs/filestore/{db} ]; then echo FORGIA_SIZE $(du -sb /fs/filestore/{db} | cut -f1); "
              f"tar czf /backups/{rel}.tgz -C /fs/filestore/{db} .; "
              f"else tar czf /backups/{rel}.tgz -C /tmp/empty .; fi")
    vols = {names.volume(project, branch): {"bind": "/fs", "mode": "ro"},
            str(names.backups_dir()): {"bind": "/backups", "mode": "rw"}}
    await asyncio.to_thread(_helper, names.container(project, branch) + "-fs", script, vols, out)


# ---------- progress of the backups running now (in memory: a restart forgets them) ----------
# phase: db (pg_dump) | files (tar of the filestore) | offsite (copies off the VPS, dest_index/dest_total)
RUNNING: dict[int, dict] = {}
DUMP_RATIO = 0.15  # first backup of a branch: a pg_dump -Fc is roughly this share of the database size


def _fsize(rel_file: str) -> int:
    try:
        return (names.backups_dir() / rel_file).stat().st_size
    except OSError:
        return 0


def _previous(project_id: int, branch: str, rel: str) -> tuple[int, int]:
    """Sizes of the .dump and .tgz of the last complete backup of the branch: the best estimate there is."""
    with SessionLocal() as s:
        prev = s.scalars(select(Backup).where(Backup.project_id == project_id, Backup.branch_name == branch,
                                              Backup.status == "done", Backup.rel_path != rel)
                         .order_by(Backup.created_at.desc()).limit(5)).all()
    for bk in prev:
        d, f = _fsize(bk.rel_path + ".dump"), _fsize(bk.rel_path + ".tgz")
        if d:
            return d, f
    return 0, 0


def running(project_id: int) -> list[dict]:
    """Backups of a project in progress, with how far they are (percent is an estimate, 0-99)."""
    now, res = datetime.now(), []
    for bid, r in list(RUNNING.items()):
        if r["project_id"] != project_id:
            continue
        db_done, fs_done = _fsize(r["rel"] + ".dump"), _fsize(r["rel"] + ".tgz")
        db_est, fs_est = max(r["db_est"], 1), r["fs_est"]
        if r["phase"] != "db":
            db_est = max(db_done, 1)  # the dump is finished: it weighs what it weighs
        if r["phase"] == "files" and not fs_est:
            fs_est = db_est  # size of the files not known yet: count them as much as the database
        if r["phase"] == "offsite":
            fs_est = fs_done
        total = db_est + fs_est
        done = min(db_done, db_est * 0.97) + (min(fs_done, fs_est * 0.97) if fs_est else 0)
        pct = 99 if r["phase"] == "offsite" else max(1, min(98, int(100 * done / max(total, 1))))
        res.append({"id": bid, "branch_name": r["branch"], "kind": r["kind"], "phase": r["phase"],
                    "percent": pct, "done_bytes": db_done + fs_done, "total_bytes": int(total),
                    "elapsed": int((now - r["started"]).total_seconds()),
                    "dest_index": r.get("dest_index", 0), "dest_total": r.get("dest_total", 0),
                    "dest_name": r.get("dest_name", "")})
    return res


def busy(project_id: int, branch: str) -> bool:
    return any(r["project_id"] == project_id and r["branch"] == branch for r in RUNNING.values())


async def backup(project_id: int, project: str, branch: str, kind: str,
                 out: Callable[[str], None] = _quiet) -> int:
    """Dump database + filestore of a branch. Returns the Backup id; raises on failure."""
    rt = get_runtime()
    rel = f"{project}/{datetime.now():%Y%m%d-%H%M%S}-{names.slug(branch)[:30]}-{kind}"
    with SessionLocal() as s:
        bk = Backup(project_id=project_id, branch_name=branch, kind=kind, rel_path=rel)
        s.add(bk)
        s.commit()
        bid = bk.id
    prog = RUNNING[bid] = {"project_id": project_id, "branch": branch, "kind": kind, "rel": rel,
                           "phase": "db", "db_est": 0, "fs_est": 0, "started": datetime.now()}
    status = "failed"
    try:
        db = names.db_name(project, branch)
        if not await asyncio.to_thread(rt.db_exists, db):
            raise RuntimeError(f"database {db} does not exist")
        prev_db, prev_fs = await asyncio.to_thread(_previous, project_id, branch, rel)
        if not prev_db:
            try:
                prev_db = int(await asyncio.to_thread(rt.db_size, db) * DUMP_RATIO)
            except Exception:
                prev_db = 0
        prog["db_est"], prog["fs_est"] = prev_db, prev_fs
        out(f"Backup {kind}: dump di {db}")
        await asyncio.to_thread(rt.dump_db, db, rel + ".dump")
        prog["phase"] = "files"
        if settings.runtime != "fake":
            def tar_out(line: str) -> None:
                if line.startswith("FORGIA_SIZE "):  # files are mostly already compressed: about 1:1
                    try:
                        prog["fs_est"] = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
                    return
                out(line)
            await _tar_filestore(project, branch, rel, tar_out)
        status = "done"
        out("Backup completed")
    except Exception as e:
        if kind != "pre-deploy":  # a failed pre-deploy backup fails its build, which sends its own alert
            spawn(notify.send("backup", key=f"{project}/{branch}", project=project, branch=branch, kind=kind,
                              reason=str(e)[:300]))
        raise
    finally:
        size = sum(p.stat().st_size for ext in (".dump", ".tgz")
                   if (p := names.backups_dir() / (rel + ext)).exists())
        with SessionLocal() as s:
            bk = s.get(Backup, bid)
            bk.status, bk.size_bytes = status, size
            s.commit()
        if status != "done":
            RUNNING.pop(bid, None)
    try:
        if status == "done":
            prog["phase"] = "offsite"
            await send_offsite(project_id, bid, out, prog)
    finally:
        RUNNING.pop(bid, None)
    return bid


# ---------- off-site copies (rclone: SFTP for a NAS, or any S3 storage) ----------
# A project can have any number of destinations; every backup is copied to each enabled one.
RCLONE_IMAGE = "rclone/rclone:1.68"
SECRET_KEYS = ("password", "secret_key")


def destinations(raw) -> list[dict]:
    """The project's off-site destinations as a list. Older versions stored a single
    destination as a dict: it becomes the first item of the list (id "d1")."""
    if isinstance(raw, dict):
        raw = [dict(raw, id=raw.get("id") or "d1")] if raw.get("type") else []
    out, seen = [], set()
    for i, d in enumerate(raw if isinstance(raw, list) else [], 1):
        if not isinstance(d, dict) or not d.get("type"):
            continue
        d = dict(d)
        if not d.get("id") or d["id"] in seen:
            d["id"] = f"d{i}"
            while d["id"] in seen:
                d["id"] += "x"
        seen.add(d["id"])
        d.setdefault("enabled", True)
        out.append(d)
    return out


def dest_label(cfg: dict) -> str:
    """What the console and the logs call a destination: its name, or where it points."""
    if cfg.get("name"):
        return cfg["name"]
    if cfg.get("type") == "s3":
        return "S3 " + (cfg.get("bucket") or cfg.get("endpoint") or "")
    return "SFTP " + (cfg.get("host") or "")


def offsite_public(raw) -> list[dict]:
    """Off-site destinations without secrets, plus has_<secret> flags."""
    res = []
    for cfg in destinations(raw):
        d = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
        for k in SECRET_KEYS:
            d[f"has_{k}"] = bool(cfg.get(k))
        res.append(d)
    return res


def merge_destinations(old, new: list[dict]) -> list[dict]:
    """Destinations sent by the console: an empty secret keeps the stored one of the same id."""
    stored = {d["id"]: d for d in destinations(old)}
    merged = []
    for d in new:
        if not d.get("type"):
            continue
        m = {k: v for k, v in d.items() if v is not None and not k.startswith("has_")}
        prev = stored.get(m.get("id") or "")
        for k in SECRET_KEYS:
            if not m.get(k) and prev and prev.get(k) and prev.get("type") == m["type"]:
                m[k] = prev[k]
        merged.append(m)
    return destinations(merged)


def _rclone_env(cfg: dict, obscured_password: str = "") -> dict:
    t = cfg.get("type")
    if t == "sftp":
        env = {"RCLONE_CONFIG_DEST_TYPE": "sftp", "RCLONE_CONFIG_DEST_HOST": cfg.get("host", ""),
               "RCLONE_CONFIG_DEST_PORT": str(cfg.get("port") or 22), "RCLONE_CONFIG_DEST_USER": cfg.get("user", ""),
               "RCLONE_CONFIG_DEST_SHELL_TYPE": "unix", "RCLONE_CONFIG_DEST_MD5SUM_COMMAND": "none",
               "RCLONE_CONFIG_DEST_SHA1SUM_COMMAND": "none"}
        if obscured_password:
            env["RCLONE_CONFIG_DEST_PASS"] = obscured_password
        return env
    if t == "s3":
        env = {"RCLONE_CONFIG_DEST_TYPE": "s3", "RCLONE_CONFIG_DEST_PROVIDER": "Other",
               "RCLONE_CONFIG_DEST_ACCESS_KEY_ID": cfg.get("access_key", ""),
               "RCLONE_CONFIG_DEST_SECRET_ACCESS_KEY": cfg.get("secret_key", ""),
               "RCLONE_CONFIG_DEST_ENDPOINT": cfg.get("endpoint", ""),
               "RCLONE_CONFIG_DEST_REGION": cfg.get("region", "") or "us-east-1"}
        return env
    raise ValueError("tipo di destinazione sconosciuto")


def _remote_path(cfg: dict, *parts: str) -> str:
    base = (cfg.get("bucket", "") + "/" + cfg.get("path", "")) if cfg.get("type") == "s3" else cfg.get("path", "")
    path = "/".join(x.strip("/") for x in (base, *parts) if x and x.strip("/"))
    return "dest:" + path


def _rclone(cfg: dict, args: list[str], out: Callable[[str], None], volumes: dict | None = None) -> tuple[int, str]:
    rt = get_runtime()
    lines: list[str] = []

    def collect(line: str) -> None:
        lines.append(line)
        out("rclone: " + line)

    import secrets

    tag = secrets.token_hex(3)
    obscured = ""
    if cfg.get("type") == "sftp" and cfg.get("password"):
        got: list[str] = []
        rt.run_task(f"forgia-rclone-obscure-{tag}", RCLONE_IMAGE, ["obscure", cfg["password"]], {}, {}, got.append)
        obscured = (got[-1] if got else "").strip()
    rc = rt.run_task(f"forgia-rclone-{tag}", RCLONE_IMAGE, args + ["--retries", "2", "--contimeout", "20s"],
                     _rclone_env(cfg, obscured), volumes or {}, collect)
    return rc, "\n".join(lines[-5:])


async def test_offsite(cfg: dict) -> tuple[bool, str]:
    """Create the destination folder and list it: proves address, credentials and permissions."""
    if not cfg.get("type"):
        return False, "nessuna destinazione configurata"
    target = _remote_path(cfg, ".forgia-test")
    rc, msg = await asyncio.to_thread(_rclone, cfg, ["mkdir", target], _quiet)
    if rc == 0:
        rc, msg = await asyncio.to_thread(_rclone, cfg, ["lsd", _remote_path(cfg)], _quiet)
    return rc == 0, ("Connessione riuscita" if rc == 0 else f"Errore ({rc}): {msg or 'nessun dettaglio'}")


async def _send_one(cfg: dict, rel: str, out: Callable[[str], None]) -> tuple[str, str]:
    for ext in (".dump", ".tgz"):
        f = names.backups_dir() / (rel + ext)
        if not f.exists():
            continue
        args = ["copyto", f"/backups/{rel}{ext}", _remote_path(cfg, rel + ext)]
        rc, m = await asyncio.to_thread(_rclone, cfg, args, out,
                                        {str(names.backups_dir()): {"bind": "/backups", "mode": "ro"}})
        if rc != 0:
            return "failed", (m or f"rclone uscito con codice {rc}")[-300:]
    return "ok", ""


async def send_offsite(project_id: int, backup_id: int, out: Callable[[str], None] = _quiet,
                       prog: dict | None = None) -> None:
    """Copy a backup to every enabled destination, one after the other. A destination that
    fails does not stop the others: each result is kept on the backup."""
    with SessionLocal() as s:
        p, bk = s.get(Project, project_id), s.get(Backup, backup_id)
        dests = [d for d in destinations(p.offsite) if d.get("enabled", True)]
        rel, pname = bk.rel_path, p.name
    if not dests:
        return
    results = []
    for i, cfg in enumerate(dests, 1):
        label = dest_label(cfg)
        if prog is not None:
            prog.update(dest_index=i, dest_total=len(dests), dest_name=label)
        out(f"Copia del backup fuori dalla VPS ({i}/{len(dests)}): {label}…")
        status, msg = await _send_one(cfg, rel, out)
        results.append({"id": cfg["id"], "name": label, "status": status, "message": msg})
        out(f"Off-site copy completed: {label}" if status == "ok"
            else f"WARNING: off-site copy failed on {label}: {msg}")
        if status != "ok":
            log.warning("offsite copy to %s failed for %s: %s", label, pname, msg)
    failed = [r for r in results if r["status"] != "ok"]
    overall = "ok" if not failed else "failed" if len(failed) == len(results) else "partial"
    summary = "; ".join(f"{r['name']}: {r['message'] or 'error'}" for r in failed)[:300]
    with SessionLocal() as s:
        bk = s.get(Backup, backup_id)
        bk.offsite_status, bk.offsite_message, bk.offsite_results = overall, summary, results
        branch = bk.branch_name
        s.commit()
    if failed:
        await notify.send("offsite", key=f"{pname}/{branch}", project=pname, branch=branch, reason=summary)


# ---------- retention and schedule ----------
AUTO_KINDS = ("scheduled", "daily", "pre-deploy")
INTERVALS = {"6h": 6, "12h": 12, "daily": 24, "weekly": 168}


def delete_files(rel: str) -> None:
    for ext in (".dump", ".tgz"):
        (names.backups_dir() / (rel + ext)).unlink(missing_ok=True)


def prune() -> int:
    """Remove automatic backups older than each project's retention (manual ones are kept)."""
    removed = 0
    with SessionLocal() as s:
        for p in s.scalars(select(Project)).all():
            limit = utcnow() - timedelta(days=max(1, p.backup_keep_days or settings.backup_retention_days))
            old = s.scalars(select(Backup).where(Backup.project_id == p.id, Backup.created_at < limit,
                                                 Backup.kind.in_(AUTO_KINDS))).all()
            for bk in old:
                delete_files(bk.rel_path)
                s.delete(bk)
                removed += 1
        s.commit()
    return removed


def due(frequency: str, hour: int, last: datetime | None, now_local: datetime, now_utc: datetime) -> bool:
    """Is a scheduled backup due? `last` is the last scheduled backup (UTC, naive)."""
    interval = INTERVALS.get(frequency)
    if not interval:
        return False
    if last is not None and now_utc - last < timedelta(hours=interval) - timedelta(minutes=30):
        return False
    if frequency == "daily" and now_local.hour < hour:
        # before today's hour: only due if the last one is older than a full day + the wait
        return last is None or now_utc - last >= timedelta(hours=interval + 24)
    if frequency == "weekly" and (now_local.weekday() != 6 or now_local.hour < hour):  # Sunday
        return last is None or now_utc - last >= timedelta(days=8)
    return True


async def scheduled_backups() -> None:
    now_local, now_utc = datetime.now(), utcnow()
    with SessionLocal() as s:
        jobs = []
        for p in s.scalars(select(Project)).all():
            stages = ("prod", "staging") if p.backup_staging else ("prod",)
            for b in p.branches:
                if b.stage not in stages:
                    continue
                try:  # no database yet (first build still running or failed): nothing to back up
                    if not get_runtime().db_exists(names.db_name(p.name, b.name)):
                        continue
                except Exception:
                    continue
                last = s.scalar(select(Backup.created_at).where(
                    Backup.project_id == p.id, Backup.branch_name == b.name, Backup.status == "done",
                    Backup.kind.in_(("scheduled", "daily"))).order_by(Backup.created_at.desc()))
                if due(p.backup_frequency or "daily", p.backup_hour if p.backup_hour is not None else 3,
                       last, now_local, now_utc):
                    jobs.append((p.id, p.name, b.name))
    for pid, pname, bname in jobs:
        try:
            await backup(pid, pname, bname, "scheduled")
        except Exception:
            log.exception("scheduled backup failed for %s/%s", pname, bname)
    prune()
    if jobs:  # same retention on every off-site copy (manual backups are kept there too)
        with SessionLocal() as s:
            remote = [(cfg, p.name, p.backup_keep_days or 14) for p in s.scalars(select(Project)).all()
                      for cfg in destinations(p.offsite) if cfg.get("enabled", True)]
        for cfg, pname, keep in remote:
            rc, msg = await asyncio.to_thread(_rclone, cfg, ["delete", "--min-age", f"{keep}d", "--exclude",
                                                             "*-manual.*", _remote_path(cfg, pname)], _quiet)
            if rc != 0:
                log.warning("offsite retention on %s failed for %s: %s", dest_label(cfg), pname, msg)


async def scheduler() -> None:
    while True:
        try:
            await scheduled_backups()
        except Exception:
            log.exception("backup scheduler error")
        await asyncio.sleep(300)
