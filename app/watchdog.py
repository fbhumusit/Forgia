# SPDX-License-Identifier: AGPL-3.0-only
import asyncio
import logging
from datetime import timedelta

import httpx
from sqlalchemy import select

from . import builder, names
from .db import SessionLocal
from .models import Branch, Build, utcnow
from .runtime import get_runtime

log = logging.getLogger("forgia.watchdog")
INTERVAL_S, FAILS_NEEDED, MAX_PER_HOUR = 30, 3, 3
_fails: dict[int, int] = {}
_acted: dict[int, list] = {}


async def _answers(cname: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            return (await c.get(f"http://{cname}:8069/web/health")).status_code == 200
    except httpx.HTTPError:
        return False


async def _tick() -> None:
    rt = get_runtime()
    with SessionLocal() as s:
        for b in s.scalars(select(Branch).where(Branch.auto_restart.is_(True))).all():
            if builder.busy(b.id):
                _fails.pop(b.id, None)
                continue
            last = s.scalar(select(Build).where(Build.branch_id == b.id).order_by(Build.id.desc()).limit(1))
            if last is None or last.status not in ("success", "warning"):
                continue                      # never built, or the build failed: a restart cannot fix that
            cname = names.container(b.project.name, b.name)
            state = await asyncio.to_thread(rt.status, cname)
            if state == "absent":
                _fails.pop(b.id, None)
                continue                      # no container to restart: it needs a rebuild
            if state == "running" and await _answers(cname):
                _fails.pop(b.id, None)
                continue
            _fails[b.id] = _fails.get(b.id, 0) + 1
            if _fails[b.id] < FAILS_NEEDED:
                continue
            now = utcnow()
            recent = [t for t in _acted.get(b.id, []) if now - t < timedelta(hours=1)]
            if len(recent) >= MAX_PER_HOUR:
                continue                      # crash loop: leave it for a human
            log.warning("auto-restart %s (state=%s)", cname, state)
            try:
                restarted = await asyncio.to_thread(rt.restart, cname)
            except Exception:                  # noqa: BLE001
                log.exception("auto-restart failed for %s", cname)
                continue
            if not restarted:
                continue
            _acted[b.id] = recent + [now]
            _fails.pop(b.id, None)
            b.restart_count += 1
            b.last_auto_restart = now
            s.commit()


async def loop() -> None:
    await asyncio.sleep(60)                    # let startup builds settle
    while True:
        try:
            await _tick()
        except Exception:                      # noqa: BLE001
            log.exception("watchdog")
        await asyncio.sleep(INTERVAL_S)