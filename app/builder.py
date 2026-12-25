# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Build pipeline, modelled on how Odoo.sh treats each kind of branch:

- dev:      fresh database every build, demo data, tests of the repo modules
- staging:  copy of production (neutralized) on first build or when asked, then module update
- prod:     backup, module update; if the update fails the backup and the previous code come back
"""
import asyncio
import re
import shutil
import time
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import func, select

from . import backups, bus, github, gitops, ide, names, notify, odoo, upgrade
from .config import settings
from .db import SessionLocal
from .models import Backup, Branch, Build, Project, utcnow
from .runtime import get_runtime
from .tasks import spawn

_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
ACTIVE: dict[int, "BuildLog"] = {}  # running builds, for live log streaming
_tasks: dict[int, set[asyncio.Task]] = defaultdict(set)  # branch id -> its running or queued builds
ERROR_RE = re.compile(r" (ERROR|CRITICAL) ")
END = "\x00END"


def snapshot(obj) -> SimpleNamespace:
    return SimpleNamespace(**{c.name: getattr(obj, c.name) for c in obj.__table__.columns})


class BuildLog:
    def __init__(self, build_id: int) -> None:
        self.build_id = build_id
        self.lines: list[str] = []
        self.errors = 0
        self.gh = None   # (project, branch, sha) when the commit status was written on GitHub
        self.loop = asyncio.get_running_loop()
        self.channel = f"build:{build_id}"

    def write(self, line: str) -> None:
        line = line.rstrip()
        if ERROR_RE.search(line):
            self.errors += 1
        text = f"{time.strftime('%H:%M:%S')} {line}"
        self.lines.append(text)
        bus.publish(self.channel, text)

    def threadsafe(self):
        return lambda line: self.loop.call_soon_threadsafe(self.write, line)

    def save(self, **fields) -> None:
        with SessionLocal() as s:
            bd = s.get(Build, self.build_id)
            if bd is None:
                return
            bd.log = "\n".join(self.lines[-20000:])
            for k, v in fields.items():
                setattr(bd, k, v)
            s.commit()

    async def flush_loop(self) -> None:
        while True:
            await asyncio.sleep(1.5)
            self.save()


def queue_build(s, branch: Branch, trigger: str, commit: str | None = None, message: str = "",
                author: str = "", restore_backup_id: int | None = None, reset_db: bool = False,
                import_file: str | None = None, delete_import: bool = False,
                upgrade_contract: str | None = None, upgrade_target: str | None = None) -> Build:
    """upgrade_contract: not None = migrate a copy of production with Odoo's upgrade service
    ("" = use the subscription code registered in the production database).
    upgrade_target (production only, with upgrade_contract): the real upgrade of production to that
    Odoo version, with the code of `commit` (the tested branch); see _upgrade_production."""
    bd = Build(branch_id=branch.id, commit=commit, message=message[:300], author=author[:120], trigger=trigger)
    s.add(bd)
    s.commit()
    track(branch.id, spawn(run_build(bd.id, restore_backup_id, reset_db, import_file, delete_import,
                                     upgrade_contract=upgrade_contract, upgrade_target=upgrade_target)))
    return bd


REQUEUE_TRIGGERS = ("push", "manual")   # plain builds of the code: safe to run again from the start
RESTART_NOTE = "Interrotta da un riavvio."


def recover_interrupted(s) -> list[int]:
    """At start-up: the builds that a restart of Forgia cut short (installing an update, for instance)
    are marked failed; the newest plain build of each branch (a push or a manual rebuild) is queued
    again, once: if the build before it was already cut short by a restart with the same code, no."""
    cut = s.execute(select(Build).where(Build.status.in_(("queued", "running"))).order_by(Build.id)).scalars().all()
    for bd in cut:
        bd.status, bd.finished_at, bd.log = "failed", utcnow(), (bd.log or "") + "\n" + RESTART_NOTE
    s.commit()
    newest: dict[int, Build] = {}
    for bd in cut:
        newest[bd.branch_id] = bd
    queued = []
    for bd in newest.values():
        if bd.trigger not in REQUEUE_TRIGGERS:
            continue
        prev = s.execute(select(Build).where(Build.branch_id == bd.branch_id, Build.id < bd.id)
                         .order_by(Build.id.desc()).limit(1)).scalar_one_or_none()
        if prev and prev.status == "failed" and RESTART_NOTE in (prev.log or "") \
                and prev.commit == bd.commit and prev.message == bd.message and prev.id not in [c.id for c in cut]:
            continue    # already cut short once with this code: the next push or rebuild will do it
        new = queue_build(s, bd.branch, bd.trigger, commit=bd.commit, message=bd.message, author=bd.author)
        bd.log += f" Rimessa in coda come build {new.id}."
        s.commit()
        queued.append(new.id)
    return queued


async def stop_builds(branch_ids: list[int], timeout: float = 30) -> None:
    """Stop the running and queued builds of these branches (before deleting them), so that an
    interrupted build cannot recreate a database or a container after the deletion."""
    tasks = [t for bid in branch_ids for t in _tasks.get(bid, ()) if not t.done()]
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)


DROPPED = "Database e file dell'istanza rimossi"


def _instance_containers(p, b) -> list[str]:
    """The branch's service and the one-shot containers that use its files volume."""
    cname = names.container(p.name, b.name)
    return [cname, cname + "-task", cname + "-import", cname + "-fs", cname + "-ide", cname + "-ide-own"]


async def _drop_database(p, b, log: BuildLog) -> None:
    rt = get_runtime()
    for n in _instance_containers(p, b):  # a leftover one-shot task would keep the volume in use
        await asyncio.to_thread(rt.remove, n)
    await asyncio.to_thread(rt.drop_db, names.db_name(p.name, b.name))
    await asyncio.to_thread(rt.remove_volume, names.volume(p.name, b.name))
    log.write(DROPPED)


async def run_build(build_id: int, restore_backup_id: int | None = None, reset_db: bool = False,
                    import_file: str | None = None, delete_import: bool = False, revive: bool = False,
                    upgrade_contract: str | None = None, upgrade_target: str | None = None) -> str:
    with SessionLocal() as s:
        branch_id = s.get(Build, build_id).branch_id
    async with _locks[branch_id]:
        log = BuildLog(build_id)
        ACTIVE[build_id] = log
        log.save(status="running", started_at=utcnow())
        flusher = spawn(log.flush_loop())
        status = "failed"
        cancelled = False
        try:
            if revive:
                with SessionLocal() as s:
                    bd = s.get(Build, build_id)
                    b, p = snapshot(bd.branch), snapshot(bd.branch.project)
                    odoo.apply_branch(p, b)
                log.write(f"Progetto {p.name} · branch {b.name} ({b.stage}) · riavvio sul server promosso")
                status = await _revive(p, b, log)
            else:
                status = await _pipeline(build_id, log, restore_backup_id, reset_db, import_file, upgrade_contract,
                                         upgrade_target)
            if import_file and delete_import and status != "failed":
                (imports_dir() / import_file).unlink(missing_ok=True)
                log.write(f"File {import_file} eliminato per liberare spazio")
        except asyncio.CancelledError:  # stopped on purpose (branch or project being deleted)
            cancelled = True
            raise
        except Exception as e:  # noqa: BLE001 - every failure ends up in the build log
            log.write(f"ERROR: {e}")
        finally:
            flusher.cancel()
            log.write(f"Build finished: {status}")
            log.save(status=status, finished_at=utcnow())
            ACTIVE.pop(build_id, None)
            bus.publish(log.channel, END)
            if status == "failed" and not cancelled:
                spawn(_notify_failed(build_id, log.lines[-500:]))
            if getattr(log, "gh", None):
                gp, gb, gsha = log.gh
                spawn(github.commit_status(gp, gb, gsha, build_id, "cancelled" if cancelled else status,
                                           lambda line: None))
    return status


async def _notify_failed(build_id: int, lines: list[str]) -> None:
    """Email the people who run Forgia about a failed build (System > Notifications)."""
    def info():
        with SessionLocal() as s:
            bd = s.get(Build, build_id)
            if bd is None:
                return None
            b, p = bd.branch, bd.branch.project
            return {"project": p.name, "branch": b.name, "stage": b.stage, "pid": p.id,
                    "commit": " ".join(x for x in ((bd.commit or "")[:7], bd.message or "") if x)[:200]}
    d = await asyncio.to_thread(info)
    if d:
        await notify.send("build", project=d["project"], branch=d["branch"], stage=d["stage"],
                          commit=d["commit"], reason=notify.last_error(lines),
                          link=f"{notify.console_url()}/#/p/{d['pid']}")


async def _odoo(p, b, cmd: list[str], log: BuildLog) -> tuple[int, int]:
    """Run a one-shot Odoo command; returns (exit code, error lines)."""
    before = log.errors
    log.write("$ " + " ".join(cmd))
    # a test that never ends (e.g. waiting for a page) must not block the branch's queue forever
    limit = settings.test_timeout_minutes * 60 if "--test-enable" in cmd else 0
    extra = {"timeout": limit} if limit > 0 else {}
    rc = await asyncio.to_thread(get_runtime().run_task, names.container(p.name, b.name) + "-task",
                                 odoo.image(p), cmd, odoo.env(), odoo.volumes(p, b), log.threadsafe(), **extra)
    await asyncio.sleep(0)  # let queued log lines land before counting
    return rc, log.errors - before


FAIL_PATTERNS = [
    re.compile(r"Module loading (\w+) failed"),
    re.compile(r'(?:install|load) module "(\w+)"'),
]
LOADING_RE = re.compile(r"Loading module (\w+) \(")
DATAFILE_RE = re.compile(r"(?:while parsing|could not be processed|while loading|in file)\s+\S*?((?:/[\w.-]+)+)")
FRAME_RE = re.compile(r'File "((?:/[\w.-]+)+)"')
ADDONS_FRAME_RE = re.compile(r"odoo\.addons\.(\w+)\.")


def _module_in_path(path: str, candidates: set[str]) -> str | None:
    for part in path.split("/"):
        if part in candidates:
            return part
    return None


def _failed_module(lines: list[str], candidates: set[str]) -> str | None:
    """The repository module responsible for a failed Odoo run, read from its log.
    Most specific evidence first: Odoo naming the module, then the data file it was
    parsing, then the module being loaded, then the deepest traceback frame inside the repo."""
    for pat in FAIL_PATTERNS:
        for line in reversed(lines):
            for m in pat.findall(line):
                if m in candidates:
                    return m
    for line in reversed(lines):  # e.g. "ParseError: while parsing /mnt/extra-addons/<module>/views/x.xml:78"
        for path in DATAFILE_RE.findall(line):
            m = _module_in_path(path, candidates)
            if m:
                return m
    for line in reversed(lines):  # last module Odoo started loading
        m = LOADING_RE.search(line)
        if m and m.group(1) in candidates:
            return m.group(1)
    for line in reversed(lines):  # deepest traceback frame in a repository module
        for path in FRAME_RE.findall(line):
            m = _module_in_path(path, candidates)
            if m:
                return m
    for line in reversed(lines):
        for m in ADDONS_FRAME_RE.findall(line):
            if m in candidates:
                return m
    return None


REASON_RE = re.compile(r"(\w*(?:Error|Exception|Warning)\b:.*|ParseError.*|Missing required.*|Model not found.*"
                      r"|No matching record.*|External ID not found.*)")


SPECIFIC_ERROR_RE = re.compile(r"(External ID not found.*|Missing required.*|Model not found.*|No matching record.*"
                               r"|Field [`'\"]?\w+[`'\"]? does not exist.*|Invalid field.*|has no attribute.*"
                               r"|No module named.*|Element .* cannot be located in parent view.*)")


def _error_reason(lines: list[str]) -> str:
    """The most telling error line of a failed Odoo run, to show in the summary."""
    for rx in (SPECIFIC_ERROR_RE, REASON_RE):
        for line in reversed(lines):
            m = rx.search(line)
            if m and "werkzeug" not in line:
                return m.group(1).strip()[:220]
    return ""


def _dependents(module: str, modules: list[str], repo_dir) -> set[str]:
    deps = {m: set(odoo.read_depends(repo_dir / m) or []) for m in modules}
    out, changed = {module}, True
    while changed:
        changed = False
        for m, d in deps.items():
            if m not in out and d & out:
                out.add(m)
                changed = True
    return out


async def _init_db(p, b, modules: list[str], base_deps: list[str], with_demo: bool, tests: bool,
                   log: BuildLog, repo_dir=None, max_failures: int = 25, test_tags: str = "") -> int:
    """New database in two passes, like a production that grew over time:
    first the Odoo/Enterprise modules the repository needs, then the repository's modules.
    Repository modules that cannot be installed on a fresh database are skipped (with the ones
    that depend on them) and the second pass is retried from a copy of the first."""
    rt, T = get_runtime(), asyncio.to_thread
    db = names.db_name(p.name, b.name)
    if base_deps and modules:
        log.write(f"Passo 1: {len(base_deps)} moduli di Odoo/Enterprise richiesti dalle personalizzazioni")
        rc, _ = await _odoo(p, b, odoo.init_cmd(p, b, base_deps, with_demo=with_demo, tests=False), log)
        if rc != 0:
            return rc
    if not modules:  # only Odoo/Enterprise modules (a development list without repository modules)
        rc, _ = await _odoo(p, b, odoo.init_cmd(p, b, base_deps, with_demo=with_demo,
                                                tests=tests and bool(test_tags), test_tags=test_tags), log)
        return rc
    snapshot = db[:55] + "_pass1"
    have_snapshot = False
    skipped: dict[str, str] = {}
    failures = 0
    todo = list(modules)
    try:
        if repo_dir is not None:
            await T(rt.copy_db, db, snapshot)
            have_snapshot = True
        while True:
            log.write(f"Passo 2: {len(todo)} moduli del repository")
            start = len(log.lines)
            rc, _ = await _odoo(p, b, odoo.init_cmd(p, b, todo, with_demo=with_demo, tests=tests,
                                                    test_tags=test_tags), log)
            if rc == 0 or not have_snapshot:
                break
            if rc == 137:  # killed (time limit, out of memory, stopped by hand): not a module's fault
                log.write("Odoo was stopped (time limit, out of memory or manual stop): "
                          "not retrying by skipping modules")
                break
            if failures >= max_failures:
                log.write(f"Too many modules with errors ({failures}): stopping here")
                break
            bad = _failed_module(log.lines[start:], set(todo))
            if not bad:
                log.write("Cannot tell which module caused the error: stopping here")
                break
            failures += 1
            reason = _error_reason(log.lines[start:])
            drop = _dependents(bad, todo, repo_dir) & set(todo)
            for m in sorted(drop):
                skipped[m] = ("installation error" + (f" -> {reason}" if reason else "")) if m == bad \
                    else f"dipende da {bad}"
            todo = [m for m in todo if m not in drop]
            log.write(f"WARNING: skipping {bad}" + (f" and {len(drop) - 1} modules that depend on it" if len(drop) > 1 else "")
                      + "; riparto dal passo 1 salvato")
            await T(rt.drop_db, db)
            await T(rt.copy_db, snapshot, db)
    finally:
        if have_snapshot:
            await T(rt.drop_db, snapshot)
    if skipped:
        roots = {m: w for m, w in skipped.items() if w.startswith("installation error")}
        log.write(f"SUMMARY: {len(skipped)} modules not installed, because of {len(roots)} modules with errors "
                  "(to be fixed in the repository):")
        for m, why in sorted(roots.items()):
            log.write(f"  * {m}: {why}")
        for root in sorted(roots):
            deps = sorted(m for m, w in skipped.items() if w == f"dipende da {root}")
            if deps:
                log.write(f"  - saltati perche' dipendono da {root}: {', '.join(deps)}")
    return rc


NO_TABLE_RE = re.compile(r"Model ([\w.]+) has no table")


async def _update(p, b, modules: list[str], log: BuildLog) -> int:
    """-u of the repository modules; then, if Odoo reports models without a table (e.g. ai.embedding
    after pgvector was added), also update the modules that define them, which creates the tables."""
    start = len(log.lines)
    rc, _ = await _odoo(p, b, odoo.update_cmd(p, b, modules), log)
    if rc != 0:
        return rc
    missing = sorted({m for line in log.lines[start:] for m in NO_TABLE_RE.findall(line)})
    if not missing:
        return rc
    names_sql = ", ".join("'model_" + m.replace(".", "_") + "'" for m in missing if re.fullmatch(r"[\w.]+", m))
    try:
        rows = await asyncio.to_thread(get_runtime().query, names.db_name(p.name, b.name),
                                       "select distinct module from ir_model_data "
                                       f"where model = 'ir.model' and name in ({names_sql})")
    except Exception as e:  # noqa: BLE001
        log.write(f"WARNING: missing tables for {', '.join(missing)}, cannot find the modules: {e}")
        return rc
    owners = sorted({r[0] for r in rows if r and r[0]} - set(modules))
    if not owners:
        return rc
    log.write(f"Tabelle mancanti per {', '.join(missing)}: aggiorno anche {', '.join(owners)} per crearle")
    rc2, _ = await _odoo(p, b, odoo.update_cmd(p, b, owners), log)
    if rc2 != 0:
        log.errors += 1
        log.write("WARNING: update of " + ", ".join(owners) + " failed: the tables are still to be created")
    return rc


def _set_upgraded(branch_id: int, value: bool) -> None:
    with SessionLocal() as s:
        br = s.get(Branch, branch_id)
        if br:
            br.upgraded_db = value
            s.commit()


def _ever_worked(branch_id: int) -> bool:
    with SessionLocal() as s:
        return s.scalar(select(Build.id).where(Build.branch_id == branch_id,
                                               Build.status.in_(("success", "warning")))) is not None


PROD_WAIT = 3 * 3600  # seconds a staging build waits for a production build to finish


async def _prod_ready(prod, log: BuildLog) -> bool:
    """Staging copies production: wait for a running production build to finish, then copy
    only a production whose last build succeeded (a failed or half-built database is useless)."""
    def state():
        with SessionLocal() as s:
            busy = s.scalar(select(Build.id).where(Build.branch_id == prod.id,
                                                   Build.status.in_(("queued", "running"))))
            last = s.scalar(select(Build.status).where(Build.branch_id == prod.id,
                                                       Build.status.notin_(("queued", "running")))
                            .order_by(Build.id.desc()))
            return busy, last
    deadline, told = time.monotonic() + PROD_WAIT, None
    while True:
        busy, last = await asyncio.to_thread(state)
        if not busy:
            break
        if time.monotonic() > deadline:
            log.write("ERROR: the production build has not finished yet: try again later")
            return False
        if told is None or time.monotonic() - told > 300:
            log.write(f"Waiting for the production build ({prod.name}) to finish before copying it...")
            told = time.monotonic()
        await asyncio.sleep(1 if settings.runtime == "fake" else 15)
    if last is not None and last not in ("success", "warning"):
        log.write(f"ERROR: the latest production build ({prod.name}) failed: staging copies production, "
                  "so that one must be fixed first. Then rebuild staging.")
        return False
    return True


async def start_service(p, b, log: BuildLog) -> bool:
    rt, cname = get_runtime(), names.container(p.name, b.name)
    await asyncio.to_thread(rt.start_service, cname, odoo.image(p), odoo.service_cmd(p, b),
                            odoo.env(), odoo.volumes(p, b), odoo.labels(p, b))
    log.write(f"Service started: {names.url(p.name, b.name, b.stage)}")
    if getattr(b, "slow_ms", 0):
        from . import slowlog
        try:  # a database created or restored by this build does not have its threshold yet
            await asyncio.to_thread(slowlog.apply, names.db_name(p.name, b.name), b.slow_ms)
            log.write(f"Query lente registrate da {b.slow_ms} ms: scheda Query lente")
        except Exception as e:  # noqa: BLE001 - not fatal
            log.write(f"WARNING: slow-query threshold not applied: {e}")
    if odoo.mail_args(p, b):
        log.write("Outgoing emails are caught by the mail catcher (none reach the recipients): Email tab")
    if settings.runtime == "fake":
        return True
    import httpx

    deadline = time.monotonic() + settings.healthcheck_timeout
    async with httpx.AsyncClient(timeout=5) as c:
        while time.monotonic() < deadline:
            try:
                r = await c.get(f"http://{cname}:8069/web/login")
                if r.status_code < 500:
                    log.write("Controllo di salute superato")
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
    log.write("ERROR: Odoo does not answer within the time limit")
    return False


_core_cache: dict[str, set[str]] = {}


async def _core_modules(p, log: BuildLog) -> set[str]:
    """Names of the modules shipped in the Odoo image (community), cached per image."""
    img = odoo.image(p)
    if img not in _core_cache:
        names_found: list[str] = []
        rc = await asyncio.to_thread(
            get_runtime().run_task, names.container(p.name, "core-list"), img,
            ["sh", "-c", f"ls {odoo.BASE_ADDONS}"], {}, {}, names_found.append)
        if rc != 0 or not names_found:
            log.write("List of Odoo modules not available: skipping the dependency check")
            return set()
        _core_cache[img] = {n.strip() for n in names_found if n.strip()}
    return _core_cache[img]


async def _python_requirements(p, src, extra: list[str], log: BuildLog) -> None:
    """Like Odoo.sh: install requirements.txt (and the modules' python deps) in a project image."""
    import hashlib

    req = src / "requirements.txt"
    data = req.read_bytes() if req.is_file() else b""
    if not data.strip() and not extra:
        return
    extra_txt = ("\n".join(extra) + "\n").encode() if extra else b""
    base = odoo.base_image(p)
    rt = get_runtime()
    # the base image id is part of the recipe: after an update of odoo:<version> the image is redone
    base_id = await asyncio.to_thread(rt.image_id, base)
    recipe = data + extra_txt + base.encode() + base_id.encode() + odoo.REQUIREMENTS_SCRIPT.encode()
    tag = f"forgia-{p.name}:{p.odoo_version}-{hashlib.sha1(recipe).hexdigest()[:10]}"
    if not await asyncio.to_thread(rt.image_exists, tag):
        if extra:
            log.write(f"Librerie dichiarate nei moduli: {', '.join(extra)}")
        log.write(f"Preparo l'immagine con le librerie Python: {tag}")
        files = {"Dockerfile": odoo.requirements_dockerfile(base).encode(), "requirements.txt": data,
                 "extra.txt": extra_txt, "install-requirements.sh": odoo.REQUIREMENTS_SCRIPT.encode()}
        await asyncio.to_thread(rt.build_image, tag, files, log.threadsafe())
    else:
        log.write(f"Librerie Python gia' pronte nell'immagine {tag}")
    p.custom_image = tag


async def _restore(p, b, backup_id: int, log: BuildLog) -> None:
    with SessionLocal() as s:
        bk = s.get(Backup, backup_id)
        rel = bk.rel_path
    rt = get_runtime()
    log.write(f"Ripristino del backup {rel}")
    await asyncio.to_thread(rt.restore_db, names.db_name(p.name, b.name), rel + ".dump")
    if settings.runtime != "fake":
        await backups.restore_filestore(p.name, b.name, rel, log.write)


def imports_dir():
    from pathlib import Path
    return Path(settings.data_dir) / "backups" / "imports"


async def _import_odoosh(p, b, file: str, log: BuildLog) -> int:
    """Replace the branch database and files with those of an Odoo.sh backup zip."""
    rt = get_runtime()
    log.write(f"Importazione da Odoo.sh: {file}")
    await _drop_database(p, b, log)
    vols = {**odoo.volumes(p, b), str(imports_dir()): {"bind": "/imports", "mode": "ro"}}
    return await asyncio.to_thread(
        rt.run_task, names.container(p.name, b.name) + "-import", odoo.image(p),
        odoo.import_cmd(f"/imports/{file}", names.db_name(p.name, b.name)), odoo.import_env(), vols,
        log.threadsafe())


async def _modules_and_image(p, b, src, log: BuildLog) -> tuple[list[str], list[str]]:
    """Modules of the repository that can be installed, the modules they need from Odoo, and the
    image with the Python libraries they declare (set on p.custom_image)."""
    modules = odoo.detect_modules(odoo.addons_dir(p, b))
    log.write(f"Modules in the repository: {', '.join(modules) or 'none'}")
    if modules:
        available = await _core_modules(p, log) | odoo.enterprise_modules(p)
        if available:
            modules, skipped = odoo.installable(odoo.addons_dir(p, b), available)
            if skipped:
                log.write(f"WARNING: {len(skipped)} repository modules skipped because of missing dependencies:")
                for m, why in sorted(skipped.items()):
                    log.write(f"  - {m}: {why}")
    # python libraries: requirements.txt + external_dependencies of every module that will be
    # installed, including the Enterprise modules pulled in by the repository's ones
    dirs = [odoo.addons_dir(p, b)] + ([odoo.enterprise_dir(p)] if odoo.enterprise_dir(p) else [])
    closure = odoo.dependency_closure(modules, dirs)
    repo_set = set(modules)
    base_deps = sorted(m for m in closure if m not in repo_set and m != "base")
    extra = sorted({d for folder in dirs for d in odoo.manifest_python_deps(folder, closure)}, key=str.lower)
    await _python_requirements(p, src, extra, log)
    return modules, base_deps


def _dev_selection(p, b, modules: list[str], base_deps: list[str], log: BuildLog) -> tuple[list[str], list[str]]:
    """Development branch set to "only these modules" (like Odoo.sh "Install a list of modules"):
    the listed modules and what they depend on. Repository modules go in the second pass (with their
    tests), Odoo/Enterprise ones in the first."""
    if (getattr(b, "install_mode", "") or "repo") != "list":
        return modules, base_deps
    wanted = [m.strip() for m in (b.install_modules or "").split(",") if m.strip()]
    if not wanted:
        log.write("Module list empty: installing all the repository modules")
        return modules, base_deps
    addons = odoo.addons_dir(p, b)
    dirs = [addons] + ([odoo.enterprise_dir(p)] if odoo.enterprise_dir(p) else [])
    closure = odoo.dependency_closure(wanted, dirs)
    in_repo = set(odoo.detect_modules(addons))
    chosen = [m for m in modules if m in closure]
    left_out = sorted(m for m in closure & in_repo if m not in set(modules))
    deps = sorted(m for m in closure if m not in in_repo and m != "base")
    log.write(f"Moduli scelti per questo branch: {', '.join(wanted)}")
    log.write(f"Installing {len(chosen)} repository modules ({', '.join(chosen) or 'none'}) "
              f"and {len(deps)} Odoo/Enterprise modules ({', '.join(deps) or 'none'})")
    if left_out:
        log.write(f"WARNING: cannot be installed because of missing dependencies: {', '.join(left_out)}")
    return chosen, deps


FAST_TRIGGERS = ("push", "merge")  # builds that update only the modules changed since the last good build


async def _changed_modules(p, b, src, modules: list[str], prev_commit: str | None, sha: str | None,
                           log: BuildLog) -> list[str]:
    """Like Odoo.sh after a push: only the repository modules whose files changed since the last
    successful build (Odoo also updates the installed modules that depend on them). When the
    difference cannot be computed, all of them, as before."""
    paths = await gitops.changed_paths(p, src, prev_commit, sha, log.write)
    if paths is None:
        log.write("Updating all modules: cannot compare the code with the last successful build")
        return modules
    since = (prev_commit or "")[:7]
    touched = odoo.modules_touched(src, odoo.addons_dir(p, b), paths, modules)
    if touched:
        log.write(f"Modifiche dal commit {since}: aggiorno solo {len(touched)} moduli su {len(modules)} "
                  f"({', '.join(touched)}); Odoo aggiorna anche i moduli installati che ne dipendono")
    else:
        log.write(f"No module changed since commit {since} ({len(paths)} files changed outside the modules): "
                  "no update, restart only")
    return touched


async def _revive(p, b, log: BuildLog) -> str:
    """Start a branch again from the database and files it already has, without touching them
    (after a standby server is promoted): same code, same image recipe, no update, no backup."""
    rt = get_runtime()
    db = names.db_name(p.name, b.name)
    if not await asyncio.to_thread(rt.db_exists, db):
        log.write(f"Database {db} not found on this server: nothing to restart (rebuild the branch)")
        return "failed"
    src = names.src_dir(p.name, b.name)
    await _modules_and_image(p, b, src, log)
    try:
        await backups.fix_filestore_owner(p.name, b.name)
    except Exception as e:  # noqa: BLE001
        log.write(f"WARNING: cannot fix the permissions of the attachment files: {e}")
    if not await start_service(p, b, log):
        return "failed"
    return "warning" if log.errors else "success"


async def _pipeline(build_id: int, log: BuildLog, restore_backup_id: int | None, reset_db: bool = False,
                    import_file: str | None = None, upgrade_contract: str | None = None,
                    upgrade_target: str | None = None) -> str:
    rt, T = get_runtime(), asyncio.to_thread
    with SessionLocal() as s:
        bd = s.get(Build, build_id)
        b, p = snapshot(bd.branch), snapshot(bd.branch.project)
        odoo.apply_branch(p, b)
        commit, trigger = bd.commit, bd.trigger
        prev_commit = s.scalar(select(Build.commit).where(
            Build.branch_id == b.id, Build.status.in_(("success", "warning")), Build.id < build_id
        ).order_by(Build.id.desc()))
        ever_worked = s.scalar(select(Build.id).where(
            Build.branch_id == b.id, Build.status.in_(("success", "warning")), Build.id < build_id)) is not None
        # did Forgia itself remove the database on purpose, after the last time it worked?
        last_ok = s.scalar(select(func.max(Build.id)).where(
            Build.branch_id == b.id, Build.status.in_(("success", "warning")), Build.id < build_id)) or 0
        dropped_on_purpose = s.scalar(select(Build.id).where(
            Build.branch_id == b.id, Build.id > last_ok, Build.id < build_id,
            Build.log.contains(DROPPED))) is not None
        prod = next((snapshot(x) for x in bd.branch.project.branches if x.stage == "prod"), None)

    old_version = p.odoo_version
    upgrade_prod = bool(upgrade_target) and b.stage == "prod"
    if upgrade_prod:
        p.odoo_version = upgrade_target   # image, Enterprise and modules of the new version from here on
    db, cname = names.db_name(p.name, b.name), names.container(p.name, b.name)
    log.write(f"Progetto {p.name} · branch {b.name} ({b.stage}) · Odoo {p.odoo_version} {p.edition}")
    if b.stage == "dev" and getattr(b, "odoo_version", ""):
        log.write(f"Versione di Odoo scelta per questo branch: {p.odoo_version}")
    if odoo.pin_active(b):
        until = odoo.pin_until(b).strftime("%d/%m/%Y")
        log.write(f"Revisione di Odoo bloccata fino al {until}: {b.pin_image}"
                  + (f", Enterprise {b.pin_enterprise}" if b.pin_enterprise else ""))
    if p.edition == "enterprise" and settings.enterprise_dir and (b.stage == "dev" or upgrade_prod) \
            and not (odoo.enterprise_dir(p) / "web_enterprise").is_dir():
        raise RuntimeError(f"mancano i moduli Enterprise {p.odoo_version}: scaricali in Sistema > Aggiornamenti Odoo")
    await T(rt.ensure_network)

    src = names.src_dir(p.name, b.name)
    await ide.close_for_build(p, b, log.write)
    sha, author, subject = await gitops.checkout(p, b.name, src, commit, log.write)
    with SessionLocal() as s:
        bd = s.get(Build, build_id)
        bd.commit = sha or bd.commit
        bd.author = bd.author or author
        bd.message = bd.message or subject
        s.commit()
    if sha and github.wants_status(p) and await github.commit_status(p, b, sha, build_id, "running", log.write):
        log.gh = (p, b, sha)  # run_build writes the final result
    modules, base_deps = await _modules_and_image(p, b, src, log)

    await T(rt.stop, cname)
    try:  # files must belong to Odoo, whatever touched them before (copies, restores, older Forgia)
        await backups.fix_filestore_owner(p.name, b.name)
    except Exception as e:  # noqa: BLE001 - not fatal: Odoo will say what it cannot write
        log.write(f"WARNING: cannot fix the permissions of the attachment files: {e}")
    rc, pre_backup, fresh = 0, None, False
    if reset_db and not restore_backup_id:
        log.write("Richiesto: ricreare il database da zero")
        if b.stage == "prod" and await T(rt.db_exists, db):
            await backups.backup(p.id, p.name, b.name, "pre-deploy", log.write)
        await _drop_database(p, b, log)
    if (reset_db or upgrade_contract is not None) and getattr(b, "upgraded_db", False):
        b.upgraded_db = False
        await T(_set_upgraded, b.id, False)

    if upgrade_prod:
        return await _upgrade_production(p, b, build_id, old_version, upgrade_contract, modules, src,
                                         prev_commit, sha, log)

    dev_mode = (getattr(b, "dev_db", "") or "new") if b.stage == "dev" else ""
    if dev_mode == "prod" and getattr(b, "odoo_version", ""):
        log.write("WARNING: the production copy does not run on a different Odoo version: new database "
                  "(to bring the data over use the upgrade, 5.13)")
        dev_mode = "new"

    if upgrade_contract is not None:
        if not prod:
            raise RuntimeError("the project has no production to migrate")
        await _drop_database(p, b, log)
        fresh = True  # until the upgraded database is in place and neutralized
        rc = await upgrade.migrate(p, b, prod, build_id, upgrade_contract, log.write)
        if rc == 0:
            log.write("Neutralization: this migrated copy must not send emails or run "
                      "scheduled actions or payments")
            rc, _ = await _odoo(p, b, odoo.neutralize_cmd(p, b), log)
        if rc == 0:
            fresh = False
            await T(_set_upgraded, b.id, True)
            if modules:
                urc = await _update(p, b, modules, log)
                if urc != 0:
                    log.errors += 1
                    log.write(f"WARNING: the repository modules do not update on Odoo {p.odoo_version}: "
                              "fix them and push, the next builds will retry them on this migrated database")

    elif import_file:
        fresh = True  # a half-imported database is useless: dropped if the import fails
        rc = await _import_odoosh(p, b, import_file, log)
        if rc == 0:
            log.write("Neutralization: production on Odoo.sh is still active, this copy must not "
                      "send emails or run scheduled actions or payments")
            rc, _ = await _odoo(p, b, odoo.neutralize_cmd(p, b), log)
        if rc == 0 and modules:
            fresh = False  # from here on the data is there: keep it even if the update fails
            urc = await _update(p, b, modules, log)
            if urc != 0:
                log.errors += 1
                log.write("WARNING: update of the modules to the repository code failed: "
                          "the instance starts with the imported data as they are")

    elif restore_backup_id:
        await _restore(p, b, restore_backup_id, log)
        if b.stage != "prod":
            rc, _ = await _odoo(p, b, odoo.neutralize_cmd(p, b), log)
        if rc == 0 and modules:
            rc = await _update(p, b, modules, log)

    elif b.stage == "dev" and getattr(b, "upgraded_db", False) and await T(rt.db_exists, db):
        log.write("Sviluppo: database migrato dal servizio di Odoo, lo tengo e aggiorno i moduli")
        if modules:
            urc = await _update(p, b, modules, log)
            if urc != 0:
                log.errors += 1
                log.write(f"WARNING: the repository modules do not update on Odoo {p.odoo_version}: "
                          "the instance starts with the migrated database as it is")

    elif b.stage == "dev" and dev_mode in ("keep", "prod") and not (dev_mode == "prod" and b.refresh_from_prod) \
            and await T(rt.db_exists, db):
        log.write("Sviluppo: database mantenuto tra le build, aggiorno i moduli"
                  + (" (copy of production)" if dev_mode == "prod" else ""))
        if {"on": True, "off": False}.get(b.test_mode or "project", p.run_tests):
            log.write("Tests not run: they only run on a new database (Recreate database from scratch)")
        if modules and trigger in FAST_TRIGGERS:
            modules = await _changed_modules(p, b, src, modules, prev_commit, sha, log)
        if modules:
            rc = await _update(p, b, modules, log)

    elif b.stage == "dev" and dev_mode != "prod":
        log.write("Sviluppo: nuovo database con dati dimostrativi")
        for n in _instance_containers(p, b):
            await T(rt.remove, n)
        await T(rt.drop_db, db)
        await T(rt.remove_volume, names.volume(p.name, b.name))
        modules, base_deps = _dev_selection(p, b, modules, base_deps, log)
        tests = {"on": True, "off": False}.get(b.test_mode or "project", p.run_tests)
        if not tests:
            log.write("Tests disabled for this branch" if b.test_mode == "off" else "Tests disabled in the project")
        elif b.test_tags:
            log.write(f"Test con i test tag del branch: {b.test_tags}")
        rc = await _init_db(p, b, modules, base_deps, with_demo=True, tests=tests, log=log,
                            repo_dir=odoo.addons_dir(p, b), test_tags=b.test_tags or "")

    elif b.stage in ("staging", "dev"):  # staging, or development starting from a copy of production
        copied = False
        label = "Staging" if b.stage == "staging" else "Sviluppo"
        if b.refresh_from_prod or not await T(rt.db_exists, db):
            copied = True
            if prod and not await _prod_ready(prod, log):
                return "failed"
            if prod and await T(_ever_worked, prod.id) and not await T(rt.db_exists, names.db_name(p.name, prod.name)):
                log.write(f"ERROR: the production database ({prod.name}) cannot be found even though production "
                          "has already worked: not creating an empty copy. Check System > Space.")
                return "failed"
            if prod and await T(rt.db_exists, names.db_name(p.name, prod.name)):
                log.write(f"{label}: copia del database di produzione ({prod.name})")
                await T(rt.copy_db, names.db_name(p.name, prod.name), db)
                if settings.runtime != "fake":
                    await backups.copy_filestore(p.name, prod.name, p.name, b.name, log.write)
                rc, _ = await _odoo(p, b, odoo.neutralize_cmd(p, b), log)
            else:
                log.write(f"{label}: no production to copy, new database")
                fresh = True
                rc = await _init_db(p, b, modules, base_deps, with_demo=b.stage == "dev", tests=False, log=log,
                            repo_dir=odoo.addons_dir(p, b))
            if rc == 0:  # keep the request for a fresh copy until a copy actually worked
                with SessionLocal() as s:
                    s.get(Branch, b.id).refresh_from_prod = False
                    s.commit()
        if rc == 0 and modules:
            if not copied and trigger in FAST_TRIGGERS:
                modules = await _changed_modules(p, b, src, modules, prev_commit, sha, log)
            if modules:
                rc = await _update(p, b, modules, log)

    else:  # prod
        if not ever_worked and await T(rt.db_exists, db):
            # never had a successful build: this database is what an interrupted or failed
            # first install left behind, not real data. Keep a copy anyway, then start over.
            log.write("Production: the existing database never worked (installation interrupted): "
                      "saving a copy of it and recreating it from scratch")
            await backups.backup(p.id, p.name, b.name, "pre-deploy", log.write)
            await _drop_database(p, b, log)
        if ever_worked and not reset_db and not dropped_on_purpose and not await T(rt.db_exists, db):
            # production worked before: a missing database means something is wrong (Postgres not
            # answering, a restore gone astray...). Never paper over it with a fresh empty one.
            log.write("ERROR: the production database cannot be found, but this production has already worked. "
                      "Stopping without touching anything: check System > Space and the forgia-postgres logs. "
                      "If you really want to start over from an empty database use 'Recreate database from scratch'.")
            return "failed"
        if not await T(rt.db_exists, db):
            log.write("Produzione: creazione del database")
            fresh = True
            rc = await _init_db(p, b, modules, base_deps, with_demo=False, tests=False, log=log,
                            repo_dir=odoo.addons_dir(p, b))
        else:
            pre_backup = await backups.backup(p.id, p.name, b.name, "pre-deploy", log.write)
            if modules and trigger in FAST_TRIGGERS:
                modules = await _changed_modules(p, b, src, modules, prev_commit, sha, log)
            if modules:
                rc = await _update(p, b, modules, log)

    if rc != 0:
        log.write(f"ERROR: Odoo exited with code {rc}")
        if fresh:
            log.write("Il database appena creato e' incompleto: lo rimuovo, la prossima build ripartira' da zero")
            await _drop_database(p, b, log)
        if b.stage == "prod" and pre_backup:
            log.write("Rollback: restoring the backup and the previous version")
            await _restore(p, b, pre_backup, log)
            if prev_commit:
                await gitops.checkout(p, b.name, src, prev_commit, log.write)
            await start_service(p, b, log)
        return "failed"

    if not await start_service(p, b, log):
        return "failed"
    return "warning" if log.errors else "success"


# ---------- the real upgrade of production (after a successful test on a development branch) ----------
async def _upgrade_production(p, b, build_id: int, old_version: str, contract: str | None, modules: list[str],
                              src, prev_commit: str | None, sha: str | None, log: BuildLog) -> str:
    """Production is already stopped (the site is down) and its checkout is the tested branch's code.
    Safety backup, Odoo's service in production mode on the database as it is now, the upgraded database
    swapped in, the repository's modules updated on the new version, then production starts again on it
    and its branch on GitHub moves to the tested commit. If anything fails before the end, production
    goes back as it was: same database, same Odoo version, same code; GitHub is not touched."""
    rt, T = get_runtime(), asyncio.to_thread
    db = names.db_name(p.name, b.name)
    old = upgrade.old_db_name(db)
    target = p.odoo_version
    log.write(f"Production upgrade from Odoo {old_version} to Odoo {target}: the site stays down until the end")
    if not await T(rt.db_exists, db):
        log.write("ERROR: the production database cannot be found: nothing to migrate")
        return await _back_to_old(p, b, old_version, src, prev_commit, log)
    swapped = False
    try:
        await backups.backup(p.id, p.name, b.name, "pre-upgrade", log.write)
        new = await upgrade.migrate_production(p, b, build_id, contract, log.write)
        if not new:
            return await _back_to_old(p, b, old_version, src, prev_commit, log)
        await T(rt.drop_db, old)
        await T(rt.rename_db, db, old)
        await T(rt.rename_db, new, db)
        swapped = True
        log.write(f"Database migrated in place; the one on Odoo {old_version} is kept aside until the migration finishes")
        if modules:
            rc = await _update(p, b, modules, log)
            if rc != 0:
                log.write(f"ERROR: the repository modules do not update on Odoo {target}")
                return await _back_to_old(p, b, old_version, src, prev_commit, log, swapped=True)
        if not await start_service(p, b, log):
            return await _back_to_old(p, b, old_version, src, prev_commit, log, swapped=True)
    except Exception as e:  # noqa: BLE001
        log.write(f"ERROR: {e}")
        return await _back_to_old(p, b, old_version, src, prev_commit, log, swapped=swapped)
    await T(_upgraded_project, p.id, b.id, target)
    log.write(f"Produzione migrata a Odoo {target}")
    await T(rt.drop_db, old)
    if p.repo and sha:
        await _move_github_branch(p, b, sha, log)
    return "warning" if log.errors else "success"


async def _back_to_old(p, b, old_version: str, src, prev_commit: str | None, log: BuildLog,
                       swapped: bool = False) -> str:
    """Production as it was before the upgrade: its database, its Odoo version, its code."""
    rt, T = get_runtime(), asyncio.to_thread
    db = names.db_name(p.name, b.name)
    log.write(f"Ritorno indietro: la produzione riparte su Odoo {old_version} com'era prima")
    try:
        await T(rt.stop, names.container(p.name, b.name))
        if swapped:
            await T(rt.drop_db, db)
            await T(rt.rename_db, upgrade.old_db_name(db), db)
        await T(rt.drop_db, upgrade.new_db_name(db))
        p.odoo_version, p.custom_image = old_version, None
        if prev_commit:
            await gitops.checkout(p, b.name, src, prev_commit, log.write)
        await _modules_and_image(p, b, src, log)
        await start_service(p, b, log)
    except Exception as e:  # noqa: BLE001
        log.write(f"ERROR during the rollback: {e}. The backup taken before the migration is in the Backup tab")
    log.write("Production upgrade failed: nothing changed on GitHub")
    return "failed"


def _upgraded_project(project_id: int, branch_id: int, target: str) -> None:
    """After the upgrade: the project runs the new version. Staging copies production again at its
    next build; development branches that chose this version now just follow the project."""
    with SessionLocal() as s:
        p = s.get(Project, project_id)
        p.odoo_version = target
        for x in p.branches:
            if x.stage == "staging":
                x.refresh_from_prod = True
            elif x.stage == "dev":
                if x.odoo_version == target:
                    x.odoo_version, x.pin_image, x.pin_enterprise, x.pinned_at = "", "", "", None
                if (x.dev_db or "new") == "prod":
                    x.refresh_from_prod = True
        s.commit()


async def _move_github_branch(p, b, sha: str, log: BuildLog) -> None:
    """Production's branch on GitHub moves (fast-forward) to the commit that was tested and deployed."""
    code, data = await github.call(p.git_token, "PATCH", f"/repos/{p.repo}/git/refs/heads/{b.name}",
                                   {"sha": sha, "force": False})
    if code == 200:
        log.write(f"GitHub: il branch {b.name} ora punta al commit migrato {sha[:7]}")
    else:
        log.errors += 1
        msg = (data or {}).get("message", "") if isinstance(data, dict) else ""
        log.write(f"WARNING: GitHub did not move the branch {b.name} to commit {sha[:7]} (response {code}"
                  f"{': ' + msg[:120] if msg else ''}): merge the tested branch yourself before the next push")


# ---------- renaming a branch (e.g. after renaming it on GitHub) ----------
def track(branch_id: int, task: asyncio.Task) -> None:
    _tasks[branch_id].add(task)
    task.add_done_callback(lambda t: _tasks[branch_id].discard(t))


def busy(branch_id: int) -> bool:
    return any(not t.done() for t in _tasks.get(branch_id, ()))


async def run_rename(build_id: int, new: str) -> str:
    """Move a branch's instance to a new name: safety backup, database renamed, files copied,
    history and backups relabelled; then a normal build starts the instance on the new name."""
    with SessionLocal() as s:
        branch_id = s.get(Build, build_id).branch_id
    touched, status = False, "failed"
    async with _locks[branch_id]:
        log = BuildLog(build_id)
        ACTIVE[build_id] = log
        log.save(status="running", started_at=utcnow())
        flusher = spawn(log.flush_loop())
        try:
            touched = await _rename(build_id, new, log)
            status = "success"
        except _Touched as e:
            touched = True
            log.write(f"ERROR: {e.__cause__ or e}")
        except Exception as e:  # noqa: BLE001
            log.write(f"ERROR: {e}")
        finally:
            flusher.cancel()
            log.write(f"Build finished: {status}")
            log.save(status=status, finished_at=utcnow())
            ACTIVE.pop(build_id, None)
            bus.publish(log.channel, END)
    if touched:  # the instance was stopped: start it again (on the new name, or the old one if it failed)
        with SessionLocal() as s:
            b = s.get(Branch, branch_id)
            if b is not None:
                queue_build(s, b, "manual", message=f"avvio come {b.name}" if status == "success"
                                 else "riavvio dopo una rinomina non riuscita")
    return status


class _Touched(RuntimeError):
    """A failure after the instance was stopped (it has to be started again)."""


async def _rename(build_id: int, new: str, log: BuildLog) -> bool:
    rt, T = get_runtime(), asyncio.to_thread
    with SessionLocal() as s:
        bd = s.get(Build, build_id)
        b, p = snapshot(bd.branch), snapshot(bd.branch.project)
        odoo.apply_branch(p, b)
        # same commit as the last good build: a later failed deploy rolls back to it as before
        bd.commit = s.scalar(select(Build.commit).where(
            Build.branch_id == b.id, Build.status.in_(("success", "warning")), Build.id < build_id
        ).order_by(Build.id.desc()))
        s.commit()
    old = b.name
    old_db, new_db = names.db_name(p.name, old), names.db_name(p.name, new)
    log.write(f"Rinomina del branch {old} in {new} (progetto {p.name})")
    if not await gitops.branch_exists(p, new):
        raise RuntimeError(f"on GitHub ({p.repo}) there is no branch {new}: rename or create it there first")
    if await T(rt.db_exists, new_db):
        raise RuntimeError(f"esiste gia' un database {new_db}")
    had_db = await T(rt.db_exists, old_db)
    if had_db:
        log.write("Safety backup before the rename")
        await backups.backup(p.id, p.name, old, "pre-rename", log.threadsafe())
    cname = names.container(p.name, old)
    log.write("Fermo l'istanza")
    try:
        for n in (cname, cname + "-task", cname + "-fs", cname + "-ide"):
            await T(rt.remove, n)
        if had_db:
            log.write(f"Database: {old_db} -> {new_db}")
            await T(rt.rename_db, old_db, new_db)
            try:
                log.write("Copio i file allegati sul nuovo nome")
                await backups.copy_filestore(p.name, old, p.name, new, log.threadsafe())
            except Exception:
                log.write("Copy failed: restoring the database under its previous name")
                await T(rt.rename_db, new_db, old_db)
                raise
        with SessionLocal() as s:
            s.get(Branch, b.id).name = new
            for bk in s.scalars(select(Backup).where(Backup.project_id == p.id, Backup.branch_name == old)):
                bk.branch_name = new
            s.commit()
    except Exception as e:
        raise _Touched(str(e)) from e
    # the old name's leftovers: files (already copied) and sources (the next build clones the new branch)
    for what, fn, arg in (("file", rt.remove_volume, names.volume(p.name, old)),
                          ("sorgenti", shutil.rmtree, names.src_dir(p.name, old))):
        try:
            await T(fn, arg)
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            log.write(f"Warning: {what} of the old name not removed ({e}); you will find them in System > Cleanup")
    log.write(f"Rename completed: the branch is now called {new}")
    return True
