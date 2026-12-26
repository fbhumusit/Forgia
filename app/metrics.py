# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""CPU and memory history: one sample per minute for every running branch and for the server.

Per-minute samples are kept RAW_DAYS days; every hour is also summarised (average and peak) and
kept HOURLY_DAYS days, so a year-long range stays cheap to draw. CPU is a percentage of the whole
server (100 = every CPU busy), memory is in MB."""
import asyncio
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select

from . import names
from .db import SessionLocal
from .models import Branch, MetricHourly, MetricSample, utcnow
from .runtime import get_runtime

log = logging.getLogger("forgia")
INTERVAL = 60
RAW_DAYS = 35
HOURLY_DAYS = 400
MAX_POINTS = 300
_prev_cpu: tuple[int, int] | None = None


def _host_cpu() -> float:
    """Busy share of all CPUs since the previous call, from /proc/stat."""
    global _prev_cpu
    try:
        f = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except (OSError, ValueError, IndexError):
        return 0.0
    idle, total = f[3] + (f[4] if len(f) > 4 else 0), sum(f[:8])
    prev, _prev_cpu = _prev_cpu, (idle, total)
    if not prev or total <= prev[1]:
        return 0.0
    return round(100 * (1 - (idle - prev[0]) / (total - prev[1])), 1)


def _host_mem() -> tuple[float, float]:
    vals = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            vals[k] = int(v.split()[0]) / 1024
    except (OSError, ValueError):
        return 0.0, 0.0
    total = vals.get("MemTotal", 0.0)
    return round(total - vals.get("MemAvailable", total), 1), round(total, 1)


def snapshot() -> list[tuple]:
    """(target, cpu % of the server, memory MB, memory limit MB, group) for the server, every running
    container on it ("c:<name>", other projects included: read only) and each Forgia branch ("b:<id>")."""
    rt, cpus = get_runtime(), os.cpu_count() or 1
    used, total = _host_mem()
    rows = [("host", _host_cpu(), used, total, "")]
    try:
        stats = {c["name"]: c for c in rt.all_stats()}
    except Exception:  # noqa: BLE001
        stats = {}
    for name, st in stats.items():
        rows.append((f"c:{name}", round(st.get("cpu_percent", 0) / cpus, 1), st.get("memory_mb", 0.0),
                     st.get("memory_limit_mb", 0.0), st.get("group", "")))
    with SessionLocal() as s:
        branches = [(b.id, b.project.name, b.name) for b in s.scalars(select(Branch)).all()]
    for bid, pname, bname in branches:
        st = stats.get(names.container(pname, bname))
        if st:
            rows.append((f"b:{bid}", round(st.get("cpu_percent", 0) / cpus, 1), st.get("memory_mb", 0.0),
                         st.get("memory_limit_mb", 0.0), "forgia"))
    return rows


def record(rows, now: datetime | None = None) -> None:
    now = now or utcnow()
    with SessionLocal() as s:
        s.add_all(MetricSample(ts=now, target=r[0], cpu=r[1], mem=r[2], mem_limit=r[3],
                               grp=r[4] if len(r) > 4 else "") for r in rows)
        s.commit()


def summarise_hour(hour: datetime) -> None:
    """Write (or rewrite) the hourly summary of every target for the hour starting at `hour`."""
    end = hour + timedelta(hours=1)
    with SessionLocal() as s:
        rows = s.execute(select(MetricSample.target, MetricSample.cpu, MetricSample.mem, MetricSample.mem_limit,
                                MetricSample.grp).where(MetricSample.ts >= hour, MetricSample.ts < end)).all()
        by: dict[str, list] = {}
        groups: dict[str, str] = {}
        for t, c, m, lim, g in rows:
            by.setdefault(t, []).append((c, m, lim))
            groups[t] = g or ""
        for t, vals in by.items():
            h = s.scalar(select(MetricHourly).where(MetricHourly.target == t, MetricHourly.hour == hour))
            if h is None:
                h = MetricHourly(target=t, hour=hour)
                s.add(h)
            h.n = len(vals)
            h.grp = groups.get(t, "")
            h.cpu_avg = round(sum(v[0] for v in vals) / len(vals), 2)
            h.cpu_max = max(v[0] for v in vals)
            h.mem_avg = round(sum(v[1] for v in vals) / len(vals), 1)
            h.mem_max = max(v[1] for v in vals)
            h.mem_limit = max(v[2] for v in vals)
        s.commit()


def prune(now: datetime | None = None) -> None:
    now = now or utcnow()
    with SessionLocal() as s:
        s.execute(delete(MetricSample).where(MetricSample.ts < now - timedelta(days=RAW_DAYS)))
        s.execute(delete(MetricHourly).where(MetricHourly.hour < now - timedelta(days=HOURLY_DAYS)))
        s.commit()


async def sampler() -> None:
    last_hour = None
    while True:
        try:
            rows = await asyncio.to_thread(snapshot)
            await asyncio.to_thread(record, rows)
            hour = utcnow().replace(minute=0, second=0, microsecond=0)
            if last_hour is not None and hour != last_hour:  # an hour just ended
                await asyncio.to_thread(summarise_hour, last_hour)
                await asyncio.to_thread(prune)
            last_hour = hour
        except Exception:  # noqa: BLE001
            log.exception("metrics collection failed")
        await asyncio.sleep(INTERVAL)


def history(target: str, start: datetime, end: datetime) -> dict:
    """At most MAX_POINTS points between start and end: average and peak of each slice."""
    span = max((end - start).total_seconds(), 60)
    now = utcnow()
    use_raw = start >= now - timedelta(days=RAW_DAYS)
    with SessionLocal() as s:
        if use_raw:
            rows = s.execute(select(MetricSample.ts, MetricSample.cpu, MetricSample.cpu, MetricSample.mem,
                                    MetricSample.mem, MetricSample.mem_limit)
                             .where(MetricSample.target == target, MetricSample.ts >= start, MetricSample.ts <= end)
                             .order_by(MetricSample.ts)).all()
            step = max(INTERVAL, span / MAX_POINTS)
        else:
            rows = s.execute(select(MetricHourly.hour, MetricHourly.cpu_avg, MetricHourly.cpu_max,
                                    MetricHourly.mem_avg, MetricHourly.mem_max, MetricHourly.mem_limit)
                             .where(MetricHourly.target == target, MetricHourly.hour >= start,
                                    MetricHourly.hour <= end)
                             .order_by(MetricHourly.hour)).all()
            step = max(3600, span / MAX_POINTS)
    buckets: dict[int, list] = {}
    for ts, cavg, cmax, mavg, mmax, lim in rows:
        buckets.setdefault(int((ts - start).total_seconds() // step), []).append((ts, cavg, cmax, mavg, mmax, lim))
    points = []
    for k in sorted(buckets):
        b = buckets[k]
        points.append({"t": (start + timedelta(seconds=k * step)).isoformat() + "Z",
                       "cpu": round(sum(x[1] for x in b) / len(b), 1), "cpu_max": max(x[2] for x in b),
                       "mem": round(sum(x[3] for x in b) / len(b)), "mem_max": round(max(x[4] for x in b))})
    summary = {}
    if rows:
        cpu_peak = max(rows, key=lambda x: x[2])
        mem_peak = max(rows, key=lambda x: x[4])
        summary = {"cpu_avg": round(sum(x[1] for x in rows) / len(rows), 1), "cpu_max": cpu_peak[2],
                   "cpu_max_at": cpu_peak[0].isoformat() + "Z",
                   "mem_avg": round(sum(x[3] for x in rows) / len(rows)), "mem_max": round(mem_peak[4]),
                   "mem_max_at": mem_peak[0].isoformat() + "Z", "mem_limit": round(max(x[5] for x in rows))}
    return {"target": target, "from": start.isoformat() + "Z", "to": end.isoformat() + "Z",
            "step_s": int(step), "resolution": "minuto" if use_raw else "ora", "points": points,
            "summary": summary, "cpus": os.cpu_count() or 1}


def top(start: datetime, end: datetime) -> dict:
    """Which programs (containers) used the server most between start and end. Averages count the
    time a container was not running as zero, so a short burst does not outrank a steady load."""
    from sqlalchemy import func
    use_raw = start >= utcnow() - timedelta(days=RAW_DAYS)
    if use_raw:
        T, ts, cavg, cmax, mavg, mmax = (MetricSample, MetricSample.ts, MetricSample.cpu, MetricSample.cpu,
                                         MetricSample.mem, MetricSample.mem)
    else:
        T, ts, cavg, cmax, mavg, mmax = (MetricHourly, MetricHourly.hour, MetricHourly.cpu_avg,
                                         MetricHourly.cpu_max, MetricHourly.mem_avg, MetricHourly.mem_max)
    with SessionLocal() as s:
        cond = (ts >= start, ts <= end)
        host = s.execute(select(func.count(), func.avg(cavg), func.avg(mavg)).where(T.target == "host", *cond)).one()
        n_host = host[0] or 0
        rows = s.execute(select(T.target, func.max(T.grp), func.count(), func.sum(cavg), func.max(cmax),
                                func.sum(mavg), func.max(mmax))
                         .where(T.target.like("c:%"), *cond).group_by(T.target)).all()
    items = []
    for target, grp, n, csum, cpeak, msum, mpeak in rows:
        base = max(n_host, n) or 1
        items.append({"name": target[2:], "group": grp or "", "running_share": round(min(n / base, 1), 2),
                      "cpu_avg": round((csum or 0) / base, 2), "cpu_max": round(cpeak or 0, 1),
                      "mem_avg": round((msum or 0) / base), "mem_max": round(mpeak or 0)})
    rest = None
    if n_host:
        rest = {"cpu_avg": round(max((host[1] or 0) - sum(i["cpu_avg"] for i in items), 0), 2),
                "mem_avg": round(max((host[2] or 0) - sum(i["mem_avg"] for i in items), 0))}
    return {"from": start.isoformat() + "Z", "to": end.isoformat() + "Z", "resolution": "minuto" if use_raw else "ora",
            "host": {"cpu_avg": round(host[1] or 0, 2), "mem_avg": round(host[2] or 0)} if n_host else None,
            "rest": rest, "items": sorted(items, key=lambda i: -(i["cpu_avg"] + i["mem_avg"] / 100))}
