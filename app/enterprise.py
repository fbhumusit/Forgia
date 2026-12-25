# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Odoo Enterprise modules: download and update them from github.com/odoo/enterprise.

Layout under settings.enterprise_dir:
    19.0            -> symlink to the release in use (or a plain folder from older installs)
    19.0@<date>-<sha>  each downloaded release, with .forgia.json (commit, date, subject)
Instances bind-mount "19.0": Docker resolves the link when a container is created, so running
instances keep the release they started with and pick up a new one at their next build. Releases
no container mounts any more are offered in the system cleanup."""
import asyncio
import base64
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from . import changelog, odoo
from .config import settings
from .db import SessionLocal
from .models import Project

META = ".forgia.json"
REPO_URL = os.environ.get("FORGIA_ENTERPRISE_REPO", "https://github.com/odoo/enterprise.git")
JOB: dict = {}  # the one download running (or last finished): version, running, lines, rc


def root() -> Path | None:
    return Path(settings.enterprise_dir) if settings.enterprise_dir else None


def _meta(path: Path) -> dict:
    try:
        return json.loads((path / META).read_text())
    except (OSError, ValueError):
        return {}


def _projects() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    with SessionLocal() as s:
        for p in s.scalars(select(Project).where(Project.edition == "enterprise")).all():
            out.setdefault(p.odoo_version, []).append(p.name)
            for b in p.branches:  # a development branch on another version needs that one too
                bv = odoo.branch_version(p, b)
                if bv != p.odoo_version:
                    out.setdefault(bv, []).append(f"{p.name}/{b.name}")
    return out


def releases() -> list[dict]:
    """Every version in use or on disk, with the release it points to."""
    r = root()
    used = _projects()
    versions = set(used)
    if r and r.exists():
        versions |= {p.name for p in r.iterdir() if "@" not in p.name and not p.name.startswith(".")}
    out = []
    for v in sorted(versions, key=lambda x: [int(n) if n.isdigit() else 0 for n in x.split(".")]):
        cur = (r / v) if r else None
        present = bool(cur and (cur / "web_enterprise").is_dir())
        meta = _meta(cur.resolve()) if present else {}
        if present and not meta:  # downloaded by an older Forgia: no history, only the folder date
            meta = {"downloaded_at": datetime.fromtimestamp((cur / "web_enterprise").stat().st_mtime,
                                                            timezone.utc).isoformat()}
        out.append({"version": v, "present": present, "projects": used.get(v, []),
                    "modules": len(odoo.detect_modules(cur)) if present else 0, **meta})
    return out


def _token(version: str) -> str | None:
    with SessionLocal() as s:
        ps = s.scalars(select(Project).where(Project.edition == "enterprise")).all()
    for p in sorted(ps, key=lambda p: p.odoo_version != version):  # same version first
        if p.git_token:
            return p.git_token
    return None


def _run(cmd: list[str], env: dict, cwd: str | None = None) -> tuple[int, str]:
    r = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=1800)
    return r.returncode, (r.stdout + r.stderr).strip()


def _download(version: str, log, result: dict | None = None) -> int:
    """Download the latest release; result["changed"] is set when a new release was installed."""
    r = root()
    token = _token(version)
    if not token:
        log("ERROR: no Enterprise project has a GitHub token: save it in Project > New GitHub token")
        return 2
    r.mkdir(parents=True, exist_ok=True)
    tmp = r / f".download-{version}"
    shutil.rmtree(tmp, ignore_errors=True)
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    log(f"Scarico odoo/enterprise {version} da GitHub (qualche minuto)...")
    cur = r / version
    old = _meta(cur.resolve()) if cur.exists() else {}
    depth = ["--depth", "1"]
    if result is not None and result.get("changelog") and old.get("commit") and old.get("date"):
        # history back to the release in use, to list what changed (a few MB more than --depth 1)
        try:
            since = datetime.fromisoformat(old["date"]) - timedelta(days=1)
            depth = ["--shallow-since", since.strftime("%Y-%m-%d")]
        except ValueError:
            pass
    rc, out = _run(["git", "-c", f"http.extraheader=Authorization: Basic {auth}", "clone", "--quiet",
                    *depth, "--single-branch", "--branch", version, REPO_URL, str(tmp)], env)
    out = out.replace(token, "***").replace(auth, "***")
    if rc != 0 or not (tmp / "web_enterprise").is_dir():
        shutil.rmtree(tmp, ignore_errors=True)
        log(out[-600:] if out else "")
        log("ERROR: download failed. The token must have the 'repo' scope and your account must have "
            "access to odoo/enterprise; the version must exist as a branch.")
        return 3
    _, info = _run(["git", "log", "-1", "--format=%H%x1f%cI%x1f%s"], env, cwd=str(tmp))
    sha, date, subject = (info.split("\x1f") + ["", "", ""])[:3]
    if depth[0] == "--shallow-since" and old.get("commit") != sha:
        result["changes"] = _changes(tmp, env, old, date)
    shutil.rmtree(tmp / ".git", ignore_errors=True)
    if old.get("commit") == sha:
        shutil.rmtree(tmp, ignore_errors=True)
        log(f"Gia' aggiornato: l'ultima modifica di Odoo e' del {date[:10]} ({subject[:120]})")
        return 0
    meta = {"commit": sha, "date": date, "subject": subject,
            "downloaded_at": datetime.now(timezone.utc).isoformat()}
    (tmp / META).write_text(json.dumps(meta))
    release = r / f"{version}@{date[:10]}-{sha[:8]}"
    if release.exists():
        shutil.rmtree(release, ignore_errors=True)
    tmp.rename(release)
    for dirpath, dirs, files in os.walk(release):  # readable by the odoo user of the instances
        for n in dirs + files:
            try:
                os.chmod(os.path.join(dirpath, n), 0o755 if n in dirs else 0o644)
            except OSError:
                pass
    if cur.exists() and not cur.is_symlink():
        # first update after an older install: keep that folder as a release (running instances use it)
        legacy = r / f"{version}@precedente-{int(time.time())}"
        cur.rename(legacy)
        log(f"La versione scaricata in precedenza resta in {legacy.name} finche' qualche istanza la usa")
    link = r / f".link-{version}"
    link.unlink(missing_ok=True)
    link.symlink_to(release.name)
    os.replace(link, cur)  # atomic switch
    if result is not None:
        result["changed"] = True
    log(f"Pronti {len(odoo.detect_modules(release))} moduli Enterprise {version}: "
        f"ultima modifica di Odoo del {date[:10]} ({subject[:120]})")
    log("Le istanze li useranno dalla prossima build: premi Ricostruisci sui branch che vuoi aggiornare.")
    return 0


def _changes(repo: Path, env: dict, old: dict, new_date: str) -> dict:
    """Commits after the release in use, from the history just cloned."""
    _, out = _run(["git", "log", "--topo-order", f"--max-count={changelog.LIMIT + 1}",
                   "--format=%H%x1f%cI%x1f%s", "HEAD"], env, cwd=str(repo))
    commits, found = [], False
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) < 3:
            continue
        if parts[0] == old["commit"]:
            found = True
            break
        commits.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})
    if not found:  # history cut before the old release: keep what is newer than it
        commits = [c for c in commits if c["date"] > old.get("date", "")]
    return changelog.summarize(commits[:changelog.LIMIT], "odoo/enterprise", "enterprise", old.get("date", "")[:10],
                               new_date[:10], truncated=len(commits) > changelog.LIMIT)


async def start(version: str) -> dict:
    if JOB.get("running"):
        raise RuntimeError(f"e' gia' in corso lo scaricamento di Enterprise {JOB['version']}")
    JOB.clear()
    JOB.update(version=version, running=True, lines=[], rc=None, started=time.time())

    def log(line: str) -> None:
        JOB["lines"].append(f"{datetime.now():%H:%M:%S} {line}")

    async def go():
        try:
            JOB["rc"] = await asyncio.to_thread(_download, version, log)
        except Exception as e:  # noqa: BLE001
            log(f"ERROR: {e}")
            JOB["rc"] = 1
        finally:
            JOB["running"] = False
    asyncio.get_running_loop().create_task(go())
    return JOB


def unused_releases(mounted: set[str]) -> list[Path]:
    """Downloaded releases that no version points to and no container mounts."""
    r = root()
    if not r or not r.exists():
        return []
    links = {p.name for p in r.iterdir() if "@" not in p.name and not p.name.startswith(".")}
    current = {(r / n).resolve() for n in links}
    mounted_real = {Path(m).resolve() for m in mounted}
    # containers created before releases existed mount "<root>/<version>" itself: we cannot tell which
    # release they hold, so every release of that version stays until they are rebuilt
    unsure = {Path(m).name for m in mounted if Path(m).parent == r and Path(m).name in links}
    return [p for p in r.iterdir() if "@" in p.name and p.is_dir() and not p.is_symlink()
            and p.resolve() not in current and p.resolve() not in mounted_real
            and p.name.split("@", 1)[0] not in unsure]


def dir_size(p: Path) -> int:
    total = 0
    for dirpath, _, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total
