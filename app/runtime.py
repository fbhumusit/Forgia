# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Container runtime. DockerRuntime drives the real Docker daemon; FakeRuntime
simulates it so the API can be developed and tested without Docker.

All methods are blocking: call them through asyncio.to_thread()."""
from __future__ import annotations

import os
import random
import shlex
import time
from collections.abc import Callable
from pathlib import Path

from .config import settings

LineCB = Callable[[str], None]



class ExecStream:
    """An open `docker exec`: sock carries input and output, resize(h, w) follows the client's window,
    exit_code() is read once the output has ended."""
    def __init__(self, sock, tty: bool, resize, exit_code) -> None:
        self.sock, self.tty, self._resize, self._exit = sock, tty, resize, exit_code

    def resize(self, height: int, width: int) -> None:
        try:
            self._resize(height, width)
        except Exception:  # noqa: BLE001 - the command may have just ended
            pass

    def exit_code(self) -> int:
        try:
            code = self._exit()
        except Exception:  # noqa: BLE001
            code = None
        return 255 if code is None else int(code)


class DockerRuntime:
    def __init__(self) -> None:
        import docker
        from docker import errors

        self.client = docker.from_env()
        self.errors = errors

    # ---------- containers ----------
    def ensure_network(self) -> None:
        try:
            self.client.networks.get(settings.network)
        except self.errors.NotFound:
            self.client.networks.create(settings.network, driver="bridge")

    def _get(self, name: str):
        try:
            return self.client.containers.get(name)
        except self.errors.NotFound:
            return None

    def _pull(self, image: str) -> None:
        try:
            self.client.images.get(image)
        except self.errors.ImageNotFound:
            self.client.images.pull(image)

    def pull_image(self, ref: str) -> tuple[str | None, str]:
        """Download the latest image for this tag; returns (id before, id after)."""
        try:
            old = self.client.images.get(ref).id
        except self.errors.ImageNotFound:
            old = None
        repo, _, tag = ref.rpartition(":")
        self.client.images.pull(repo, tag=tag)
        return old, self.client.images.get(ref).id

    def image_release(self, ref: str) -> str | None:
        """ODOO_RELEASE of an official Odoo image (the date of its nightly build), None if absent."""
        try:
            env = self.client.images.get(ref).attrs.get("Config", {}).get("Env") or []
        except self.errors.ImageNotFound:
            return None
        return next((e.split("=", 1)[1] for e in env if e.startswith("ODOO_RELEASE=")), None)

    def image_id(self, ref: str) -> str:
        self._pull(ref)
        return self.client.images.get(ref).id

    def tag_image(self, ref: str, tag: str) -> None:
        """Give an image a second local name (a pinned Odoo revision): it survives updates of `ref`."""
        repo, _, t = tag.rpartition(":")
        self.client.images.get(ref).tag(repo, t)

    def remove(self, name: str) -> None:
        c = self._get(name)
        if c:
            c.remove(force=True)

    def stop(self, name: str) -> None:
        c = self._get(name)
        if c and c.status == "running":
            c.stop(timeout=20)

    def restart(self, name: str) -> bool:
        """Restart a container as it is (same image, command, files); False when there is none."""
        c = self._get(name)
        if not c:
            return False
        c.restart(timeout=20)
        return True

    def run_task(self, name: str, image: str, command: list[str], env: dict, volumes: dict,
                 on_line: LineCB, user: str | None = None, timeout: int | None = None) -> int:
        """Run a one-shot container, stream its output line by line, return exit code.
        With a timeout (seconds) the container is killed when it runs longer (exit code 137)."""
        import threading

        self.remove(name)
        self._pull(image)
        c = self.client.containers.run(image, command, name=name, environment=env, volumes=volumes,
                                       network=settings.network, detach=True, user=user)
        timer = None
        if timeout:
            def kill() -> None:
                on_line(f"ERROR: time limit exceeded ({timeout // 60} minutes): stopping the process")
                try:
                    c.kill()
                except Exception:  # noqa: BLE001 - already gone
                    pass
            timer = threading.Timer(timeout, kill)
            timer.daemon = True
            timer.start()
        try:
            buf = b""
            for chunk in c.logs(stream=True, follow=True):
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    on_line(line.decode(errors="replace"))
            if buf:
                on_line(buf.decode(errors="replace"))
            return int(c.wait().get("StatusCode", 1))
        finally:
            if timer:
                timer.cancel()
            c.remove(force=True)

    _uids: dict = {}

    def odoo_uid(self, image: str) -> str:
        """uid:gid of the 'odoo' user in an Odoo image (who must own the filestore), cached per image."""
        if image not in self._uids:
            self._pull(image)
            out = self.client.containers.run(image, entrypoint=["sh", "-c", "echo $(id -u odoo):$(id -g odoo)"],
                                             remove=True).decode().strip().splitlines()[-1]
            if not out.replace(":", "").isdigit():
                raise RuntimeError(f"utente odoo non trovato nell'immagine {image}")
            self._uids[image] = out
        return self._uids[image]

    def image_exists(self, tag: str) -> bool:
        try:
            self.client.images.get(tag)
            return True
        except self.errors.ImageNotFound:
            return False

    def build_image(self, tag: str, files: dict[str, bytes], on_line: LineCB) -> None:
        """Build an image from in-memory files (Dockerfile + context)."""
        import io
        import tarfile

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        buf.seek(0)
        for chunk in self.client.api.build(fileobj=buf, custom_context=True, tag=tag, rm=True, decode=True):
            if "stream" in chunk and chunk["stream"].strip():
                on_line(chunk["stream"].rstrip())
            if "error" in chunk:
                raise RuntimeError("build immagine fallita: " + chunk["error"].strip())

    def start_service(self, name: str, image: str, command: list[str], env: dict,
                      volumes: dict, labels: dict, user: str | None = None, mem_limit: str | None = None,
                      restart: str = "unless-stopped") -> None:
        self.remove(name)
        self._pull(image)
        extra = {k: v for k, v in (("user", user), ("mem_limit", mem_limit)) if v}
        self.client.containers.run(image, command, name=name, environment=env, volumes=volumes,
                                   labels=labels, network=settings.network, detach=True,
                                   restart_policy={"Name": restart}, **extra)

    def image_of(self, name: str) -> str | None:
        """The image a container was created from (its name, e.g. odoo:19.0), None when there is no such container."""
        c = self._get(name)
        return (c.attrs.get("Config") or {}).get("Image") if c else None

    def status(self, name: str) -> str:
        c = self._get(name)
        return c.status if c else "absent"

    def relabel(self, name: str, labels: dict) -> bool:
        """Recreate a running service with new labels (Traefik routing), everything else unchanged:
        same image, command, environment and volumes. Docker cannot change labels in place.
        Returns False when there is no such container."""
        c = self._get(name)
        if not c:
            return False
        cfg, hc = c.attrs.get("Config", {}), c.attrs.get("HostConfig", {})
        image, cmd, env = cfg.get("Image"), cfg.get("Cmd"), cfg.get("Env") or []
        binds = hc.get("Binds") or []
        policy = hc.get("RestartPolicy") or {"Name": "unless-stopped"}
        was_running = c.status == "running"
        c.remove(force=True)
        new = self.client.containers.create(image, cmd, name=name, environment=env, volumes=binds,
                                            labels=labels, network=settings.network,
                                            restart_policy={"Name": policy.get("Name") or "unless-stopped"})
        if was_running:
            new.start()
        return True

    def command(self, name: str) -> list[str] | None:
        """The command line the container was started with (None if it does not exist)."""
        c = self._get(name)
        return list(c.attrs.get("Config", {}).get("Cmd") or []) if c else None

    def logs(self, name: str, tail: int = 200) -> str:
        c = self._get(name)
        return c.logs(tail=tail).decode(errors="replace") if c else ""

    def exec(self, name: str, cmd: str, env: dict | None = None) -> tuple[int, str]:
        c = self._get(name)
        if not c or c.status != "running":
            return 1, "container non in esecuzione\n"
        r = c.exec_run(["bash", "-lc", cmd], environment=env or None)
        return r.exit_code, r.output.decode(errors="replace")

    def open_exec(self, name: str, argv: list[str], env: dict | None = None, tty: bool = False) -> "ExecStream | None":
        """A command in a running container with its input and output as a socket (SSH, app/sshgate.py).
        With tty the output is the terminal's; without, Docker's multiplexed frames (stdout and stderr)."""
        c = self._get(name)
        if not c or c.status != "running":
            return None
        api = self.client.api
        eid = api.exec_create(c.id, argv, stdin=True, tty=tty, environment=env or None)["Id"]
        sock = api.exec_start(eid, socket=True, tty=tty)
        raw = getattr(sock, "_sock", sock)
        def code():
            import time
            for _ in range(20):   # the output ends a moment before Docker records the exit code
                r = api.exec_inspect(eid)
                if not r.get("Running"):
                    return r.get("ExitCode")
                time.sleep(0.1)
            return None
        return ExecStream(raw, tty, lambda h, w: api.exec_resize(eid, height=h, width=w), code)


    def stats(self, name: str) -> dict:
        c = self._get(name)
        if not c or c.status != "running":
            return {"status": c.status if c else "absent"}
        return self._parse_stats(c.stats(stream=False))

    def all_stats(self) -> list[dict]:
        """CPU and memory of every running container on the server (read only), in parallel."""
        from concurrent.futures import ThreadPoolExecutor
        cs = self.client.containers.list()
        def one(c):
            try:
                st = self._parse_stats(c.stats(stream=False))
            except Exception:  # noqa: BLE001 - a container stopping meanwhile
                return None
            lab = c.labels or {}
            group = lab.get("com.docker.compose.project") or ("forgia" if c.name.startswith("forgia") else "")
            return {"name": c.name, "group": group, **st}
        with ThreadPoolExecutor(max_workers=8) as ex:
            return [x for x in ex.map(one, cs) if x]

    @staticmethod
    def _parse_stats(s: dict) -> dict:
        cpu, pre = s["cpu_stats"], s["precpu_stats"]
        cpu_d = cpu["cpu_usage"]["total_usage"] - pre.get("cpu_usage", {}).get("total_usage", 0)
        sys_d = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
        pct = cpu_d / sys_d * cpu.get("online_cpus", 1) * 100 if sys_d > 0 else 0.0
        mem = s.get("memory_stats", {})
        cache = (mem.get("stats") or {}).get("inactive_file", 0)  # page cache: not memory in use (as docker stats)
        return {"status": "running", "cpu_percent": round(pct, 1),
                "memory_mb": round(max(mem.get("usage", 0) - cache, 0) / 2**20, 1),
                "memory_limit_mb": round(mem.get("limit", 0) / 2**20, 1)}

    def remove_volume(self, name: str) -> None:
        try:
            self.client.volumes.get(name).remove(force=True)
        except self.errors.NotFound:
            pass

    # ---------- postgres ----------
    def _pg(self, cmd: str) -> tuple[int, str, str]:
        """Run a shell command in the Postgres container: (exit code, stdout, stderr). Kept apart so
        that warnings Postgres prints (e.g. collation notices) are never read as query results."""
        c = self.client.containers.get(settings.pg_container)
        r = c.exec_run(["sh", "-c", cmd], environment={"PGPASSWORD": settings.pg_password}, demux=True)
        out, err = r.output if isinstance(r.output, tuple) else (r.output, b"")
        return r.exit_code, (out or b"").decode(errors="replace"), (err or b"").decode(errors="replace")

    def _pg_ok(self, cmd: str) -> str:
        code, out, err = self._pg(cmd)
        if code != 0:
            raise RuntimeError(f"postgres: {(err or out).strip()[-500:]}")
        return out

    def query(self, db: str, sql: str) -> list[list[str]]:
        """Rows of a read-only query, each a list of strings."""
        out = self._pg_ok(f"psql -X -q -U {shlex.quote(settings.pg_user)} -d {shlex.quote(db)} -tA -F '|' -c "
                          + shlex.quote(sql))
        return [line.split("|") for line in out.splitlines() if line.strip()]

    def db_exists(self, db: str) -> bool:
        u = shlex.quote(settings.pg_user)
        out = self._pg_ok(f"psql -X -q -U {u} -d postgres -tAc "
                          + shlex.quote(f"SELECT 1 FROM pg_database WHERE datname='{db}'"))
        return "1" in (line.strip() for line in out.splitlines())

    def drop_db(self, db: str) -> None:
        self._pg_ok(f"dropdb -U {shlex.quote(settings.pg_user)} --if-exists --force {shlex.quote(db)}")

    def rename_db(self, old: str, new: str) -> None:
        """Rename a database (its connections are closed first)."""
        u = shlex.quote(settings.pg_user)
        kill = (f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname='{old}' AND pid<>pg_backend_pid()")
        alter = f'ALTER DATABASE "{old}" RENAME TO "{new}"'
        self._pg_ok(f"psql -X -q -U {u} -d postgres -v ON_ERROR_STOP=1 -c {shlex.quote(kill)} "
                    f"-c {shlex.quote(alter)}")

    def copy_db(self, src: str, dst: str) -> None:
        """Copy without locking the source: pg_dump | pg_restore."""
        u, s, d = (shlex.quote(x) for x in (settings.pg_user, src, dst))
        self.drop_db(dst)
        self._pg_ok(f"createdb -U {u} {d} && pg_dump -U {u} -Fc {s} | pg_restore -U {u} -d {d} --no-owner")

    def db_size(self, db: str) -> int:
        out = self._pg_ok(f"psql -X -q -U {shlex.quote(settings.pg_user)} -d postgres -tAc "
                          + shlex.quote(f"SELECT pg_database_size('{db}')"))
        return int(out.strip().splitlines()[-1])

    def dump_db(self, db: str, rel_file: str) -> None:
        u = shlex.quote(settings.pg_user)
        target = f"{settings.pg_backup_mount}/{rel_file}"
        self._pg_ok(f"mkdir -p {shlex.quote(str(Path(target).parent))} && "
                    f"pg_dump -U {u} -Fc -f {shlex.quote(target)} {shlex.quote(db)}")

    def restore_db(self, db: str, rel_file: str) -> None:
        u = shlex.quote(settings.pg_user)
        self.drop_db(db)
        self._pg_ok(f"createdb -U {u} {shlex.quote(db)} && pg_restore -U {u} --no-owner -d "
                    f"{shlex.quote(db)} {shlex.quote(settings.pg_backup_mount + '/' + rel_file)}")

    # ---- system page: what Forgia runs and what it occupies (only Forgia's own objects) ----
    def system_containers(self) -> list[dict]:
        out = []
        for c in self.client.containers.list(all=True):
            name = c.name
            if not (name.startswith("forgia") or name.startswith(settings.pg_container)):
                continue
            st = c.attrs.get("State", {})
            out.append({"name": name, "status": c.status, "restarts": c.attrs.get("RestartCount", 0),
                        "started_at": st.get("StartedAt", ""), "oom": bool(st.get("OOMKilled")),
                        "image": (c.image.tags or [c.attrs.get("Config", {}).get("Image", "")])[0]
                        if c.image else ""})
        return sorted(out, key=lambda x: x["name"])

    def db_sizes(self) -> list[tuple[str, int]]:
        out = self._pg_ok(f"psql -U {shlex.quote(settings.pg_user)} -d postgres -tA -F '|' -c "
                          + shlex.quote("select datname, pg_database_size(datname) from pg_database "
                                        "where not datistemplate order by 2 desc"))
        rows = []
        for line in out.splitlines():
            if "|" in line:
                n, size = line.rsplit("|", 1)
                rows.append((n, int(size)))
        return rows

    def docker_usage(self) -> dict:
        df = self.client.df()
        used = {c.attrs.get("Image") for c in self.client.containers.list(all=True)}
        images = []
        for im in df.get("Images") or []:
            tags = im.get("RepoTags") or []
            tag = next((t for t in tags if t != "<none>:<none>"), "")
            if not tag and any(d.startswith(settings.odoo_image + "@") for d in im.get("RepoDigests") or []):
                # an Odoo image replaced by a newer one of the same version (automatic update)
                images.append({"tag": "", "id": im["Id"], "size": im.get("Size", 0), "old_odoo": True,
                               "in_use": im["Id"] in used or im.get("Containers", 0) > 0})
                continue
            if not tag.startswith(("forgia-", "odoo:", "traefik:", "postgres:", "pgvector/", "alpine:", "rclone/")):
                continue
            images.append({"tag": tag, "id": im["Id"], "size": im.get("Size", 0),
                           "in_use": im["Id"] in used or im.get("Containers", 0) > 0})
        vols = [{"name": v["Name"], "size": (v.get("UsageData") or {}).get("Size", -1),
                 "in_use": (v.get("UsageData") or {}).get("RefCount", 0) > 0}
                for v in df.get("Volumes") or [] if v["Name"].startswith("forgia")]
        cache = sum(b.get("Size", 0) for b in df.get("BuildCache") or [])
        return {"images": images, "volumes": vols, "build_cache": cache}

    def remove_image(self, ref: str) -> None:
        self.client.images.remove(ref, force=False)

    def mounted_sources(self) -> set[str]:
        """Host paths bind-mounted into any container (running or stopped)."""
        out = set()
        for c in self.client.containers.list(all=True):
            for m in c.attrs.get("Mounts") or []:
                if m.get("Source"):
                    out.add(m["Source"])
        return out

    def drop_database(self, db: str) -> None:
        self.drop_db(db)

    # ---- standby server (app/standby.py) ----
    def pg_admin(self, sql: str) -> list[list[str]]:
        """Run SQL as the Postgres superuser on the "postgres" database (stops at the first error)."""
        out = self._pg_ok(f"psql -X -q -U {shlex.quote(settings.pg_user)} -d postgres -v ON_ERROR_STOP=1 -tA -F '|' -c "
                          + shlex.quote(sql))
        return [line.split("|") for line in out.splitlines() if line.strip()]

    def pg_shell(self, cmd: str) -> str:
        """A shell command inside the Postgres container (e.g. to edit pg_hba.conf)."""
        return self._pg_ok(cmd)

    def pg_logs(self, since) -> str:
        """What Postgres wrote in its log (the container's output) since that moment."""
        c = self._get(settings.pg_container)
        return c.logs(stdout=True, stderr=True, since=since).decode(errors="replace") if c else ""

    def compose_dir(self) -> str:
        """Folder of Forgia's docker-compose files on the host (where install-vps.sh ran)."""
        c = self._get("forgia-api")
        return (c.labels or {}).get("com.docker.compose.project.working_dir", "") if c else ""

    def host_script(self, script: str, args: list[str], on_line: LineCB) -> int:
        """Run a bash script on the host itself (needed to grow the disk). The container is
        privileged and enters the host's namespaces: use only for vetted scripts."""
        image = f"{settings.odoo_image}:19.0"
        self._pull(image)
        name = f"forgia-host-{os.urandom(4).hex()}"
        c = self.client.containers.run(image, ["nsenter", "-t", "1", "-m", "-u", "-i", "-n", "-p", "--",
                                               "/bin/bash", "-c", script, "forgia", *args],
                                       name=name, privileged=True, pid_mode="host", user="root",
                                       network_mode="host", detach=True)
        try:
            for line in c.logs(stream=True, follow=True):
                on_line(line.decode(errors="replace").rstrip("\n"))
            return int(c.wait().get("StatusCode", 1))
        finally:
            c.remove(force=True)


class FakeRuntime:
    """Simulated runtime: keeps state in memory, writes small files for backups."""

    def __init__(self) -> None:
        self.containers: dict[str, str] = {}
        self.dbs: set[str] = set()
        self.calls: list[tuple] = []
        self.timeouts: list[int] = []
        self.commands: dict[str, list[str]] = {}
        self.delay = 0.01
        self.image_ids: dict[str, str] = {}
        self.published: dict[str, str] = {}  # tests: a newer image "on Docker Hub"
        self.releases: dict[str, str] = {}   # image id -> ODOO_RELEASE

    def ensure_network(self) -> None:
        pass

    def remove(self, name: str) -> None:
        self.containers.pop(name, None)

    def stop(self, name: str) -> None:
        if name in self.containers:
            self.containers[name] = "exited"

    def restart(self, name: str) -> bool:
        self.calls.append(("restart", name))
        if name not in self.containers:
            return False
        self.containers[name] = "running"
        return True

    def run_task(self, name, image, command, env, volumes, on_line, user=None, timeout=None) -> int:
        self.calls.append(("task", image, command))
        if timeout:
            self.timeouts.append(timeout)
        if command[:2] == ["python3", "-c"] and len(command) == 5:  # Odoo.sh import
            self.dbs.add(command[4])
            on_line("Database caricato: 3 utenti")
            on_line("Importazione completata")
            return 0
        if command[:2] == ["sh", "-c"] and "/out/forgia-backend.tar.gz" in command[2]:  # standby package
            out = next(h for h, v in volumes.items() if v["bind"] == "/out")
            Path(out, "forgia-backend.tar.gz").write_bytes(b"fake tarball")
            return 0
        if command[:2] == ["sh", "-c"] and command[2].startswith("ls "):
            for m in ("base", "web", "sale", "stock", "account", "mrp", "point_of_sale"):
                on_line(m)
            return 0
        if command and command[0] == "odoo":
            db = command[command.index("-d") + 1] if "-d" in command else ""
            self.dbs.add(db)
            for line in ("INFO ? odoo: Odoo version " + image.split(":")[-1],
                         f"INFO {db} odoo.modules.loading: loading 1 modules...",
                         f"INFO {db} odoo.modules.loading: Modules loaded.",
                         f"INFO {db} odoo.service.server: Initiating shutdown"):
                time.sleep(self.delay)
                on_line("2026-01-01 00:00:00,000 1 " + line)
        return 0

    def odoo_uid(self, image: str) -> str:
        return "101:101"

    def image_exists(self, tag: str) -> bool:
        return False

    def pull_image(self, ref: str) -> tuple[str | None, str]:
        self.calls.append(("pull", ref))
        old = self.image_ids.get(ref)
        self.image_ids[ref] = self.published.get(ref, old or "sha256:fake-" + ref)
        return old, self.image_ids[ref]

    def image_release(self, ref: str) -> str | None:
        return self.releases.get(self.image_ids.get(ref, ""))

    def image_id(self, ref: str) -> str:
        return self.image_ids.setdefault(ref, "sha256:fake-" + ref)

    def tag_image(self, ref: str, tag: str) -> None:
        self.calls.append(("tag", ref, tag))
        self.image_ids[tag] = self.image_id(ref)

    def build_image(self, tag: str, files: dict, on_line) -> None:
        self.calls.append(("build", tag))
        on_line(f"(simulato) build {tag}")

    def relabel(self, name: str, labels: dict) -> bool:
        self.calls.append(("relabel", name, labels))
        return name in self.containers

    def start_service(self, name, image, command, env, volumes, labels, user=None, mem_limit=None,
                      restart="unless-stopped") -> None:
        self.calls.append(("service", name, labels))
        self.service_args = getattr(self, "service_args", {})
        self.service_args[name] = {"image": image, "env": dict(env), "volumes": volumes, "user": user,
                                   "mem_limit": mem_limit, "restart": restart}
        self.containers[name] = "running"
        self.commands[name] = list(command)

    def command(self, name: str) -> list[str] | None:
        return self.commands.get(name) if name in self.containers else None

    def image_of(self, name: str) -> str | None:
        return (getattr(self, "service_args", {}).get(name) or {}).get("image") if name in self.containers else None

    def status(self, name: str) -> str:
        return self.containers.get(name, "absent")

    def logs(self, name: str, tail: int = 200) -> str:
        return "INFO odoo.service.server: HTTP service (werkzeug) running on 0.0.0.0:8069\n"

    def exec(self, name: str, cmd: str, env: dict | None = None) -> tuple[int, str]:
        self.calls.append(("exec", name, cmd, dict(env or {})))
        if self.status(name) != "running":
            return 1, "container non in esecuzione\n"
        return 0, f"(simulato) $ {cmd}\n"

    def open_exec(self, name: str, argv: list[str], env: dict | None = None, tty: bool = False) -> "ExecStream | None":
        """Simulated: with tty every line typed comes back as "(simulato) $ line"; without, the command
        answers once in a Docker frame. Calls are recorded like exec."""
        self.calls.append(("open_exec", name, list(argv), dict(env or {}), tty))
        if self.status(name) != "running":
            return None
        import socket
        import struct
        import threading
        mine, theirs = socket.socketpair()

        def serve() -> None:
            try:
                if tty:
                    mine.sendall("(simulato) shell\r\n$ ".encode())
                    buf = b""
                    while (data := mine.recv(4096)):
                        buf += data
                        while (i := buf.find(b"\r")) >= 0 or (i := buf.find(b"\n")) >= 0:
                            line, buf = buf[:i].decode(errors="replace").strip(), buf[i + 1:]
                            if line == "exit":
                                return
                            if line:
                                mine.sendall(f"\r\n(simulato) $ {line}\r\n$ ".encode())
                else:
                    out = f"(simulato) $ {argv[-1].strip().splitlines()[-1] if argv else ''}\n".encode()
                    mine.sendall(struct.pack(">BxxxL", 1, len(out)) + out)
            except OSError:
                pass
            finally:
                mine.close()
        threading.Thread(target=serve, daemon=True).start()
        return ExecStream(theirs, tty, lambda h, w: self.calls.append(("resize", name, h, w)), lambda: 0)

    def all_stats(self) -> list[dict]:
        base = [("forgia-postgres", "forgia-backend", 3.0, 900.0), ("forgia-api", "forgia-backend", 0.5, 120.0),
                ("distrgelato-backend-1", "distrgelato", 1.2, 300.0)]
        out = [{"name": n, "group": g, "status": "running", "cpu_percent": c, "memory_mb": m,
                "memory_limit_mb": 8000.0} for n, g, c, m in base]
        return out + [{"name": n, "group": "forgia", **self.stats(n)} for n, st in self.containers.items()
                      if st == "running"]

    def stats(self, name: str) -> dict:
        if self.status(name) != "running":
            return {"status": self.status(name)}
        return {"status": "running", "cpu_percent": round(random.uniform(2, 40), 1),
                "memory_mb": round(random.uniform(300, 900), 1), "memory_limit_mb": 2048.0}

    def remove_volume(self, name: str) -> None:
        pass

    def query(self, db: str, sql: str) -> list[list[str]]:
        self.calls.append(("query", db, sql))
        return [[m] for m in getattr(self, "query_result", [])]

    def db_exists(self, db: str) -> bool:
        return db in self.dbs

    def drop_db(self, db: str) -> None:
        self.dbs.discard(db)

    def rename_db(self, old: str, new: str) -> None:
        if old not in self.dbs:
            raise RuntimeError(f"postgres: database {old} inesistente")
        self.dbs.discard(old)
        self.dbs.add(new)

    def copy_db(self, src: str, dst: str) -> None:
        if src not in self.dbs:
            raise RuntimeError(f"postgres: database {src} inesistente")
        self.dbs.add(dst)

    def db_size(self, db: str) -> int:
        return 50 * 2**20 if db in self.dbs else 0

    def dump_db(self, db: str, rel_file: str) -> None:
        p = Path(settings.data_dir) / "backups" / rel_file
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"FAKEDUMP " + db.encode())

    def restore_db(self, db: str, rel_file: str) -> None:
        self.dbs.add(db)

    def system_containers(self) -> list[dict]:
        base = [{"name": n, "status": "running", "restarts": 0, "started_at": "2026-12-13T15:20:23Z",
                 "oom": False, "image": i} for n, i in (("forgia-api", "forgia-backend-api"),
                                                         ("forgia-postgres", "postgres:16"),
                                                         ("forgia-traefik", "traefik:v3.6"))]
        return base + [{"name": n, "status": st, "restarts": 0, "started_at": "", "oom": False,
                        "image": "odoo"} for n, st in self.containers.items()]

    def db_sizes(self) -> list[tuple[str, int]]:
        return [("postgres", 7_500_000)] + [(d, 180_000_000) for d in sorted(self.dbs) if d]

    def docker_usage(self) -> dict:
        return {"images": [{"tag": "odoo:19.0", "id": "sha256:1", "size": 2_100_000_000, "in_use": True},
                           {"tag": "odoo:18.0", "id": "sha256:2", "size": 2_000_000_000, "in_use": False},
                           {"tag": "forgia-old:19.0-abc", "id": "sha256:3", "size": 2_300_000_000, "in_use": False}],
                "volumes": [{"name": "forgia-backend_pgdata", "size": 1_200_000_000, "in_use": True},
                            {"name": "forgia-sparito-main-x-data", "size": 50_000_000, "in_use": False}],
                "build_cache": 300_000_000}

    def remove_image(self, ref: str) -> None:
        self.calls.append(("rmi", ref))

    def mounted_sources(self) -> set[str]:
        return set(getattr(self, "mounts", set()))

    def drop_database(self, db: str) -> None:
        self.dbs.discard(db)

    # ---- standby server ----
    pg_answers: dict = {}   # tests: first words of a query -> rows

    def pg_admin(self, sql: str) -> list[list[str]]:
        self.calls.append(("pg_admin", sql))
        for k, rows in self.pg_answers.items():
            if k in sql:
                return rows
        return []

    def pg_shell(self, cmd: str) -> str:
        self.calls.append(("pg_shell", cmd))
        return ""

    pg_log_text = ""   # tests: what the Postgres log contains

    def pg_logs(self, since) -> str:
        return self.pg_log_text

    def compose_dir(self) -> str:
        return "/root/forgia-backend"

    def host_script(self, script: str, args: list[str], on_line) -> int:
        self.calls.append(("host", args))
        if "FORGIA_STANDBY" in script:
            on_line("HOSTKEY ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKeyForTests0000000000000000000000")
            on_line("SSHPORT 22")
            on_line("ROOTLOGIN prohibit-password")
            return 0
        on_line("--- disco adesso ---")
        on_line("/dev/mapper/lv-root   39G   28G  9.3G  75% /")
        on_line("PIANO: 1) growpart /dev/sda 3  2) pvresize /dev/sda3  3) lvextend -r -l +100%FREE /dev/lv/root"
                if args[:1] == ["check"] else "FATTO")
        return 0


_runtime = None


def get_runtime():
    global _runtime
    if _runtime is None:
        _runtime = FakeRuntime() if settings.runtime == "fake" else DockerRuntime()
    return _runtime
