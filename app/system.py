# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""System page: disk, databases, containers, logs, cleanup and disk growth, from the console.

Everything here looks only at Forgia's own objects (containers, images, volumes and databases
it created) so that other projects on the same server are never touched."""
import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from . import builder, dbadmin, enterprise, metrics, names, odoo, tls, updates
from .auth import Actor, audit, require_admin
from .config import settings
from .db import SessionLocal
from .models import Project
from .runtime import get_runtime

router = APIRouter(prefix="/api/system", dependencies=[Depends(require_admin)])  # the server is for Admins
T = asyncio.to_thread
STARTED = time.time()


def _meminfo() -> dict:
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0]) * 1024
    except OSError:
        pass
    return out


def _host() -> dict:
    mem = _meminfo()
    try:
        load = [float(x) for x in Path("/proc/loadavg").read_text().split()[:3]]
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except OSError:
        load, uptime = [0.0, 0.0, 0.0], 0.0
    du = shutil.disk_usage(settings.data_dir if Path(settings.data_dir).exists() else "/")
    return {"disk": {"total": du.total, "used": du.used, "free": du.free},
            "memory": {"total": mem.get("MemTotal", 0), "available": mem.get("MemAvailable", 0),
                       "swap_total": mem.get("SwapTotal", 0), "swap_free": mem.get("SwapFree", 0)},
            "load": load, "cpus": os.cpu_count() or 1, "uptime_s": int(uptime),
            "forgia_uptime_s": int(time.time() - STARTED)}


def _known() -> tuple[dict, dict]:
    """Databases and volumes that belong to an existing branch: name -> 'project / branch'."""
    dbs, vols = {}, {}
    with SessionLocal() as s:
        for p in s.scalars(select(Project)).all():
            for b in p.branches:
                label = f"{p.name} / {b.name}"
                dbs[names.db_name(p.name, b.name)] = label
                vols[names.volume(p.name, b.name)] = label
    return dbs, vols


@router.get("")
async def overview():
    rt = get_runtime()
    try:
        containers = await T(rt.system_containers)
    except Exception as e:  # noqa: BLE001
        containers, err = [], str(e)
    else:
        err = ""
    return {**_host(), "containers": containers, "error": err, "db_tool": dbadmin.tool()}


def _folders() -> list[dict]:
    root = Path(settings.data_dir)
    if not root.exists():
        return []
    try:
        r = subprocess.run(["du", "-sb", *[str(p) for p in sorted(root.iterdir()) if p.is_dir()]],
                           capture_output=True, text=True, timeout=180)
        rows = [line.split("\t", 1) for line in r.stdout.splitlines() if "\t" in line]
        return sorted(({"name": Path(p).name, "size": int(n)} for n, p in rows), key=lambda x: -x["size"])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []


@router.get("/space")
async def space():
    rt = get_runtime()
    known_db, known_vol = _known()
    dbs = [{"name": n, "size": size, "owner": known_db.get(n, "")} for n, size in await T(rt.db_sizes)]
    usage = await T(rt.docker_usage)
    for v in usage["volumes"]:
        v["owner"] = known_vol.get(v["name"], "Postgres" if v["name"].endswith("pgdata") else "")
    return {"disk": _host()["disk"], "databases": dbs, **usage, "folders": await T(_folders)}


def _tree_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


# ---- cleanup: computed fresh each time, executed only for items of the current plan ----
async def _plan() -> list[dict]:
    rt = get_runtime()
    known_db, known_vol = _known()
    with SessionLocal() as s:
        projects = s.scalars(select(Project)).all()
        versions = {p.odoo_version for p in projects}
        versions |= {odoo.branch_version(p, b) for p in projects for b in p.branches}
        pinned = [b for p in projects for b in p.branches if odoo.pin_active(b)]
        pin_tags = {b.pin_image for b in pinned}
        pin_rels = {b.pin_enterprise for b in pinned if b.pin_enterprise}
    items = []
    usage = await T(rt.docker_usage)
    for im in usage["images"]:
        if im.get("old_odoo") and not im["in_use"]:
            items.append({"id": "image:" + im["id"], "kind": "immagine", "name": f"{settings.odoo_image} ({im['id'][7:19]})",
                          "size": im["size"], "why": "immagine di Odoo sostituita da un aggiornamento, non piu' usata"})
            continue
        if im["in_use"] or not im["tag"]:
            continue
        if im["tag"] in pin_tags:   # a development branch keeps this Odoo revision (pinned)
            continue
        if im["tag"].startswith("forgia-"):
            items.append({"id": "image:" + im["tag"], "kind": "immagine", "name": im["tag"], "size": im["size"],
                          "why": "immagine con le librerie Python di una versione precedente: si ricrea se serve"})
        elif im["tag"].startswith("odoo:") and im["tag"].split(":", 1)[1] not in versions:
            items.append({"id": "image:" + im["tag"], "kind": "immagine", "name": im["tag"], "size": im["size"],
                          "why": "versione di Odoo non usata da nessun progetto"})
    for v in usage["volumes"]:
        if v["name"].startswith("forgia-") and v["name"].endswith("-data") and not v["in_use"] \
                and v["name"] not in known_vol:
            items.append({"id": "volume:" + v["name"], "kind": "file", "name": v["name"],
                          "size": max(v["size"], 0), "why": "file di un'istanza che non esiste piu'"})
    for n, size in await T(rt.db_sizes):
        if n in ("postgres", settings.pg_user) or n in known_db or n.startswith("template"):
            continue
        items.append({"id": "db:" + n, "kind": "database", "name": n, "size": size,
                      "why": "copia temporanea rimasta da una build interrotta" if n.endswith("_pass1")
                      else "database di un'istanza che non esiste piu'"})
    mounted = set(await T(rt.mounted_sources))
    if enterprise.root():
        mounted |= {str(enterprise.root() / r) for r in pin_rels}
    for rel in await T(enterprise.unused_releases, mounted):
        items.append({"id": "enterprise:" + rel.name, "kind": "Enterprise", "name": rel.name,
                      "size": await T(enterprise.dir_size, rel),
                      "why": "moduli Enterprise di un aggiornamento precedente, non piu' usati da nessuna istanza"})
    bdir = names.backups_dir()
    if bdir.is_dir():
        with SessionLocal() as s:
            projects = set(s.scalars(select(Project.name)).all())
        for folder in bdir.iterdir():
            if folder.is_dir() and folder.name not in projects:
                items.append({"id": "backup:" + folder.name, "kind": "backup", "name": folder.name,
                              "size": await T(_tree_size, folder),
                              "why": "backup di un progetto eliminato: dopo non si possono piu' ripristinare"})
    imports = builder.imports_dir()
    if imports.exists():
        for part in imports.glob(".upload-*.part"):
            items.append({"id": "upload:" + part.name, "kind": "caricamento", "name": part.name,
                          "size": part.stat().st_size, "why": "caricamento da Odoo.sh non finito"})
    return sorted(items, key=lambda x: -x["size"])


def _range(frm: str | None, to: str | None) -> tuple:
    from datetime import datetime, timedelta, timezone
    def parse(x):
        d = datetime.fromisoformat(x.replace("Z", "+00:00"))
        return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d
    try:
        end = parse(to) if to else metrics.utcnow()
        start = parse(frm) if frm else end - timedelta(days=1)
    except ValueError:
        raise HTTPException(400, "date non valide") from None
    if start >= end:
        raise HTTPException(400, "la data iniziale deve essere prima di quella finale")
    return start, end


@router.get("/metrics")
async def server_history(frm: str | None = None, to: str | None = None):
    """CPU and memory of the whole server between two dates (ISO), default the last 24 hours."""
    start, end = _range(frm, to)
    return await T(metrics.history, "host", start, end)


@router.get("/metrics/top")
async def server_top(frm: str | None = None, to: str | None = None):
    """Which programs (containers) used most CPU and memory in the period."""
    start, end = _range(frm, to)
    return await T(metrics.top, start, end)


@router.get("/tls")
async def tls_status():
    return await T(tls.ensure)


@router.get("/enterprise")
async def enterprise_status():
    return {"enabled": enterprise.root() is not None, "releases": await T(enterprise.releases),
            "job": {k: v for k, v in enterprise.JOB.items()}}


@router.post("/enterprise/{version}/update", status_code=202)
async def enterprise_update(version: str, actor: Actor = Depends(require_admin)):
    import re
    if not re.fullmatch(r"\d{2}\.\d", version):
        raise HTTPException(400, "versione non valida")
    if enterprise.root() is None:
        raise HTTPException(409, "Enterprise non e' attivo in questa installazione di Forgia")
    try:
        job = await enterprise.start(version)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from None
    audit(actor, "system.enterprise", f"Enterprise {version}")
    return {k: v for k, v in job.items()}


def _version(version: str) -> str:
    import re
    if not re.fullmatch(r"\d{2}\.\d", version):
        raise HTTPException(400, "versione non valida")
    return version


@router.get("/updates")
async def updates_status():
    return await T(updates.overview)


class UpdatePlanIn(BaseModel):
    frequency: Literal["off", "daily", "weekly"] = "off"
    weekday: int = Field(6, ge=0, le=6)
    hour: int = Field(4, ge=0, le=23)
    enterprise: bool = True
    community: bool = False
    rebuild: Literal["none", "dev", "staging"] = "none"   # production is never rebuilt automatically
    changelog: bool = True                                # list what changed in each update


@router.put("/updates/{version}")
async def updates_save(version: str, data: UpdatePlanIn, actor: Actor = Depends(require_admin)):
    plan = await T(updates.save_plan, _version(version), data.model_dump())
    audit(actor, "system.update_plan", f"Odoo {version}",
          f"{data.frequency} {data.weekday} {data.hour}:00 ent={data.enterprise} com={data.community} "
          f"rebuild={data.rebuild}")
    return plan


@router.get("/updates/{version}/changes")
async def updates_changes(version: str):
    return await T(updates.changes, _version(version))


@router.post("/updates/{version}/run", status_code=202)
async def updates_run(version: str, actor: Actor = Depends(require_admin)):
    try:
        job = await updates.start(_version(version), "manual")
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from None
    audit(actor, "system.update", f"Odoo {version}")
    return job


@router.get("/cleanup")
async def cleanup_preview():
    items = await _plan()
    return {"items": items, "total": sum(i["size"] for i in items)}


class CleanupIn(BaseModel):
    ids: list[str]


@router.post("/cleanup")
async def cleanup(data: CleanupIn, actor: Actor = Depends(require_admin)):
    rt = get_runtime()
    plan = {i["id"]: i for i in await _plan()}
    done, failed = [], []
    for item_id in data.ids:
        item = plan.get(item_id)
        if not item:  # not (or no longer) something safe to remove
            failed.append({"id": item_id, "error": "non piu' nell'elenco"})
            continue
        kind, name = item_id.split(":", 1)
        try:
            if kind == "image":
                await T(rt.remove_image, name)
            elif kind == "volume":
                await T(rt.remove_volume, name)
            elif kind == "db":
                await T(rt.drop_database, name)
            elif kind == "enterprise":
                await T(shutil.rmtree, enterprise.root() / name)
            elif kind == "backup":
                await T(shutil.rmtree, names.backups_dir() / name)
            elif kind == "upload":
                (builder.imports_dir() / name).unlink(missing_ok=True)
            done.append(item)
        except Exception as e:  # noqa: BLE001
            failed.append({"id": item_id, "error": str(e)[:200]})
    if done:
        audit(actor, "system.cleanup", "", ", ".join(i["id"] for i in done))
    return {"freed": sum(i["size"] for i in done), "done": [i["id"] for i in done], "failed": failed}


@router.get("/logs")
async def logs(name: str, tail: int = 300):
    rt = get_runtime()
    allowed = {c["name"] for c in await T(rt.system_containers)}
    if name not in allowed:
        raise HTTPException(404, "container non di Forgia")
    return {"logs": await T(rt.logs, name, min(max(tail, 10), 5000))}


# ---- grow the root filesystem into space added from the provider's panel ----
GROW_SCRIPT = r'''
MODE=${1:-check}
say() { echo "$@"; }
say "--- disco adesso ---"; df -h ${ROOT:-/} | tail -1
say "--- dischi del server ---"; lsblk -e ${EXCL:-7,11} -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT
say "--- volumi LVM ---"; pvs 2>/dev/null; vgs 2>/dev/null
SRC=$(findmnt -no SOURCE ${ROOT:-/})
VG=$(lvs --noheadings -o vg_name "$SRC" 2>/dev/null | tr -d ' ')
LV=$(lvs --noheadings -o lv_path "$SRC" 2>/dev/null | tr -d ' ')
if [ -z "$VG" ]; then say "STOP: / is not on LVM ($SRC): case not handled, doing nothing."; exit 2; fi
command -v growpart >/dev/null || apt-get install -y -q cloud-guest-utils >/dev/null 2>&1
STEPS=()
# 1) physical volumes of the group that can grow (partition with free space after it, or a grown whole disk)
for PV in $(pvs --noheadings -o pv_name -S vg_name="$VG" | tr -d ' '); do
  NAME=$(basename "$PV")
  if [ -e /sys/class/block/$NAME/partition ]; then
    DISK=$(lsblk -no pkname "$PV" | head -1); NUM=$(cat /sys/class/block/$NAME/partition)
    [ -w /sys/class/block/$DISK/device/rescan ] && echo 1 > /sys/class/block/$DISK/device/rescan
    if [ "$NUM" -lt 5 ] && command -v growpart >/dev/null && growpart --dry-run /dev/$DISK $NUM 2>&1 | grep -q '^CHANGE'; then
      STEPS+=("growpart /dev/$DISK $NUM" "pvresize $PV")
    fi
  else
    [ -w /sys/class/block/$NAME/device/rescan ] && echo 1 > /sys/class/block/$NAME/device/rescan
    DEV=$(lsblk -bdno SIZE "$PV"); PSZ=$(pvs --noheadings --units b --nosuffix -o pv_size "$PV" | tr -d ' ' | cut -d. -f1)
    [ $((DEV - PSZ)) -gt 1073741824 ] && STEPS+=("pvresize $PV")
  fi
done
# 2) new, completely empty disks: no partitions, no filesystem or LVM signature, not mounted
for D in $(lsblk -dn -e ${EXCL:-7,11} -o NAME,TYPE | awk '$2=="disk"{print $1}'); do
  [ "$(lsblk -n /dev/$D | wc -l)" = "1" ] || continue          # has partitions
  [ -z "$(lsblk -dno FSTYPE /dev/$D)" ] || continue             # has a filesystem / LVM / swap
  [ -z "$(blkid -p /dev/$D 2>/dev/null)" ] || continue           # any signature at all
  [ -z "$(lsblk -dno MOUNTPOINT /dev/$D)" ] || continue
  [ "$(lsblk -bdno SIZE /dev/$D)" -gt 1073741824 ] || continue
  say "Disco nuovo e vuoto: /dev/$D ($(lsblk -dno SIZE /dev/$D))"
  STEPS+=("pvcreate /dev/$D" "vgextend $VG /dev/$D")
done
FREE=$(vgs --noheadings --units g -o vg_free "$VG" | tr -d ' g<' | cut -d. -f1)
if [ ${#STEPS[@]} -eq 0 ] && [ "${FREE:-0}" -lt 1 ]; then
  say "ESITO: spazio gia' tutto in uso"; exit 3
fi
STEPS+=("lvextend -r -l +100%FREE $LV")
if [ "$MODE" != apply ]; then
  say "PIANO:"; n=1; for s in "${STEPS[@]}"; do say "  $n) $s"; n=$((n+1)); done; exit 0
fi
command -v growpart >/dev/null || apt-get install -y -q cloud-guest-utils >/dev/null
set -e
for s in "${STEPS[@]}"; do say "\$ $s"; case "$s" in growpart*) $s || true ;; *) $s ;; esac; done
say "--- disco dopo ---"; df -h ${ROOT:-/} | tail -1
say "FATTO"
'''


async def _grow(mode: str) -> dict:
    lines: list[str] = []
    rc = await T(get_runtime().host_script, GROW_SCRIPT, [mode], lines.append)
    text = "\n".join(lines)
    can_grow = rc == 0 and "PIANO:" in text
    # result: "plan" (space to add), "full" (exit 3: the disk already uses all the space), "done", "error"
    result = "full" if rc == 3 else "error" if rc != 0 else "plan" if can_grow else "done" if "FATTO" in text else "error"
    return {"ok": rc in (0, 3), "code": rc, "output": text, "can_grow": can_grow, "result": result}


@router.get("/disk")
async def disk_check():
    """Dry run: what would be grown. Changes nothing."""
    return await _grow("check")


@router.post("/disk/grow")
async def disk_grow(actor: Actor = Depends(require_admin)):
    check = await _grow("check")
    if not check["can_grow"]:
        if check["result"] == "full":
            raise HTTPException(409, "il disco usa gia' tutto lo spazio disponibile")
        raise HTTPException(409, "niente da allargare: " + check["output"].splitlines()[-1] if check["output"]
                            else "controllo non riuscito")
    audit(actor, "system.disk", "")
    return await _grow("apply")
