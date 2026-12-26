# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""How Odoo containers are described: image, env, volumes, command lines, Traefik labels."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import names
from .config import settings
from .models import Branch, Project

BASE_ADDONS = "/usr/lib/python3/dist-packages/odoo/addons"


def major(version: str) -> int:
    return int(version.split(".")[0])


PIN_DAYS = 90   # like Odoo.sh: a pinned revision lasts three months, then the branch follows updates again


def branch_version(p, b) -> str:
    """The Odoo version a branch runs: its own on a development branch that chose one, else the project's."""
    v = getattr(b, "odoo_version", "") or ""
    return v if v and b.stage == "dev" else p.odoo_version


def pin_until(b) -> datetime | None:
    at = getattr(b, "pinned_at", None)
    return at + timedelta(days=PIN_DAYS) if at and getattr(b, "pin_image", "") else None


def pin_active(b, now: datetime | None = None) -> bool:
    until = pin_until(b)
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    return bool(until and b.stage == "dev" and now < until)


def apply_branch(p, b):
    """On a build's snapshot of the project: the version and pinned revision of this branch."""
    p.odoo_version = branch_version(p, b)
    if pin_active(b):
        p.base_image = b.pin_image
        p.enterprise_release = b.pin_enterprise or None
    return p


def base_image(p) -> str:
    return getattr(p, "base_image", None) or f"{settings.odoo_image}:{p.odoo_version}"


def image(p: Project) -> str:
    # set by the builder when the repository has a requirements.txt
    return getattr(p, "custom_image", None) or base_image(p)


def _ent(p) -> Path:
    return Path(settings.enterprise_dir) / (getattr(p, "enterprise_release", None) or p.odoo_version)


REQUIREMENTS_SCRIPT = r"""#!/bin/sh
# Installs Python libraries in the official Odoo image (Ubuntu):
#  - /tmp/requirements.txt: the repository's file, must install
#  - /tmp/extra.txt: external_dependencies declared in the modules' manifests, best effort
# Adds pip/git when missing and replaces packages that pip cannot uninstall because Ubuntu
# installed them (no RECORD file).
set -e
NEED=""
python3 -m pip --version >/dev/null 2>&1 || NEED="$NEED python3-pip"
if grep -qi 'git+' /tmp/requirements.txt /tmp/extra.txt 2>/dev/null && ! command -v git >/dev/null; then NEED="$NEED git"; fi
if [ -n "$NEED" ]; then
  apt-get update && apt-get install -y --no-install-recommends $NEED && rm -rf /var/lib/apt/lists/*
fi
PIP="python3 -m pip install --no-cache-dir --break-system-packages"
pipinstall() {
  i=0
  while :; do
    if $PIP "$@" 2>/tmp/pip.err; then cat /tmp/pip.err >&2; return 0; fi
    cat /tmp/pip.err >&2
    PKG=$(sed -n 's/.*Cannot uninstall \([A-Za-z0-9_.-]*\).*/\1/p' /tmp/pip.err | head -1)
    i=$((i+1))
    if [ -z "$PKG" ] || [ $i -gt 15 ]; then return 1; fi
    echo ">>> $PKG installato da Ubuntu: lo sostituisco con la versione di pip"
    $PIP --ignore-installed --no-deps "$PKG"
  done
}
if [ -s /tmp/requirements.txt ]; then pipinstall -r /tmp/requirements.txt; fi
if [ -s /tmp/extra.txt ]; then
  while read -r PKG; do
    [ -n "$PKG" ] || continue
    if python3 -c "import importlib.metadata as m, sys; m.version(sys.argv[1])" "$PKG" 2>/dev/null; then continue; fi
    echo ">>> Dipendenza dichiarata nei moduli: $PKG"
    pipinstall "$PKG" || echo ">>> WARNING: $PKG not installed, the modules that use it will not install"
  done < /tmp/extra.txt
fi
"""


def manifest_python_deps(path: Path, only: set[str] | None = None) -> list[str]:
    """Python libraries listed in external_dependencies of the modules' manifests
    (all modules in path, or only those named in `only`)."""
    import ast

    deps: set[str] = set()
    for name, m in module_paths(path).items():
        if only is not None and name not in only:
            continue
        f = m / "__manifest__.py"
        try:
            data = ast.literal_eval(f.read_text(encoding="utf-8"))
            for d in (data.get("external_dependencies") or {}).get("python") or []:
                if isinstance(d, str) and d.strip():
                    deps.add(d.strip())
        except (ValueError, SyntaxError, AttributeError):
            continue
    return sorted(deps, key=str.lower)


def requirements_dockerfile(base: str) -> str:
    return (f"FROM {base}\nUSER root\nCOPY requirements.txt extra.txt install-requirements.sh /tmp/\n"
            "RUN sh /tmp/install-requirements.sh\nUSER odoo\n")


def env() -> dict:
    # Variables read by the entrypoint of the official odoo image
    return {"HOST": settings.pg_container, "USER": settings.pg_user, "PASSWORD": settings.pg_password}


def addons_dir(p: Project, b: Branch) -> Path:
    src = names.src_dir(p.name, b.name)
    return src / p.addons_subdir if p.addons_subdir else src


def volumes(p: Project, b: Branch) -> dict:
    v = {str(addons_dir(p, b)): {"bind": "/mnt/extra-addons", "mode": "ro"},
         names.volume(p.name, b.name): {"bind": "/var/lib/odoo", "mode": "rw"}}
    if p.edition == "enterprise" and settings.enterprise_dir:
        # the concrete release, not the "19.0" link: a running instance keeps its release when
        # Enterprise is updated, and cleanup can tell which releases are still mounted
        v[str(_ent(p).resolve())] = {"bind": "/mnt/enterprise", "mode": "ro"}
    return v


def base_args(p: Project, b: Branch) -> list[str]:
    db = names.db_name(p.name, b.name)
    args = ["-d", db, "--db-filter", f"^{db}$"]
    # modules kept one folder deeper (e.g. an unzipped "module-19.0.1.0/module") are found too
    repo = ["/mnt/extra-addons", *(f"/mnt/extra-addons/{d.name}" for d in nested_roots(addons_dir(p, b)))]
    if p.edition == "enterprise" and settings.enterprise_dir:
        args += ["--addons-path", ",".join(["/mnt/enterprise", *repo, BASE_ADDONS])]
    elif len(repo) > 1:
        args += ["--addons-path", ",".join([*repo, BASE_ADDONS])]
    return args


def demo_args(p: Project, with_demo: bool) -> list[str]:
    # From Odoo 19 demo data is opt-in (--with-demo); before it was opt-out.
    if major(p.odoo_version) >= 19:
        return ["--with-demo"] if with_demo else []
    return [] if with_demo else ["--without-demo=all"]


def mail_tag(p: Project, b: Branch) -> str:
    """Name under which the mail catcher files this branch's mail (the SMTP user Odoo signs in with)."""
    return names.container(p.name, b.name)


def mail_args(p: Project, b: Branch) -> list[str]:
    """Outside production Odoo's default outgoing server is the mail catcher: neutralization turns off
    the copied mail servers, so everything falls back to this one and nobody gets a real email.
    Production keeps its own servers and sends for real."""
    if b.stage == "prod" or not settings.mail_catcher:
        return []
    return ["--smtp", settings.mail_catcher, "--smtp-port", str(settings.mail_catcher_smtp_port),
            "--smtp-user", mail_tag(p, b), "--smtp-password", "forgia"]


def init_cmd(p: Project, b: Branch, modules: list[str], with_demo: bool, tests: bool,
             test_tags: str = "") -> list[str]:
    """Odoo command that installs `modules` in a new database. With tests: the tests of those modules
    (--test-tags /module,...) or, when given, the branch's own test tags (as on Odoo.sh)."""
    with_tests = tests and (bool(modules) or bool(test_tags))
    # with tests the web server stays on, as on Odoo.sh: browser tests need it, and so do PDF reports
    # (wkhtmltopdf downloads styles and images from Odoo and waits forever when nobody answers)
    cmd = ["odoo", *base_args(p, b), "-i", ",".join(["base", *modules]),
           *demo_args(p, with_demo), *mail_args(p, b), "--stop-after-init", *([] if with_tests else ["--no-http"])]
    langs = ",".join(x.strip() for x in settings.languages.split(",") if x.strip())
    if langs:
        cmd += [f"--load-language={langs}"]
    if with_tests:
        cmd += ["--test-enable", "--test-tags", test_tags or ",".join(f"/{m}" for m in modules)]
    return cmd


def update_cmd(p: Project, b: Branch, modules: list[str]) -> list[str]:
    return ["odoo", *base_args(p, b), "-u", ",".join(modules), *mail_args(p, b), "--stop-after-init", "--no-http"]


def neutralize_cmd(p: Project, b: Branch) -> list[str]:
    # Disables outgoing mail servers, crons, payment providers... on non-production copies:
    # from then on mail goes to the mail catcher (mail_args)
    return ["odoo", "neutralize", *base_args(p, b)]


def workers(b: Branch) -> int:
    """Odoo worker processes of a branch (0: a single threaded process)."""
    if b.stage == "prod":
        return max(0, settings.prod_workers)
    n = settings.staging_workers if b.stage == "staging" else settings.dev_workers
    return min(2, max(0, settings.prod_workers)) if n < 0 else n


def service_cmd(p: Project, b: Branch) -> list[str]:
    cmd = ["odoo", *base_args(p, b), *mail_args(p, b), "--proxy-mode", "--no-database-list"]
    n = workers(b)
    if n:
        cmd += ["--workers", str(n), "--max-cron-threads", "1"]
        if b.stage != "prod" and settings.worker_memory_mb > 0:
            soft = settings.worker_memory_mb * 1024 * 1024
            cmd += ["--limit-memory-soft", str(soft), "--limit-memory-hard", str(soft + soft // 2)]
    return cmd


def labels(p: Project, b: Branch) -> dict:
    """Traefik routing of a branch: its Forgia address and its custom domains (each one gets its own
    certificate from the resolver, e.g. Let's Encrypt, when the installation has one)."""
    n = names.container(p.name, b.name)
    hosts = [names.hostname(p.name, b.name, b.stage), *names.domain_list(getattr(b, "domains", ""))]
    host_rule = " || ".join(f"Host(`{h}`)" for h in hosts)
    ep = "websecure" if settings.cert_resolver else "web"
    lab = {"traefik.enable": "true", "traefik.docker.network": settings.network,
           "forgia.project": p.name, "forgia.branch": b.name, "forgia.stage": b.stage}

    def router(rid: str, rule: str, port: int) -> None:
        lab[f"traefik.http.routers.{rid}.rule"] = rule
        lab[f"traefik.http.routers.{rid}.entrypoints"] = ep
        lab[f"traefik.http.routers.{rid}.service"] = rid
        lab[f"traefik.http.services.{rid}.loadbalancer.server.port"] = str(port)
        if settings.cert_resolver == "self":  # Traefik's own certificate (non-standard ports)
            lab[f"traefik.http.routers.{rid}.tls"] = "true"
        elif settings.cert_resolver:
            lab[f"traefik.http.routers.{rid}.tls.certresolver"] = settings.cert_resolver

    router(n, host_rule if len(hosts) == 1 else f"({host_rule})", 8069)
    if workers(b):
        # With workers, the websocket / bus runs on the gevent port
        router(f"{n}-ws", f"({host_rule}) && PathPrefix(`/websocket`)", 8072)
    return lab


def read_depends(module_dir: Path) -> list[str] | None:
    import ast

    try:
        data = ast.literal_eval((module_dir / "__manifest__.py").read_text(encoding="utf-8"))
        if not data.get("installable", True):
            return None
        return [d for d in data.get("depends", []) if isinstance(d, str)]
    except (OSError, ValueError, SyntaxError, AttributeError):
        return None


def installable(repo_dir: Path, other_available: set[str]) -> tuple[list[str], dict[str, str]]:
    """Repo modules whose dependencies (recursively) are all available.

    other_available: module names provided by Odoo itself and by Enterprise.
    Returns (installable modules, {skipped module: reason})."""
    deps: dict[str, list[str] | None] = {m: read_depends(d) for m, d in module_paths(repo_dir).items()}
    skipped: dict[str, str] = {m: "not installable (manifest)" for m, d in deps.items() if d is None}
    changed = True
    while changed:
        changed = False
        for m, d in deps.items():
            if m in skipped or d is None:
                continue
            for dep in d:
                if dep in skipped:
                    skipped[m] = f"depends on {dep}, saltato"
                elif dep not in deps and dep not in other_available:
                    skipped[m] = f"manca il modulo {dep}"
                else:
                    continue
                changed = True
                break
    return sorted(m for m in deps if m not in skipped), skipped


def dependency_closure(start: list[str], dirs: list[Path]) -> set[str]:
    """All modules reachable from `start` through `depends`, among those found in dirs."""
    seen: set[str] = set()
    todo = list(start)
    found_in = [module_paths(d) for d in dirs]  # read each folder once, not once per module
    while todo:
        m = todo.pop()
        if m in seen:
            continue
        seen.add(m)
        for paths in found_in:
            found = paths.get(m)
            if found:
                todo.extend(read_depends(found) or [])
                break
    return seen


def enterprise_dir(p: Project) -> Path | None:
    if p.edition != "enterprise" or not settings.enterprise_dir:
        return None
    return _ent(p)


def enterprise_modules(p: Project) -> set[str]:
    if p.edition != "enterprise" or not settings.enterprise_dir:
        return set()
    return set(detect_modules(_ent(p)))


def nested_roots(path: Path) -> list[Path]:
    """First-level folders that are not modules but hold modules, such as an unzipped
    "eq_sale_mrp_status-19.0.1.0/eq_sale_mrp_status" or a submodule with several modules.
    Odoo only looks one level down an addons path, so each one becomes an addons path too."""
    if not path.is_dir():
        return []
    return sorted((d for d in path.iterdir()
                   if d.is_dir() and not d.name.startswith(".") and not (d / "__manifest__.py").is_file()
                   and any((m / "__manifest__.py").is_file() for m in d.iterdir() if m.is_dir())),
                  key=lambda d: d.name)


def module_paths(path: Path) -> dict[str, Path]:
    """{module name: its folder}, in path and in its nested roots (path wins on duplicates)."""
    found: dict[str, Path] = {}
    for root in [path, *nested_roots(path)]:
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if (d / "__manifest__.py").is_file():
                    found.setdefault(d.name, d)
    return found


def modules_touched(repo_root: Path, addons: Path, paths: list[str], modules: list[str]) -> list[str]:
    """Which of `modules` contain one of the changed files (paths relative to repo_root).
    A changed folder that holds modules (e.g. a submodule moved to another commit) touches all
    of them; files outside any module (README, CI...) touch none."""
    where = {m: d.resolve() for m, d in module_paths(addons).items() if m in set(modules)}
    out: set[str] = set()
    for rel in paths:
        f = (repo_root / rel).resolve()
        for m, d in where.items():
            if f == d or d in f.parents or f in d.parents:
                out.add(m)
    return sorted(out)


def detect_modules(path: Path) -> list[str]:
    return sorted(module_paths(path))


# Runs inside the Odoo image (it has python3 and the postgres client tools): loads the database
# of an Odoo.sh backup zip straight from the archive, without extracting it, then its filestore.
IMPORT_SCRIPT = r'''
import os, shutil, subprocess, sys, threading, zipfile
zpath, db = sys.argv[1], sys.argv[2]
gb = lambda n: f"{n / 1024**3:.1f} GB"
z = zipfile.ZipFile(zpath)
names = z.namelist()
dump = next((n for n in names if n.rsplit("/", 1)[-1] == "dump.sql"), None) \
    or next((n for n in names if n.endswith(".dump")), None)
if not dump:
    print("ERROR: cannot find dump.sql in the zip: is it a backup downloaded from Odoo.sh?"); sys.exit(2)
files = [i for i in z.infolist() if i.filename.startswith("filestore/") and not i.is_dir()]
dump_size, fs_size = z.getinfo(dump).file_size, sum(i.file_size for i in files)
st = os.statvfs("/var/lib/odoo"); free = st.f_bavail * st.f_frsize
need = int(dump_size * 1.6) + fs_size + 1024**3
print(f"Contenuto: database {gb(dump_size)} (SQL), file allegati {gb(fs_size)} in {len(files)} file")
print(f"Spazio libero sul disco: {gb(free)}, servono circa {gb(need)}")
if free < need:
    print("ERROR: not enough disk space. Download the backup without filestore from Odoo.sh, "
          "delete files and branches you do not need or enlarge the VPS disk."); sys.exit(3)
subprocess.run(["createdb", db], check=True)
errors = []
def drain(stream):
    for line in stream:
        line = line.decode("utf-8", "replace").rstrip()
        if line and not ("role" in line and "does not exist" in line):  # owners of the Odoo.sh cluster
            errors.append(line)
if dump.endswith(".sql"):
    proc = subprocess.Popen(["psql", "-q", "-X", "-d", db, "-o", "/dev/null"], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
else:
    proc = subprocess.Popen(["pg_restore", "--no-owner", "--no-privileges", "-d", db],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
t = threading.Thread(target=drain, args=(proc.stderr,), daemon=True); t.start()
done, step = 0, max(dump_size // 10, 1)
print("Caricamento del database...", flush=True)
with z.open(dump) as f:
    while chunk := f.read(4 << 20):
        proc.stdin.write(chunk)
        before, done = done, done + len(chunk)
        if done // step != before // step:
            print(f"  database: {min(100, 100 * done // max(dump_size, 1))}%", flush=True)
proc.stdin.close(); proc.wait(); t.join()
real = [e for e in errors if e.startswith(("ERROR", "psql:", "pg_restore:"))]
for e in real[:15]:
    print("  " + e[:300])
if len(real) > 15:
    print(f"  ... altri {len(real) - 15} messaggi")
ok = subprocess.run(["psql", "-X", "-tA", "-d", db, "-c", "select count(*) from res_users"],
                    capture_output=True, text=True)
if ok.returncode != 0:
    print("ERROR: the imported database is not a valid Odoo database"); sys.exit(4)
print(f"Database caricato: {ok.stdout.strip()} utenti")
# a copy must not share the identity of the live database
subprocess.run(["psql", "-X", "-q", "-d", db, "-c",
                "update ir_config_parameter set value = gen_random_uuid()::text where key = 'database.uuid'"])
target = f"/var/lib/odoo/filestore/{db}"
shutil.rmtree(target, ignore_errors=True)
if files:
    print("Copying the attachment files...", flush=True)
    done, step = 0, max(len(files) // 10, 1)
    for n, info in enumerate(files, 1):
        dest = os.path.join(target, info.filename[len("filestore/"):])
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with z.open(info) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
        if n % step == 0:
            print(f"  file: {100 * n // len(files)}%", flush=True)
else:
    print("The zip contains no attachment files (backup without filestore): images and documents will be missing")
print("Import completed")
'''


def import_cmd(zip_in_container: str, db: str) -> list[str]:
    return ["python3", "-c", IMPORT_SCRIPT, zip_in_container, db]


def import_env() -> dict:
    return {**env(), "PGHOST": settings.pg_container, "PGUSER": settings.pg_user,
            "PGPASSWORD": settings.pg_password}
