# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Database upgrade with Odoo's upgrade service, like the Upgrade tab of Odoo.sh.

A development branch set to the new Odoo version (5.12) receives a copy of production upgraded by
upgrade.odoo.com: Forgia dumps the production database, runs Odoo's official script
(https://upgrade.odoo.com/upgrade, downloaded fresh each time) in "test" mode on that dump, restores
the upgraded database on the branch, copies production's files and adds the ones the upgrade
created. The build then neutralizes the copy and updates the repository modules on the new version.

Work files live in <backups>/<project>/upgrade-<build id>/ (visible to Postgres at /backups): the
dumps are removed at the end, the upgrade report and log stay for the console."""
import asyncio
import os
import shutil
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import backups, names
from .config import settings
from .runtime import get_runtime

SCRIPT_URL = "https://upgrade.odoo.com/upgrade"
REPORT, LOG = "upgrade-report.html", "upgrade.log"
ORIGIN = "forgia-source.dump"  # not "origin.dump": the name the service may give back
# what the script leaves next to the upgraded dump (its keys and token files go to TMPDIR = work dir)
_NOT_DUMP = {ORIGIN, "upgrade.py", REPORT, LOG, "filestore"}


def work_rel(project: str, build_id: int) -> str:
    return f"{project}/upgrade-{build_id}"


def work_dir(project: str, build_id: int) -> Path:
    return names.backups_dir() / work_rel(project, build_id)


def report_path(project: str, build_id: int) -> Path | None:
    p = work_dir(project, build_id) / REPORT
    return p if p.is_file() else None


def contract_of(db: str) -> str:
    """The Enterprise subscription code the database is registered with (what the service asks for)."""
    rows = get_runtime().query(db, "SELECT value FROM ir_config_parameter WHERE key = 'database.enterprise_code'")
    return (rows[0][0] if rows and rows[0] else "").strip()


def _dump_in(wd: Path) -> str | None:
    for x in sorted(wd.iterdir()):
        n = x.name
        if n in _NOT_DUMP or "upgrade_ssh_key" in n or "upgrade_known_hosts" in n or n.startswith("odoo-upgrade-"):
            continue
        return n
    return None


def _clean(wd: Path) -> None:
    """Keep only the report and the log: dumps, files, script, keys and tokens go."""
    if not wd.is_dir():
        return
    for x in wd.iterdir():
        if x.name in (REPORT, LOG):
            continue
        shutil.rmtree(x, ignore_errors=True) if x.is_dir() and not x.is_symlink() else x.unlink(missing_ok=True)


def _fake_service(wd: Path, target: str, out: Callable[[str], None]) -> None:
    out(f"(simulato) richiesta di migrazione a Odoo {target} creata")
    out("(simulated) upgrade completed")
    (wd / "upgraded.dump").write_bytes(b"FAKEDUMP upgraded")
    (wd / REPORT).write_text("<html><body><h1>Upgrade report (simulato)</h1></body></html>")


async def run_service(wd: Path, target: str, contract: str, out: Callable[[str], None],
                      mode: str = "test") -> str | None:
    """Run Odoo's script on wd/origin.dump; returns the name of the upgraded dump, None if it failed.
    mode "test": a copy to try (the service neutralizes it); "production": the real upgrade."""
    if settings.runtime == "fake":
        _fake_service(wd, target, out)
        return _dump_in(wd)
    out("Scarico lo script ufficiale di Odoo da upgrade.odoo.com")

    def fetch() -> None:
        with urllib.request.urlopen(SCRIPT_URL, timeout=60) as r:  # noqa: S310 - fixed https URL
            (wd / "upgrade.py").write_bytes(r.read())
    await asyncio.to_thread(fetch)
    env = {**os.environ, "HOME": str(wd), "TMPDIR": str(wd)}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "upgrade.py", mode, "--dump", ORIGIN, "--target", target, "--contract", contract,
        "--no-restore", cwd=str(wd), env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    # the script asks on stdin only to resume an interrupted request: yes
    proc.stdin.write(b"y\n" * 5)
    await proc.stdin.drain()
    proc.stdin.close()
    failed = False
    async for raw in proc.stdout:
        line = raw.decode(errors="replace").rstrip().replace(contract, "***")
        if not line:
            continue
        if " ERROR: " in line or "has failed" in line:
            failed = True
        out("upgrade: " + line)
    await proc.wait()
    dump = _dump_in(wd)
    if failed or not dump:
        return None
    return dump


async def migrate(p, b, src, build_id: int, contract: str | None, out: Callable[[str], None]) -> int:
    """Upgrade a copy of `src` (production) to the branch's version and put it on branch `b`."""
    rt, T = get_runtime(), asyncio.to_thread
    sdb, db = names.db_name(p.name, src.name), names.db_name(p.name, b.name)
    target = p.odoo_version
    if not await T(rt.db_exists, sdb):
        out(f"ERROR: the database of {src.name} does not exist: nothing to migrate")
        return 1
    contract = (contract or "").strip() or await T(contract_of, sdb)
    if not contract:
        out("ERROR: the production database has no Enterprise subscription code "
            "(database.enterprise_code): register it in Odoo or write it in the upgrade request")
        return 1
    rel, wd = work_rel(p.name, build_id), work_dir(p.name, build_id)
    # no mkdir here: Postgres creates the folder while dumping (as its own user, so that it can write)
    out(f"Migrazione a Odoo {target} del database di {src.name}: copia da mandare al servizio di Odoo")
    try:
        await T(rt.dump_db, sdb, f"{rel}/{ORIGIN}")
        out("Invio al servizio di migrazione di Odoo: può durare da qualche minuto a qualche ora")
        dump = await run_service(wd, target, contract, out)
        if not dump:
            out("ERROR: upgrade failed: the details are in the 'upgrade:' lines above")
            return 1
        out(f"Database migrato ricevuto ({dump}): lo ripristino su questo branch")
        await T(rt.restore_db, db, f"{rel}/{dump}")
        if settings.runtime != "fake":
            await backups.copy_filestore(p.name, src.name, p.name, b.name, out)
            await backups.merge_filestore(p.name, b.name, wd / "filestore", out)
    finally:
        _clean(wd)
    if (wd / REPORT).is_file():
        out("Upgrade report ready: download it from the Branch tab")
    return 0


def new_db_name(db: str) -> str:
    return db[:58] + "__new"


def old_db_name(db: str) -> str:
    return db[:58] + "__old"


async def migrate_production(p, b, build_id: int, contract: str | None, out: Callable[[str], None]) -> str | None:
    """The real upgrade of production (`b`, stopped): its database as it is now goes to Odoo's service
    in production mode and comes back as a new database next to the current one, which is not touched.
    Returns the new database's name, None if the upgrade failed."""
    rt, T = get_runtime(), asyncio.to_thread
    db = names.db_name(p.name, b.name)
    new = new_db_name(db)
    target = p.odoo_version
    contract = (contract or "").strip() or await T(contract_of, db)
    if not contract:
        out("ERROR: the production database has no Enterprise subscription code "
            "(database.enterprise_code): register it in Odoo or write it in the upgrade request")
        return None
    rel, wd = work_rel(p.name, build_id), work_dir(p.name, build_id)
    out(f"Production upgrade to Odoo {target}: copying the database as it is now, with the site stopped")
    try:
        await T(rt.dump_db, db, f"{rel}/{ORIGIN}")
        out("Invio al servizio di migrazione di Odoo (modalità produzione): può durare da qualche minuto a qualche ora")
        dump = await run_service(wd, target, contract, out, mode="production")
        if not dump:
            out("ERROR: upgrade failed: the details are in the 'upgrade:' lines above")
            return None
        out(f"Database migrato ricevuto ({dump}): lo preparo accanto a quello attuale")
        await T(rt.restore_db, new, f"{rel}/{dump}")
        if settings.runtime != "fake":
            await backups.merge_filestore(p.name, b.name, wd / "filestore", out)
    finally:
        _clean(wd)
    if (wd / REPORT).is_file():
        out("Upgrade report ready: download it from the Branch tab")
    return new
