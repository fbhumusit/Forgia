# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""End-to-end tests with the simulated runtime (no Docker needed)."""
import base64
import hashlib
import hmac
import json
import os
import tempfile
import time

TMP = tempfile.mkdtemp()
os.environ.update(FORGIA_RUNTIME="fake", FORGIA_API_TOKEN="t0k", FORGIA_DATA_DIR=TMP,
                  FORGIA_DATABASE_URL=f"sqlite:///{TMP}/forgia.db", FORGIA_CERT_RESOLVER="",
                  FORGIA_SSH_LISTEN="0")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app import names  # noqa: E402
from app.runtime import get_runtime  # noqa: E402

H = {"Authorization": "Bearer t0k"}


def utcnow_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(scope="module")
def c():
    with TestClient(app) as client:
        yield client


def wait_build(c, build_id, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        b = c.get(f"/api/builds/{build_id}", headers=H).json()
        if b["status"] in ("success", "warning", "failed"):
            return b
        time.sleep(0.05)
    raise AssertionError("build bloccata")


def test_auth_required(c):
    assert c.get("/api/projects").status_code == 401
    assert c.get("/api/health").json()["runtime"] == "fake"


def test_project_lifecycle(c):
    r = c.post("/api/projects", headers=H, json={"name": "acme-erp", "repo": "acme/addons", "odoo_version": "18.0"})
    assert r.status_code == 201, r.text
    p = r.json()
    prod = p["branches"][0]
    assert prod["stage"] == "prod" and prod["url"] == "http://acme-erp.forgia.localhost"
    first = c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]
    done = wait_build(c, first["id"])
    assert done["status"] == "success", done["log"]
    assert "Service started" in done["log"]

    # bad names rejected
    assert c.post("/api/projects", headers=H, json={"name": "Bad Name"}).status_code == 422
    assert c.post("/api/projects", headers=H, json={"name": "acme-erp"}).status_code == 409

    # webhook: wrong signature refused, right one builds a new dev branch
    body = json.dumps({"ref": "refs/heads/feat-x", "after": "a" * 40,
                       "repository": {"full_name": "acme/addons"},
                       "head_commit": {"message": "feat: x\n\nbody", "author": {"name": "Giulia"}}}).encode()
    bad = c.post("/api/webhooks/github", content=body, headers={"X-Hub-Signature-256": "sha256=00", "X-GitHub-Event": "push"})
    assert bad.status_code == 403
    sig = "sha256=" + hmac.new(p["webhook_secret"].encode(), body, hashlib.sha256).hexdigest()
    ok = c.post("/api/webhooks/github", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "push"}).json()
    assert ok["builds"][0]["branch"] == "feat-x"
    b = wait_build(c, ok["builds"][0]["build_id"])
    assert b["status"] == "success" and b["message"] == "feat: x" and b["author"] == "Giulia"
    # same commit again: deduplicated
    again = c.post("/api/webhooks/github", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "push"}).json()
    assert again["builds"] == []
    # automatic build turned off: the push is received but ignored for that branch
    fx = next(x for x in c.get(f"/api/projects/{p['id']}", headers=H).json()["branches"] if x["name"] == "feat-x")
    assert fx["auto_build"] is True
    assert c.patch(f"/api/branches/{fx['id']}", headers=H, json={"auto_build": False}).json()["auto_build"] is False
    body2 = body.replace(b"a" * 40, b"b" * 40)
    sig2 = "sha256=" + hmac.new(p["webhook_secret"].encode(), body2, hashlib.sha256).hexdigest()
    off = c.post("/api/webhooks/github", content=body2, headers={"X-Hub-Signature-256": sig2, "X-GitHub-Event": "push"}).json()
    assert off["builds"] == [] and off["skipped"][0]["branch"] == "feat-x"
    assert c.patch(f"/api/branches/{fx['id']}", headers=H, json={"auto_build": True}).json()["auto_build"] is True

    # dev -> staging copies production
    proj = c.get(f"/api/projects/{p['id']}", headers=H).json()
    dev = next(x for x in proj["branches"] if x["name"] == "feat-x")
    assert c.patch(f"/api/branches/{dev['id']}", headers=H, json={"stage": "prod"}).status_code == 400
    assert c.patch(f"/api/branches/{dev['id']}", headers=H, json={"stage": "staging"}).json()["stage"] == "staging"
    rb = c.post(f"/api/branches/{dev['id']}/builds", headers=H).json()
    log = wait_build(c, rb["id"])["log"]
    assert "copying the production database" in log and "neutralize" in log

    # merge into production deploys prod with a pre-deploy backup
    m = c.post(f"/api/branches/{dev['id']}/merge", headers=H)
    assert m.status_code == 202
    assert "Backup pre-deploy" in wait_build(c, m.json()["id"])["log"]

    # manual backup + restore into staging
    bk = c.post(f"/api/projects/{p['id']}/backups", headers=H, json={})
    assert bk.status_code == 201 and bk.json()["status"] == "done" and bk.json()["size_bytes"] > 0
    rs = c.post(f"/api/backups/{bk.json()['id']}/restore", headers=H, json={"branch_id": dev["id"]})
    rlog = wait_build(c, rs.json()["id"])["log"]
    assert "Restoring backup" in rlog and "neutralize" in rlog
    kinds = {x["kind"] for x in c.get(f"/api/projects/{p['id']}/backups", headers=H).json()}
    assert kinds == {"manual", "pre-deploy"}

    # metrics, live logs over websocket, shell
    assert c.get(f"/api/branches/{prod['id']}/metrics", headers=H).json()["status"] == "running"
    with c.websocket_connect(f"/api/ws/builds/{first['id']}?token=t0k") as ws:
        assert "Build finished: success" in ws.receive_text()
    with c.websocket_connect(f"/api/ws/branches/{prod['id']}/shell?token=t0k") as ws:
        ws.send_text("ls")
        assert ws.receive_json()["exit_code"] == 0

    # prod branch cannot be deleted, dev can; project deletion cleans up
    assert c.delete(f"/api/branches/{prod['id']}", headers=H).status_code == 400
    assert c.delete(f"/api/branches/{dev['id']}", headers=H).status_code == 204
    assert c.delete(f"/api/projects/{p['id']}", headers=H).status_code == 400  # name not typed
    assert c.delete(f"/api/projects/{p['id']}?confirm=altro", headers=H).status_code == 400
    assert c.delete(f"/api/projects/{p['id']}?confirm={p['name']}&with_backups=true", headers=H).status_code == 204
    time.sleep(0.2)
    assert not get_runtime().containers
    assert not [d for d in get_runtime().dbs if d.startswith(p["name"].replace("-", "_") + "__")]
    assert not (names.backups_dir() / p["name"]).exists()


def test_labels_and_commands():
    from types import SimpleNamespace

    from app import odoo
    p = SimpleNamespace(name="shop", odoo_version="19.0", edition="community", addons_subdir="")
    b = SimpleNamespace(name="main", stage="prod")
    assert "--with-demo" in odoo.init_cmd(p, b, ["x"], True, True)
    assert "--without-demo=all" in odoo.init_cmd(SimpleNamespace(**{**vars(p), "odoo_version": "17.0"}), b, [], False, False)
    lab = odoo.labels(p, b)
    assert any(k.endswith("-ws.rule") for k in lab)  # websocket router with workers
    # staging and development get workers too, each with a memory cap; production keeps Odoo's limits
    for stage in ("staging", "dev"):
        sb = SimpleNamespace(name="feat", stage=stage, domains="")
        cmd = odoo.service_cmd(p, sb)
        assert cmd[cmd.index("--workers") + 1] == "2" and "--limit-memory-soft" in cmd
        assert any(k.endswith("-ws.rule") for k in odoo.labels(p, sb))
    assert "--limit-memory-soft" not in odoo.service_cmd(p, b)
    from app.config import settings
    old = settings.dev_workers, settings.prod_workers
    try:
        settings.dev_workers = 0
        dev = SimpleNamespace(name="feat", stage="dev", domains="")
        assert "--workers" not in odoo.service_cmd(p, dev) and not any(k.endswith("-ws.rule") for k in odoo.labels(p, dev))
        settings.dev_workers, settings.prod_workers = -1, 0      # a NAS without workers: none on dev either
        assert "--workers" not in odoo.service_cmd(p, dev)
        settings.prod_workers = 6                                  # like production, at most 2
        assert odoo.workers(dev) == 2
    finally:
        settings.dev_workers, settings.prod_workers = old


def test_failed_init_drops_database_and_reset(c):
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "shop-test"}).json()
    prod = p["branches"][0]
    first = c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]
    assert wait_build(c, first["id"])["status"] == "success"
    from app import names
    db = names.db_name("shop-test", prod["name"])
    assert db in rt.dbs

    # an init that fails leaves no half-created database behind
    orig = rt.run_task
    rt.run_task = lambda *a, **k: 1
    try:
        bd = c.post(f"/api/branches/{prod['id']}/reset", headers=H).json()
        done = wait_build(c, bd["id"])
    finally:
        rt.run_task = orig
    assert done["status"] == "failed"
    assert "incomplete" in done["log"] and db not in rt.dbs

    # next build starts from scratch and succeeds
    bd = c.post(f"/api/branches/{prod['id']}/builds", headers=H).json()
    log = wait_build(c, bd["id"])["log"]
    assert "creating the database" in log and db in rt.dbs


def test_fresh_install_skips_broken_modules(tmp_path):
    import asyncio
    from types import SimpleNamespace as N
    from app import builder

    def mod(n, deps):
        (tmp_path / n).mkdir()
        (tmp_path / n / "__manifest__.py").write_text(repr({"name": n, "depends": deps}))
    mod("good", ["base"]); mod("journal", ["account"]); mod("needs_journal", ["journal"]); mod("bad_acl", ["base"])

    rt = get_runtime()
    phase2 = []

    def fake_task(name, image, command, env, volumes, on_line, user=None):
        mods = command[command.index("-i") + 1].split(",")
        if "good" not in mods and "journal" not in mods and "bad_acl" not in mods:
            rt.dbs.add(command[command.index("-d") + 1])
            return 0  # pass 1
        phase2.append(mods)
        if "journal" in mods:
            on_line("INFO x odoo.modules.loading: Loading module journal (3/9)")
            on_line("Exception: Module loading journal failed: file journal/security/ir.model.access.csv could not be processed")
            return 255
        if "bad_acl" in mods:
            on_line('odoo.exceptions.UserError: Unable to install module "bad_acl" because an external dependency is not met')
            return 255
        return 0

    async def go():
        log = N(lines=[], errors=0, write=lambda l: log.lines.append(l), threadsafe=lambda: log.write)
        orig = rt.run_task
        rt.run_task = fake_task
        try:
            p = N(name="skiptest", odoo_version="19.0", edition="community", addons_subdir="", custom_image=None)
            b = N(name="main", stage="prod")
            rc = await builder._init_db(p, b, ["bad_acl", "good", "journal", "needs_journal"], ["account"],
                                        with_demo=False, tests=False, log=log, repo_dir=tmp_path)
            return rc, log.lines
        finally:
            rt.run_task = orig

    rc, lines = asyncio.run(go())
    assert rc == 0, lines
    assert phase2[-1] == ["base", "good"]
    text = "\n".join(lines)
    assert "journal: installation error" in text
    assert "depend on journal: needs_journal" in text
    assert "bad_acl: installation error -> UserError: Unable to install" in text
    assert "because of 2 modules with errors" in text
    assert not any(d.endswith("_pass1") for d in rt.dbs)


def test_backup_schedule_rules():
    from datetime import datetime, timedelta
    from app.backups import due
    now_l = datetime(2026, 12, 13, 4, 0)            # Sunday 04:00 local
    now_u = datetime(2026, 12, 13, 3, 0)
    assert due("daily", 3, None, now_l, now_u)
    assert not due("daily", 3, now_u - timedelta(hours=2), now_l, now_u)
    assert due("daily", 3, now_u - timedelta(hours=24), now_l, now_u)
    assert not due("daily", 5, now_u - timedelta(hours=24), now_l, now_u)   # before 05:00
    assert due("6h", 3, now_u - timedelta(hours=6), now_l, now_u)
    assert not due("6h", 3, now_u - timedelta(hours=4), now_l, now_u)
    assert due("weekly", 3, now_u - timedelta(days=7), now_l, now_u)       # Sunday after 03:00
    assert not due("weekly", 3, now_u - timedelta(days=7), now_l.replace(day=12), now_u)
    assert not due("off", 3, None, now_l, now_u)


def test_backup_settings_and_offsite(c):
    import asyncio
    from app import backups
    p = c.post("/api/projects", headers=H, json={"name": "bk-test"}).json()
    wait_build(c, c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"])
    assert p["backup_frequency"] == "daily" and p["offsite"] == []

    body = {"backup_frequency": "6h", "backup_hour": 2, "backup_keep_days": 30, "backup_staging": True,
            "offsite": [{"name": "NAS ufficio", "type": "sftp", "host": "100.64.0.5", "user": "forgia",
                         "password": "segreta", "path": "forgia-backups"}]}
    out = c.patch(f"/api/projects/{p['id']}", headers=H, json=body).json()
    assert out["backup_frequency"] == "6h" and out["backup_keep_days"] == 30
    [d] = out["offsite"]
    assert d["has_password"] is True and "password" not in d and d["id"] and d["enabled"] is True
    # saving again without the password keeps it
    body["offsite"][0].update(id=d["id"], password=None)
    out = c.patch(f"/api/projects/{p['id']}", headers=H, json=body).json()
    assert out["offsite"][0]["has_password"] is True
    assert c.post(f"/api/projects/{p['id']}/offsite/test", headers=H).json()["ok"] is True

    # a manual backup is copied off-site
    bk = c.post(f"/api/projects/{p['id']}/backups", headers=H, json={}).json()
    assert bk["offsite_status"] == "ok" and [r["status"] for r in bk["offsite_results"]] == ["ok"]
    calls = [x for x in get_runtime().calls if x[0] == "task" and x[1].startswith("rclone/")]
    assert any(cmd[0] == "copyto" for _, _, cmd in calls)
    assert any(cmd[0] == "obscure" for _, _, cmd in calls)

    # the scheduler makes a "scheduled" backup when due
    asyncio.run(backups.scheduled_backups())
    kinds = [x["kind"] for x in c.get(f"/api/projects/{p['id']}/backups", headers=H).json()]
    assert "scheduled" in kinds

    # turning the off-site copies off clears them
    out = c.patch(f"/api/projects/{p['id']}", headers=H, json={"offsite": []}).json()
    assert out["offsite"] == []


def test_many_offsite_destinations(c, monkeypatch):
    """Any number of destinations: each gets every backup, one failing does not stop the others."""
    import asyncio
    from app import backups
    p = c.post("/api/projects", headers=H, json={"name": "bk-molte"}).json()
    wait_build(c, c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"])
    dests = [{"name": f"NAS {i}", "type": "sftp", "host": f"10.0.0.{i}", "user": "f", "password": f"pw{i}"}
             for i in range(1, 8)]
    dests += [{"name": "Backblaze", "type": "s3", "endpoint": "https://s3.example.com", "bucket": "b",
               "access_key": "AK", "secret_key": "SK"},
              {"name": "Spento", "type": "sftp", "host": "10.9.9.9", "enabled": False}]
    out = c.patch(f"/api/projects/{p['id']}", headers=H, json={"offsite": dests}).json()["offsite"]
    assert len(out) == 9 and len({d["id"] for d in out}) == 9
    assert all(d["has_password"] for d in out[:7]) and out[7]["has_secret_key"] and not out[8]["enabled"]

    # removing one, editing another without retyping its secret, adding a new one
    ids = [d["id"] for d in out]
    keep = [dict(d, password=None) for d in out if d["name"] != "NAS 3"]
    keep[0]["host"] = "10.0.0.100"
    keep.append({"name": "Nuovo", "type": "s3", "endpoint": "https://s3.altro.it", "bucket": "c",
                 "access_key": "K2", "secret_key": "S2"})
    out = c.patch(f"/api/projects/{p['id']}", headers=H, json={"offsite": keep}).json()["offsite"]
    assert [d["name"] for d in out][-1] == "Nuovo" and "NAS 3" not in [d["name"] for d in out]
    assert out[0]["host"] == "10.0.0.100" and out[0]["id"] == ids[0] and out[0]["has_password"]
    from app.db import SessionLocal
    from app.models import Project
    with SessionLocal() as s:
        stored = s.get(Project, p["id"]).offsite
    assert stored[0]["password"] == "pw1" and stored[-1]["id"] not in ids

    sent = []
    real = backups._rclone

    def fake(cfg, args, out, volumes=None):
        if args[0] == "copyto":
            sent.append(cfg["name"])
            if cfg["name"] == "NAS 5":
                return 1, "connection refused"
        return real(cfg, args, out, volumes)
    monkeypatch.setattr(backups, "_rclone", fake)
    bk = c.post(f"/api/projects/{p['id']}/backups", headers=H, json={}).json()
    res = {r["name"]: r["status"] for r in bk["offsite_results"]}
    assert "Spento" not in res and len(res) == 8            # the disabled one is skipped
    assert res["NAS 5"] == "failed" and res["Nuovo"] == "ok" and bk["offsite_status"] == "partial"
    assert "NAS 5: connection refused" in bk["offsite_message"]
    assert sent.count("NAS 7") == 1 and sent.count("Nuovo") == 1   # the .dump (no .tgz in the fake runtime)

    # testing one destination being edited (stored secret, same id) and all of them at once
    r = c.post(f"/api/projects/{p['id']}/offsite/test", headers=H, json=dict(out[1], password=None)).json()
    assert r["ok"] is True and len(r["results"]) == 1
    r = c.post(f"/api/projects/{p['id']}/offsite/test", headers=H).json()
    assert len(r["results"]) == 9

    # retention runs on every enabled destination
    deletes = []
    monkeypatch.setattr(backups, "_rclone", lambda cfg, args, out, volumes=None: (deletes.append(cfg["name"])
                                                                                  if args[0] == "delete" else None) or (0, ""))
    c.patch(f"/api/projects/{p['id']}", headers=H, json={"backup_frequency": "6h"})
    asyncio.run(backups.scheduled_backups())
    assert len(deletes) == 8 and "Spento" not in deletes


def test_single_offsite_from_older_version():
    """Before, a project had one destination stored as a dict: it becomes the first of the list."""
    from app import backups
    old = {"type": "sftp", "host": "nas", "user": "u", "password": "x", "path": "forgia-backups"}
    [d] = backups.destinations(old)
    assert d["id"] == "d1" and d["enabled"] is True and d["host"] == "nas"
    [pub] = backups.offsite_public(old)
    assert pub["has_password"] is True and "password" not in pub
    # the console sends it back with its id and no password: the stored one stays
    [m] = backups.merge_destinations(old, [dict(pub, password=None)])
    assert m["password"] == "x"
    assert backups.destinations({}) == [] and backups.destinations(None) == []
    assert backups.merge_destinations(old, [{"type": ""}]) == []


def test_project_from_older_version_still_loads():
    """Rows migrated from before the backup columns existed hold NULL there."""
    from datetime import datetime
    from types import SimpleNamespace
    from app.api import project_out
    old = SimpleNamespace(id=1, name="vecchio", repo=None, git_token=None, odoo_version="19.0", edition="enterprise",
                          addons_subdir="", auto_branches=False, run_tests=False, webhook_secret="s",
                          backup_frequency=None, backup_hour=None, backup_keep_days=None, backup_staging=None,
                          offsite=None, created_at=datetime(2026, 12, 1), branches=[])
    out = project_out(old)
    assert out.repo is None and out.backup_frequency == "daily" and out.backup_hour == 3
    assert out.offsite == []


def test_staging_waits_for_production(c):
    """Staging must not copy a production that is being built or whose build failed."""
    import asyncio
    from types import SimpleNamespace
    from app import builder
    from app.db import SessionLocal
    from app.models import Build
    p = c.post("/api/projects", headers=H, json={"name": "attesa"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    log = builder.BuildLog.__new__(builder.BuildLog)
    log.lines = []
    log.write = log.lines.append
    pb = SimpleNamespace(id=prod["id"], name=prod["name"])
    assert asyncio.run(builder._prod_ready(pb, log)) is True          # last build succeeded

    with SessionLocal() as s:
        bd = Build(branch_id=prod["id"], status="running", message="x")
        s.add(bd); s.commit(); bid = bd.id

    async def finish_later():
        await asyncio.sleep(1.5)
        with SessionLocal() as s:
            s.get(Build, bid).status = "failed"; s.commit()

    async def go():
        t = asyncio.create_task(finish_later())
        ok = await builder._prod_ready(pb, log)
        await t
        return ok
    assert asyncio.run(go()) is False                                 # waited, then saw the failure
    text = "\n".join(log.lines)
    assert "Waiting for the production build" in text
    assert "the latest production build" in text


def test_leftover_prod_database_is_recreated(c):
    """A production database whose branch never built successfully is a leftover: start over."""
    from app.db import SessionLocal
    from app.models import Build
    p = c.post("/api/projects", headers=H, json={"name": "avanzo"}).json()
    prod = p["branches"][0]
    first = c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"]
    wait_build(c, first)
    with SessionLocal() as s:   # pretend the first install was interrupted
        s.get(Build, first).status = "failed"; s.commit()
    bid = c.post(f"/api/branches/{prod['id']}/builds", headers=H, json={}).json()["id"]
    out = wait_build(c, bid)
    log = c.get(f"/api/builds/{bid}", headers=H).json()["log"]
    assert "never worked" in log and "creating the database" in log, log
    assert out["status"] in ("success", "warning")
    # once it worked, the next build updates it instead of recreating it
    bid = c.post(f"/api/branches/{prod['id']}/builds", headers=H, json={}).json()["id"]
    wait_build(c, bid)
    log = c.get(f"/api/builds/{bid}", headers=H).json()["log"]
    assert "never worked" not in log and "Backup pre-deploy" in log


def test_blames_the_module_whose_file_failed():
    """Real Odoo 19 output: the traceback goes through other modules' code, but the data
    file being parsed belongs to loyalty_product_report, which is the one to skip."""
    from app.builder import _error_reason, _failed_module
    lines = [
        '  File "/mnt/extra-addons/hr_contract_cycle/models/hr.py", line 12, in create',
        '  File "/usr/lib/python3/dist-packages/odoo/addons/bardini_micron/models/x.py", line 3, in f',
        "ValueError: External ID not found in the system: base.menu_reporting",
        "    raise ParseError('while parsing %s:%s, somewhere inside\\n%s' % (",
        "odoo.tools.convert.ParseError: while parsing /mnt/extra-addons/loyalty_product_report/views/"
        "loyalty_product_report_wizard_views.xml:78, somewhere inside",
        '<menuitem id="menu_loyalty_product_report" parent="base.menu_reporting"/>',
    ]
    mods = {"hr_contract_cycle", "bardini_micron", "loyalty_product_report"}
    assert _failed_module(lines, mods) == "loyalty_product_report"
    assert _error_reason(lines) == "External ID not found in the system: base.menu_reporting"
    acl = ["Exception: Module loading l10n_it_x failed: file l10n_it_x/security/ir.model.access.csv could not be processed:",
           "Missing required value for the field 'Model' (model_id)."]
    assert _failed_module(acl, {"l10n_it_x", "other"}) == "l10n_it_x"


def test_build_log_in_parts(c):
    p = c.post("/api/projects", headers=H, json={"name": "logparti"}).json()
    bid = c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"]
    wait_build(c, bid)
    full = c.get(f"/api/builds/{bid}", headers=H).json()
    n = full["total_lines"]
    assert n > 3 and full["offset"] == 0 and len(full["log"].split("\n")) == n
    part = c.get(f"/api/builds/{bid}?after={n - 2}", headers=H).json()
    assert part["offset"] == n - 2 and part["log"].split("\n") == full["log"].split("\n")[-2:]
    assert c.get(f"/api/builds/{bid}?after={n + 50}", headers=H).json()["log"] == ""


def test_new_databases_get_italian():
    from types import SimpleNamespace
    from app import odoo
    p = SimpleNamespace(name="x", odoo_version="19.0", edition="community", addons_subdir="", custom_image=None)
    b = SimpleNamespace(name="main", stage="prod")
    assert "--load-language=it_IT" in odoo.init_cmd(p, b, ["m"], with_demo=False, tests=False)
    assert not any(a.startswith("--load-language") for a in odoo.update_cmd(p, b, ["m"]))


def test_import_from_odoosh(c):
    import zipfile
    from pathlib import Path
    p = c.post("/api/projects", headers=H, json={"name": "importa"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    d = Path(TMP) / "backups" / "imports"
    with zipfile.ZipFile(d / "odoosh-20261213.zip", "w") as z:
        z.writestr("dump.sql", "select 1;")
        z.writestr("filestore/ab/abc", b"x")
    lst = c.get("/api/imports", headers=H).json()
    assert [f["name"] for f in lst["files"]] == ["odoosh-20261213.zip"] and lst["free_bytes"] > 0
    assert c.post(f"/api/branches/{prod['id']}/import", headers=H, json={"file": "../etc/passwd"}).status_code == 400
    assert c.post(f"/api/branches/{prod['id']}/import", headers=H, json={"file": "manca.zip"}).status_code == 404
    bid = c.post(f"/api/branches/{prod['id']}/import", headers=H, json={"file": "odoosh-20261213.zip"}).json()["id"]
    out = wait_build(c, bid)
    log = c.get(f"/api/builds/{bid}", headers=H).json()["log"]
    assert out["status"] in ("success", "warning"), log
    assert "Import completed" in log and "Neutralization" in log
    assert not (d / "odoosh-20261213.zip").exists()          # removed to free the disk
    task = [x for x in get_runtime().calls if x[0] == "task" and x[2][:2] == ["python3", "-c"]][-1]
    assert task[2][3] == "/imports/odoosh-20261213.zip" and task[2][4].startswith("importa__")
    neutr = [x for x in get_runtime().calls if x[0] == "task" and x[2][:2] == ["odoo", "neutralize"]]
    assert neutr


def test_upload_in_chunks_and_resume(c):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("dump.sql", "select 1;" * 5000)
        z.writestr("filestore/ab/x", b"y" * 3000)
    data = buf.getvalue()
    meta = {"name": "backup odoo.sh.zip", "size": len(data), "modified": 123}
    up = c.post("/api/imports/upload", headers=H, json=meta).json()
    assert up["received"] == 0
    half = len(data) // 2
    r = c.put(f"/api/imports/upload/{up['id']}?offset=0", headers=H, content=data[:half]).json()
    assert r["received"] == half
    # the connection drops; the same file restarts where it stopped
    again = c.post("/api/imports/upload", headers=H, json=meta).json()
    assert again["id"] == up["id"] and again["received"] == half
    assert c.put(f"/api/imports/upload/{up['id']}?offset=0", headers=H, content=data[:10]).json()["resync"]
    c.put(f"/api/imports/upload/{up['id']}?offset={half}", headers=H, content=data[half:])
    fin = c.post(f"/api/imports/upload/{up['id']}/finish", headers=H).json()
    assert fin["name"].startswith("odoosh-") and fin["filestore"] is True
    assert fin["name"] in [f["name"] for f in c.get("/api/imports", headers=H).json()["files"]]
    # not a zip
    bad = c.post("/api/imports/upload", headers=H, json={"name": "x.zip", "size": 4}).json()
    c.put(f"/api/imports/upload/{bad['id']}?offset=0", headers=H, content=b"nope")
    assert c.post(f"/api/imports/upload/{bad['id']}/finish", headers=H).status_code == 400
    assert c.post("/api/imports/upload", headers=H, json={"name": "x.tar", "size": 4}).status_code == 400


def test_system_page(c):
    from app.runtime import get_runtime
    rt = get_runtime()
    o = c.get("/api/system", headers=H).json()
    assert o["disk"]["total"] > 0 and o["cpus"] >= 1 and any(x["name"] == "forgia-api" for x in o["containers"])
    sp = c.get("/api/system/space", headers=H).json()
    assert sp["databases"] and "images" in sp and isinstance(sp["folders"], list)
    assert c.get("/api/system/logs?name=forgia-api", headers=H).status_code == 200
    assert c.get("/api/system/logs?name=distrgelato-db", headers=H).status_code == 404   # not Forgia's
    # cleanup: leftovers are proposed, things in use or of live branches are not
    rt.dbs.add("vecchio__main_123_pass1")
    plan = c.get("/api/system/cleanup", headers=H).json()
    ids = {i["id"] for i in plan["items"]}
    assert "db:vecchio__main_123_pass1" in ids and "image:forgia-old:19.0-abc" in ids
    assert "image:odoo:19.0" not in ids and "volume:forgia-sparito-main-x-data" in ids
    live = {x["name"] for x in sp["databases"] if x["owner"]}
    assert live and not any(i == "db:" + n for n in live for i in ids)   # databases of live branches stay
    r = c.post("/api/system/cleanup", headers=H, json={"ids": ["db:vecchio__main_123_pass1", "db:postgres"]}).json()
    assert r["done"] == ["db:vecchio__main_123_pass1"] and r["failed"][0]["id"] == "db:postgres"
    assert "vecchio__main_123_pass1" not in rt.dbs
    # disk: dry run first, then apply
    chk = c.get("/api/system/disk", headers=H).json()
    assert chk["can_grow"] and "PIANO" in chk["output"] and chk["result"] == "plan"
    assert "FATTO" in c.post("/api/system/disk/grow", headers=H).json()["output"]
    assert c.get("/api/system", headers={}).status_code == 401


@__import__("pytest").mark.skipif(__import__("sys").platform == "win32", reason="needs POSIX file permissions, atomic rename and symlinks")
def test_enterprise_download_and_update(c, tmp_path):
    import subprocess
    from app import enterprise
    from app.config import settings
    from app.runtime import get_runtime
    up = tmp_path / "upstream"
    def git(*a, cwd=up):
        subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
    up.mkdir(); git("init", "-q", "-b", "19.0")
    git("config", "user.email", "t@t"); git("config", "user.name", "t")
    for m in ("web_enterprise", "web_gantt"):
        (up / m).mkdir(); (up / m / "__manifest__.py").write_text("{'name': '%s'}" % m)
    git("add", "."); git("commit", "-q", "-m", "prima versione")
    root = tmp_path / "enterprise"
    (root / "19.0" / "web_enterprise").mkdir(parents=True)       # downloaded by an older Forgia
    (root / "19.0" / "web_enterprise" / "__manifest__.py").write_text("{}")
    old_dir, old_url = settings.enterprise_dir, enterprise.REPO_URL
    settings.enterprise_dir, enterprise.REPO_URL = str(root), str(up)
    try:
        c.post("/api/projects", headers=H, json={"name": "ent", "edition": "enterprise", "odoo_version": "19.0",
                                                  "git_token": "segretissimo"})
        st = c.get("/api/system/enterprise", headers=H).json()
        v = next(x for x in st["releases"] if x["version"] == "19.0")
        assert v["present"] and "commit" not in v and "ent" in v["projects"]
        def run():
            assert c.post("/api/system/enterprise/19.0/update", headers=H).status_code == 202
            for _ in range(200):
                j = c.get("/api/system/enterprise", headers=H).json()["job"]
                if not j["running"]:
                    return j
                time.sleep(0.05)
            raise AssertionError("download bloccato")
        j = run()
        assert j["rc"] == 0, j["lines"]
        text = "\n".join(j["lines"])
        assert "segretissimo" not in text and "prima versione" in text
        assert (root / "19.0").is_symlink() and (root / "19.0" / "web_gantt").is_dir()
        assert any(p.name.startswith("19.0@precedente-") for p in root.iterdir())
        v = next(x for x in c.get("/api/system/enterprise", headers=H).json()["releases"] if x["version"] == "19.0")
        assert v["subject"] == "prima versione" and v["modules"] == 2
        assert "Gia' aggiornato" in "\n".join(run()["lines"])
        # Odoo publishes a change: a new release, the link moves, the old one becomes removable
        (up / "web_gantt" / "x.py").write_text("# fix"); git("add", "."); git("commit", "-q", "-m", "correzione gantt")
        j = run(); assert j["rc"] == 0, j["lines"]
        rels = sorted(p.name for p in root.iterdir() if "@" in p.name)
        assert len(rels) == 3
        # an instance created before releases existed mounts "19.0" itself: keep everything
        get_runtime().mounts = {str(root / "19.0")}
        assert not [i for i in c.get("/api/system/cleanup", headers=H).json()["items"] if i["kind"] == "Enterprise"]
        get_runtime().mounts = set()
        items = [i for i in c.get("/api/system/cleanup", headers=H).json()["items"] if i["kind"] == "Enterprise"]
        assert len(items) == 2 and all(str((root / "19.0").resolve().name) != i["name"] for i in items)
        r = c.post("/api/system/cleanup", headers=H, json={"ids": [i["id"] for i in items]}).json()
        assert len(r["done"]) == 2 and (root / "19.0" / "web_gantt" / "x.py").exists()
        assert c.post("/api/system/enterprise/19.0;rm/update", headers=H).status_code == 400
        # the same download through the scheduled update: nothing new upstream, Enterprise only for 19.0
        assert c.post("/api/system/updates/19.0/run", headers=H).status_code == 202
        j = _wait_update(c)
        assert j["rc"] == 0, j["lines"]
        v = next(x for x in c.get("/api/system/updates", headers=H).json()["versions"] if x["version"] == "19.0")
        assert v["last_enterprise"] == "unchanged" and v["last_community"] == "" and v["enterprise_release"]["present"]
        for i, msg in enumerate(["[IMP] web_gantt: drag and drop of many records",
                                 "[FIX] account_accountant: traceback when reconciling a refund",
                                 "[FIX] web_studio: typo in a label",
                                 "[FIX] website: prevent XSS in the snippet options",
                                 "altra correzione"]):
            (up / "web_gantt" / f"y{i}.py").write_text("# fix"); git("add", "."); git("commit", "-q", "-m", msg)
        c.post("/api/system/updates/19.0/run", headers=H)
        j = _wait_update(c)
        v = next(x for x in c.get("/api/system/updates", headers=H).json()["versions"] if x["version"] == "19.0")
        assert v["last_status"] == "updated" and v["enterprise_release"]["subject"] == "altra correzione"
        assert v["changes"]["enterprise"]["total"] == 5, j["lines"]
        assert v["changes"]["enterprise"]["counts"] == {"security": 1, "fix": 2, "improvement": 1, "other": 1,
                                                        "important": 1}
        rep = c.get("/api/system/updates/19.0/changes", headers=H).json()["enterprise"]
        assert [i["category"] for i in rep["items"]] == ["security", "fix", "fix", "improvement", "other"]
        assert rep["items"][0]["module"] == "website" and rep["items"][1]["important"]
        assert rep["items"][1]["module"] == "account_accountant"
        assert rep["items"][0]["url"].startswith("https://github.com/odoo/enterprise/commit/")
        assert "correzione gantt" not in [i["subject"] for i in rep["items"]]  # older than the release in use
        assert any("Novita' enterprise: 5 commit" in line for line in j["lines"])
        # changelog turned off: no history, the previous report stays
        c.put("/api/system/updates/19.0", headers=H, json={"changelog": False})
        (up / "web_gantt" / "z.py").write_text("# z"); git("add", "."); git("commit", "-q", "-m", "[FIX] web: z")
        c.post("/api/system/updates/19.0/run", headers=H)
        _wait_update(c)
        rep2 = c.get("/api/system/updates/19.0/changes", headers=H).json()["enterprise"]
        assert rep2["total"] == 5
        assert c.post("/api/system/enterprise/19.0/update", headers=H).status_code == 202  # old button still works
        _wait_update(c)
    finally:
        settings.enterprise_dir, enterprise.REPO_URL = old_dir, old_url


def test_shell_has_psql_connection(c):
    from app.runtime import get_runtime
    p = c.post("/api/projects", headers=H, json={"name": "shellpsql"}).json()
    b = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{b['id']}/builds", headers=H).json()[0]["id"])
    with c.websocket_connect(f"/api/ws/branches/{b['id']}/shell?token=t0k") as ws:
        ws.send_text('psql -c "select 1"')
        r = ws.receive_json()
    assert r["exit_code"] == 0
    call = [x for x in get_runtime().calls if x[0] == "exec"][-1]
    assert call[2] == 'psql -c "select 1"' and call[3]["PGDATABASE"].startswith("shellpsql__")
    assert call[3]["PGHOST"] and call[3]["PGPASSWORD"] is not None and call[3]["PAGER"] == "cat"


def test_metrics_history(c):
    from datetime import timedelta
    from app import metrics
    from app.models import utcnow
    p = c.post("/api/projects", headers=H, json={"name": "metriche"}).json()
    b = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{b['id']}/builds", headers=H).json()[0]["id"])
    rows = metrics.snapshot()                       # the server plus the running branch
    assert rows[0][0] == "host" and any(r[0] == f"b:{b['id']}" for r in rows)
    now = utcnow().replace(second=0, microsecond=0)
    t = f"b:{b['id']}"
    from app.db import SessionLocal as _SL; from app.models import MetricSample as _MS; from sqlalchemy import delete as _del
    with _SL() as _s:
        _s.execute(_del(_MS).where(_MS.target == t)); _s.commit()
    for i in range(24 * 60):                        # one sample a minute for the last day
        cpu = 90.0 if i == 300 else 10.0
        metrics.record([(t, cpu, 500 + (i % 60), 2048)], now - timedelta(minutes=i))
    with _SL() as _s:
        _s.execute(_del(_MS).where(_MS.target == t, _MS.mem > 559)); _s.commit()
    day = c.get(f"/api/branches/{b['id']}/metrics/history", headers=H).json()
    assert day["resolution"] == "minuto" and 100 < len(day["points"]) <= 300
    assert day["summary"]["cpu_max"] == 90.0 and day["summary"]["mem_max"] == 559
    assert day["summary"]["cpu_max_at"].startswith((now - timedelta(minutes=300)).isoformat()[:16])
    assert any(pt["cpu_max"] == 90.0 for pt in day["points"]) and all(pt["cpu"] < 90 for pt in day["points"])
    # older than the per-minute window: hourly summaries
    old = (now - timedelta(days=60)).replace(minute=0)
    metrics.record([(t, 20.0, 800, 2048)], old + timedelta(minutes=5))
    metrics.record([(t, 60.0, 900, 2048)], old + timedelta(minutes=35))
    metrics.summarise_hour(old)
    metrics.prune()
    frm = (old - timedelta(days=1)).isoformat()
    to = (old + timedelta(days=1)).isoformat()
    h = c.get(f"/api/branches/{b['id']}/metrics/history?frm={frm}&to={to}", headers=H).json()
    assert h["resolution"] == "ora" and h["points"][0]["cpu"] == 40.0 and h["points"][0]["cpu_max"] == 60.0
    assert c.get(f"/api/branches/{b['id']}/metrics/history?frm={to}&to={frm}", headers=H).status_code == 400
    assert c.get("/api/system/metrics?frm=ieri", headers=H).status_code == 400
    assert c.get("/api/system/metrics", headers=H).json()["target"] == "host"


def test_top_consumers(c):
    from datetime import timedelta
    from app import metrics
    from app.models import utcnow
    rows = metrics.snapshot()
    assert any(r[0] == "c:distrgelato-backend-1" and r[4] == "distrgelato" for r in rows)   # other projects too
    now = utcnow().replace(second=0, microsecond=0) - timedelta(days=2)    # a window no other test writes to
    for i in range(120):
        t = now + timedelta(minutes=i)
        batch = [("host", 50.0, 5000, 8000, ""), ("c:pesante", 30.0, 2000, 8000, "odoo19"),
                 ("c:leggero", 2.0, 100, 8000, "forgia-backend")]
        if i < 12:                                             # short burst, running only 10% of the time
            batch.append(("c:breve", 40.0, 300, 8000, "grafana-haccp"))
        metrics.record(batch, t)
    r = c.get(f"/api/system/metrics/top?frm={now.isoformat()}&to={(now + timedelta(minutes=119)).isoformat()}",
              headers=H).json()
    names_ = [i["name"] for i in r["items"]]
    assert names_[0] == "pesante" and names_.index("breve") > 0
    breve = next(i for i in r["items"] if i["name"] == "breve")
    assert breve["running_share"] == 0.1 and breve["cpu_avg"] == 4.0 and breve["cpu_max"] == 40.0
    assert r["host"]["cpu_avg"] == 50.0 and r["rest"]["cpu_avg"] == 14.0 and r["rest"]["mem_avg"] == 2870
    assert next(i for i in r["items"] if i["name"] == "pesante")["group"] == "odoo19"


def test_missing_production_database_is_never_recreated(c):
    from app.runtime import get_runtime
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "protetta"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    db = next(d for d in rt.dbs if d.startswith("protetta__"))
    rt.dbs.discard(db)                     # Postgres says "no such database" (e.g. it misreads)
    bid = c.post(f"/api/branches/{prod['id']}/builds", headers=H, json={}).json()["id"]
    out = wait_build(c, bid)
    log = c.get(f"/api/builds/{bid}", headers=H).json()["log"]
    assert out["status"] == "failed" and "cannot be found" in log and "creating the database" not in log
    # a staging must not start empty either
    st = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "prova-st", "stage": "staging"}).json()
    sb = c.get(f"/api/branches/{st['id']}/builds", headers=H).json()[0]["id"]
    assert wait_build(c, sb)["status"] == "failed"
    slog = c.get(f"/api/builds/{sb}", headers=H).json()["log"]
    assert "nessuna produzione da copiare" not in slog and "Passo 1" not in slog
    # an explicit reset still recreates it
    rid = c.post(f"/api/branches/{prod['id']}/reset", headers=H).json()["id"]
    assert wait_build(c, rid)["status"] in ("success", "warning") and db in rt.dbs


def test_copied_files_belong_to_odoo():
    import asyncio
    from app import backups
    from app.runtime import get_runtime
    rt = get_runtime()
    seen = []
    orig = rt.run_task
    rt.run_task = lambda name, image, cmd, env, vols, out, *a, **k: seen.append(cmd[2]) or 0
    try:
        asyncio.run(backups.copy_filestore("a", "main", "a", "staging"))
        asyncio.run(backups.restore_filestore("a", "main", "a/x"))
    finally:
        rt.run_task = orig
    assert all("chown 101:101 /" in c and "chown -R 101:101 /" in c and "stat -c" not in c for c in seen)


def test_every_build_fixes_file_owner(c):
    from app.runtime import get_runtime
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "permessi"}).json()
    bid = c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"]
    wait_build(c, bid)
    fixes = [x for x in rt.calls if x[0] == "task" and x[2][:2] == ["sh", "-c"] and "chown -R 101:101 /fs/filestore" in x[2][2]]
    assert fixes


def test_update_creates_missing_tables():
    import asyncio
    from types import SimpleNamespace as N
    from app import builder
    from app.runtime import get_runtime
    rt = get_runtime()
    calls = []
    orig = rt.run_task
    def task(name, image, cmd, env, vols, on_line, *a, **k):
        calls.append(cmd)
        if "-u" in cmd and "ai" not in cmd[cmd.index("-u") + 1].split(","):
            on_line("2026-12-13 1 ERROR db odoo.registry: Model ai.embedding has no table.")
        return 0
    rt.run_task, rt.query_result = task, ["ai"]
    try:
        async def go():
            log = builder.BuildLog.__new__(builder.BuildLog)
            log.lines, log.errors = [], 0
            log.write = log.lines.append
            log.threadsafe = lambda: log.lines.append
            p = N(name="x", odoo_version="19.0", edition="enterprise", addons_subdir="", custom_image=None)
            b = N(name="main", stage="staging")
            rc = await builder._update(p, b, ["bardini_base"], log)
            return rc, log.lines
        rc, lines = asyncio.run(go())
    finally:
        rt.run_task, rt.query_result = orig, []
    us = [c[c.index("-u") + 1] for c in calls if "-u" in c]
    assert rc == 0 and us == ["bardini_base", "ai"]
    assert any("also updating ai" in l for l in lines)


@__import__("pytest").mark.skipif(__import__("sys").platform == "win32", reason="needs POSIX file permissions, atomic rename and symlinks")
def test_private_authority(c, tmp_path):
    import datetime as dt
    import subprocess
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from app import tls
    from app.config import settings
    old = (settings.cert_resolver, settings.base_domain, settings.data_dir)
    settings.cert_resolver, settings.base_domain, settings.data_dir = "self", "77-81-234-229.sslip.io", str(tmp_path)
    try:
        st = tls.ensure()
        d = tmp_path / "tls"
        assert st["enabled"] and (d / "traefik" / "dynamic.yml").exists()
        assert oct((d / "ca.key").stat().st_mode)[-3:] == "600"
        ca = x509.load_pem_x509_certificate((d / "ca.crt").read_bytes())
        nc = ca.extensions.get_extension_for_class(x509.NameConstraints)
        assert nc.critical and [n.value for n in nc.value.permitted_subtrees] == ["77-81-234-229.sslip.io"]
        def verify(cert_path, host):
            r = subprocess.run(["openssl", "verify", "-x509_strict", "-CAfile", str(d / "ca.crt"),
                                "-verify_hostname", host, str(cert_path)], capture_output=True, text=True)
            return r.returncode == 0, r.stdout + r.stderr
        for host in ("console.77-81-234-229.sslip.io", "bardininuovo-19-staging.77-81-234-229.sslip.io"):
            ok, out = verify(d / "traefik" / "server.crt", host)
            assert ok, out
        # same CA signing another site: refused thanks to the name constraint
        ca_key = serialization.load_pem_private_key((d / "ca.key").read_bytes(), None)
        k = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        evil = (x509.CertificateBuilder().subject_name(x509.Name([])).issuer_name(ca.subject)
                .public_key(k.public_key()).serial_number(1).not_valid_before(now)
                .not_valid_after(now + dt.timedelta(days=30))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("www.banca.it")]), critical=True)
                .sign(ca_key, hashes.SHA256()))
        (tmp_path / "evil.crt").write_bytes(evil.public_bytes(serialization.Encoding.PEM))
        ok, out = verify(tmp_path / "evil.crt", "www.banca.it")
        assert not ok and "permitted subtree violation" in out.lower()
        # stable across restarts, renewed only when needed
        before = (d / "traefik" / "server.crt").read_bytes()
        tls.ensure()
        assert (d / "traefik" / "server.crt").read_bytes() == before
        r = c.get("/api/tls/ca.crt")                       # public, no token
        assert r.status_code == 200 and r.content == (d / "ca.crt").read_bytes()
        assert c.get("/api/system/tls", headers=H).json()["domain"] == "77-81-234-229.sslip.io"
    finally:
        settings.cert_resolver, settings.base_domain, settings.data_dir = old
    assert c.get("/api/tls/ca.crt").status_code == 404


def test_backup_download(c):
    p = c.post("/api/projects", headers=H, json={"name": "scarica"}).json()
    wait_build(c, c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"])
    bk = c.post(f"/api/projects/{p['id']}/backups", headers=H, json={}).json()
    r = c.get(f"/api/backups/{bk['id']}/download?part=db", headers=H)
    assert r.status_code == 200 and r.content.startswith(b"FAKEDUMP")
    assert "scarica-main" in r.headers["content-disposition"]
    assert c.get(f"/api/backups/{bk['id']}/download?part=../x", headers=H).status_code == 400
    assert c.get(f"/api/backups/{bk['id']}/download?part=db").status_code == 401


def test_delete_project_stops_build_and_keeps_backups_until_cleanup(c):
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "da-buttare", "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    assert c.post(f"/api/projects/{p['id']}/backups", headers=H, json={}).status_code == 201
    old, rt.delay = rt.delay, 0.5  # a slow build is still running when the project is deleted
    try:
        bd = c.post(f"/api/branches/{prod['id']}/builds", headers=H).json()
        time.sleep(0.1)
        assert c.delete(f"/api/projects/{p['id']}?confirm=da-buttare", headers=H).status_code == 204
    finally:
        rt.delay = old
    time.sleep(1.5)
    assert c.get(f"/api/builds/{bd['id']}", headers=H).status_code == 404
    assert not [n for n in rt.containers if n.startswith("forgia-da-buttare-")]
    assert not [d for d in rt.dbs if d.startswith("da_buttare__")]
    # backups were kept: they show up in the cleanup list, not ticked by default, and can go from there
    items = {i["id"]: i for i in c.get("/api/system/cleanup", headers=H).json()["items"]}
    assert items["backup:da-buttare"]["kind"] == "backup"
    assert c.post("/api/system/cleanup", headers=H, json={"ids": ["backup:da-buttare"]}).json()["done"] == ["backup:da-buttare"]
    assert not (names.backups_dir() / "da-buttare").exists()


def test_rename_production_branch(c):
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "rinomina", "odoo_version": "19.0",
                                                 "production_branch": "17.0"}).json()
    prod = p["branches"][0]
    first = wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    assert first["status"] == "success"
    c.post(f"/api/projects/{p['id']}/backups", headers=H, json={})
    # a push of the renamed branch made Forgia create a dev branch with the new name
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "main"}).json()
    wait_build(c, c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()[0]["id"])
    url = f"/api/branches/{prod['id']}/rename"
    assert c.post(url, headers=H, json={"name": "17.0"}).status_code == 400
    assert c.post(url, headers=H, json={"name": "bad name"}).status_code == 422
    assert c.post(url, headers=H, json={"name": "main"}).status_code == 409   # not confirmed
    old_db = names.db_name("rinomina", "17.0")
    r = c.post(url, headers=H, json={"name": "main", "replace": True})
    assert r.status_code == 202, r.text
    done = wait_build(c, r.json()["id"])
    assert done["status"] == "success", done["log"]
    assert done["commit"] == first["commit"]
    proj = c.get(f"/api/projects/{p['id']}", headers=H).json()
    assert [(b["id"], b["name"], b["stage"]) for b in proj["branches"]] == [(prod["id"], "main", "prod")]
    assert old_db not in rt.dbs and names.db_name("rinomina", "main") in rt.dbs
    restart = c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]
    assert restart["id"] != done["id"]
    assert wait_build(c, restart["id"])["status"] == "success"
    kinds = {(k["kind"], k["branch_name"]) for k in c.get(f"/api/projects/{p['id']}/backups", headers=H).json()}
    assert ("pre-rename", "main") in kinds and all(bn == "main" for _, bn in kinds)


def test_dbadmin_cookie_gate(c):
    # without the cookie Traefik's forwardAuth check refuses
    assert c.get("/api/dbadmin/check").status_code == 401
    assert c.post("/api/dbadmin/session").status_code == 401
    r = c.post("/api/dbadmin/session", headers=H)
    assert r.status_code == 200 and r.json()["url"].startswith("/db/?pgsql=")
    cookie = r.cookies.get("forgia_db")
    assert cookie and "httponly" in r.headers["set-cookie"].lower()
    assert c.get("/api/dbadmin/check", cookies={"forgia_db": cookie}).status_code == 200
    exp, sig = cookie.split(".")
    assert c.get("/api/dbadmin/check", cookies={"forgia_db": f"{int(exp) + 1}.{sig}"}).status_code == 401
    assert c.get("/api/dbadmin/check", cookies={"forgia_db": "0." + sig}).status_code == 401
    c.cookies.clear()


def test_dbadmin_tool_chosen_at_install(c, monkeypatch):
    from app.config import settings
    # installations made before the choice: Adminer with Odoo's own user, as before
    r = c.post("/api/dbadmin/session", headers=H).json()
    assert r["tool"] == "adminer" and r["user"] == settings.pg_user and r["ask_password"]
    assert r["password"] == settings.pg_password and not r["custom_password"]
    assert c.get("/api/system", headers=H).json()["db_tool"] == "adminer"
    # Adminer with the password chosen at install time: login filled with the dedicated user
    monkeypatch.setattr(settings, "db_password", "Scelta.123")
    r = c.post("/api/dbadmin/session", headers=H).json()
    assert r["user"] == "forgia" and r["password"] == "Scelta.123" and r["custom_password"]
    assert r["url"] == f"/db/?pgsql={settings.pg_container}&username=forgia" and r["ask_password"]
    # pgAdmin: already connected through the pgpass file, nothing to type; same cookie gate
    monkeypatch.setattr(settings, "db_tool", "pgadmin")
    r = c.post("/api/dbadmin/session", headers=H)
    j = r.json()
    assert j["tool"] == "pgadmin" and j["name"] == "pgAdmin" and j["url"] == "/db/" and not j["ask_password"]
    assert c.get("/api/dbadmin/check", cookies={"forgia_db": r.cookies.get("forgia_db")}).status_code == 200
    assert c.get("/api/system", headers=H).json()["db_tool"] == "pgadmin"
    # pgAdmin without a chosen password cannot read a pgpass file: it asks, and the console copies it
    monkeypatch.setattr(settings, "db_password", "")
    assert c.post("/api/dbadmin/session", headers=H).json()["ask_password"]
    # an unknown value in .env falls back to Adminer
    monkeypatch.setattr(settings, "db_tool", "phpmyadmin")
    assert c.post("/api/dbadmin/session", headers=H).json()["tool"] == "adminer"
    c.cookies.clear()


def _login(c, name, pw):
    r = c.post("/api/auth/login", json={"username": name, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_users_roles_and_audit(c):
    from app import accounts
    accounts._FAILS.clear()
    r = c.post("/api/projects", headers=H, json={"name": "ruoli", "odoo_version": "18.0"})
    p = r.json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    st = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "collaudo", "stage": "staging"}).json()
    altro = c.post("/api/projects", headers=H, json={"name": "altro-cliente", "odoo_version": "18.0"}).json()

    # the emergency token is an Admin; users are created by an Admin only
    me = c.get("/api/auth/me", headers=H).json()
    assert (me["username"], me["role"], me["emergency"]) == ("token", "admin", True)
    assert c.post("/api/users", headers=H, json={"username": "Bad Name", "password": "x" * 12}).status_code == 422
    assert c.post("/api/users", headers=H, json={"username": "anna", "password": "corta"}).status_code == 422
    assert c.post("/api/users", headers=H, json={"username": "anna", "password": "x" * 12, "role": "tester"}).status_code == 422
    ids = {}
    for name, role in (("anna", "admin"), ("tina", "user"), ("dario", "user"), ("pia", "user")):
        r = c.post("/api/users", headers=H, json={"username": name, "password": name * 4, "role": role})
        assert r.status_code == 201, r.text
        ids[name] = r.json()["id"]
    assert c.post("/api/users", headers=H, json={"username": "anna", "password": "y" * 12}).status_code == 409

    # collaborators: a role per project, set by the project's Admins
    for name, role in (("tina", "tester"), ("dario", "developer"), ("pia", "admin")):
        assert c.put(f"/api/projects/{p['id']}/members/{ids[name]}", headers=H, json={"role": role}).status_code == 200
    assert c.put(f"/api/projects/{p['id']}/members/{ids['anna']}", headers=H, json={"role": "tester"}).status_code == 400
    assert c.put(f"/api/projects/{p['id']}/members/{ids['tina']}", headers=H, json={"role": "boss"}).status_code == 422

    # sign-in: wrong password refused, right one gives a session
    assert c.post("/api/auth/login", json={"username": "tina", "password": "sbagliata!!"}).status_code == 401
    A, T, D, P = (_login(c, n, n * 4) for n in ("anna", "tina", "dario", "pia"))
    assert c.get("/api/auth/me", headers=T).json()["role"] == "user"

    # a collaborator sees only their projects; the others do not exist for them
    assert [x["name"] for x in c.get("/api/projects", headers=T).json()] == ["ruoli"]
    assert c.get(f"/api/projects/{altro['id']}", headers=T).status_code == 404
    assert c.get(f"/api/branches/{altro['branches'][0]['id']}/builds", headers=T).status_code == 404
    assert c.get(f"/api/projects/{altro['id']}/backups", headers=D).status_code == 404
    assert {x["name"] for x in c.get("/api/projects", headers=A).json()} >= {"ruoli", "altro-cliente"}
    seen = c.get(f"/api/projects/{p['id']}", headers=D).json()
    assert seen["webhook_secret"] == "" and seen["my_role"] == "developer" and len(seen["branches"]) == 2
    assert c.get(f"/api/projects/{p['id']}", headers=P).json()["webhook_secret"]

    # project Admin: settings and collaborators of their project, nothing of the server
    assert c.patch(f"/api/projects/{p['id']}", headers=P, json={"run_tests": False}).status_code == 200
    assert c.patch(f"/api/projects/{p['id']}", headers=T, json={"run_tests": False}).status_code == 403
    m = c.get(f"/api/projects/{p['id']}/members", headers=P).json()
    assert {x["username"]: x["role"] for x in m["members"]} == {"tina": "tester", "dario": "developer", "pia": "admin"}
    assert c.get(f"/api/projects/{p['id']}/members", headers=T).status_code == 403
    assert c.put(f"/api/projects/{p['id']}/members/{ids['pia']}", headers=P, json={"role": "tester"}).status_code == 400
    assert c.post("/api/projects", headers=P, json={"name": "nuovo"}).status_code == 403
    for hdr in (T, P):
        assert c.get("/api/system", headers=hdr).status_code == 403
        assert c.post("/api/dbadmin/session", headers=hdr).status_code == 403
        assert c.get("/api/users", headers=hdr).status_code == 403
        assert c.get("/api/imports", headers=hdr).status_code == 403

    # per stage: developer only dev, tester dev + staging, never production
    assert c.post(f"/api/branches/{prod['id']}/builds", headers=T).status_code == 403
    assert c.get(f"/api/branches/{prod['id']}/logs", headers=T).status_code == 403
    assert c.post(f"/api/projects/{p['id']}/backups", headers=T, json={}).status_code == 403
    assert c.post(f"/api/branches/{st['id']}/builds", headers=D).status_code == 403
    assert c.get(f"/api/branches/{st['id']}/logs", headers=D).status_code == 403
    assert c.get(f"/api/branches/{st['id']}/logs", headers=T).status_code == 200
    assert c.get(f"/api/branches/{prod['id']}/logs", headers=P).status_code == 200
    assert c.post(f"/api/projects/{p['id']}/branches", headers=D, json={"name": "s2", "stage": "staging"}).status_code == 403
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=D, json={"name": "feat-d", "stage": "dev"})
    assert dev.status_code == 201
    assert c.patch(f"/api/branches/{dev.json()['id']}", headers=D, json={"stage": "staging"}).status_code == 403
    assert c.post(f"/api/branches/{st['id']}/merge", headers=T).status_code == 403
    assert c.get(f"/api/branches/{prod['id']}/builds", headers=D).status_code == 200   # history is for everyone
    with c.websocket_connect(f"/api/ws/branches/{prod['id']}/shell?token={T['Authorization'][7:]}") as ws:
        with pytest.raises(Exception):
            ws.receive_text()

    # backups of production: not for testers, not even into their own branches
    bk = c.post(f"/api/projects/{p['id']}/backups", headers=P, json={}).json()
    assert c.get(f"/api/backups/{bk['id']}/download", headers=T).status_code == 403
    assert c.post(f"/api/backups/{bk['id']}/restore", headers=T, json={"branch_id": st["id"]}).status_code == 403
    assert c.delete(f"/api/backups/{bk['id']}", headers=T).status_code == 403

    # removing a collaborator hides the project at once
    assert c.delete(f"/api/projects/{p['id']}/members/{ids['dario']}", headers=P).status_code == 204
    assert c.get("/api/projects", headers=D).json() == []
    assert c.get(f"/api/projects/{p['id']}", headers=D).status_code == 404

    # role change and deactivation sign the user out
    assert c.patch(f"/api/users/{ids['anna']}", headers=A, json={"role": "user"}).status_code == 400
    assert c.delete(f"/api/users/{ids['anna']}", headers=A).status_code == 400
    assert c.patch(f"/api/users/{ids['tina']}", headers=A, json={"role": "admin"}).json()["role"] == "admin"
    assert c.get("/api/auth/me", headers=T).status_code == 401
    T = _login(c, "tina", "tina" * 4)
    assert c.get("/api/system", headers=T).status_code == 200
    assert c.patch(f"/api/users/{ids['dario']}", headers=A, json={"active": False}).status_code == 200
    assert c.get("/api/auth/me", headers=D).status_code == 401
    assert c.post("/api/auth/login", json={"username": "dario", "password": "dario" * 4}).status_code == 401
    assert c.get("/api/users", headers=A).json()[0]["projects"] >= 0

    # own password; logout ends the session
    assert c.post("/api/auth/password", headers=T, json={"current": "no", "new": "z" * 12}).status_code == 400
    assert c.post("/api/auth/password", headers=T, json={"current": "tina" * 4, "new": "z" * 12}).status_code == 204
    assert c.post("/api/auth/password", headers=H, json={"current": "", "new": "z" * 12}).status_code == 400
    assert c.post("/api/auth/logout", headers=T).status_code == 204
    assert c.get("/api/auth/me", headers=T).status_code == 401
    _login(c, "tina", "z" * 12)

    # deleting a user drops their collaborations too
    assert c.delete(f"/api/users/{ids['pia']}", headers=A).status_code == 204
    assert "pia" not in {x["username"] for x in c.get(f"/api/projects/{p['id']}/members", headers=A).json()["members"]}

    # the audit log says who did what
    ev = c.get("/api/audit", headers=A).json()
    acts = {(e["username"], e["action"]) for e in ev}
    for want in [("token", "project.create"), ("token", "user.create"), ("token", "member.set"), ("dario", "branch.create"),
                 ("pia", "backup.create"), ("pia", "member.remove"), ("anna", "user.update"), ("", "login.failed"),
                 ("tina", "login"), ("tina", "user.password"), ("tina", "logout"), ("pia", "project.update")]:
        assert want in acts, want
    assert all(e["username"] == "tina" for e in c.get("/api/audit?user=tina", headers=A).json())


def test_two_step_verification(c):
    import time as _t
    from app import accounts
    from app.auth import _hotp
    accounts._FAILS.clear()
    assert c.post("/api/users", headers=H, json={"username": "otto", "password": "otto" * 4}).status_code == 201
    O = _login(c, "otto", "otto" * 4)
    assert c.post("/api/auth/2fa/setup", headers=H).status_code == 400          # the token has no user
    st = c.post("/api/auth/2fa/setup", headers=O).json()
    assert st["uri"].startswith("otpauth://totp/") and "<svg" in st["qr_svg"]
    code = lambda dt=0: _hotp(st["secret"], int((_t.time() + dt) // 30))
    assert c.post("/api/auth/2fa/enable", headers=O, json={"code": "000000"}).status_code == 400
    assert c.post("/api/auth/2fa/enable", headers=O, json={"code": code()}).status_code == 204
    assert c.get("/api/auth/me", headers=O).json()["totp_enabled"] is True

    # password alone is no longer enough; a code is used once only
    r = c.post("/api/auth/login", json={"username": "otto", "password": "otto" * 4}).json()
    assert r == {"need_code": True}
    assert c.post("/api/auth/login", json={"username": "otto", "password": "otto" * 4, "code": "123456"}).status_code == 401
    nxt = code(30)  # the next step: still within the allowed drift
    assert c.post("/api/auth/login", json={"username": "otto", "password": "otto" * 4, "code": nxt}).status_code == 200
    assert c.post("/api/auth/login", json={"username": "otto", "password": "otto" * 4, "code": nxt}).status_code == 401
    accounts._FAILS.clear()

    # an Admin can reset it (lost phone); the user can switch it off with password + code
    uid = next(u["id"] for u in c.get("/api/users", headers=H).json() if u["username"] == "otto")
    assert c.patch(f"/api/users/{uid}", headers=H, json={"reset_2fa": True}).json()["totp_enabled"] is False
    assert "token" in c.post("/api/auth/login", json={"username": "otto", "password": "otto" * 4}).json()


def test_github_sign_in(c, monkeypatch):
    from app import accounts
    from app.config import settings
    accounts._FAILS.clear()
    assert c.get("/api/auth/options").json() == {"github": False}
    assert c.get("/api/auth/github/start", follow_redirects=False).status_code == 404
    monkeypatch.setattr(settings, "github_client_id", "cid")
    monkeypatch.setattr(settings, "github_client_secret", "csecret")
    assert c.get("/api/auth/options").json() == {"github": True}
    r = c.post("/api/users", headers=H, json={"username": "gina", "password": "gina" * 4, "github_login": "@Gina-Dev"})
    assert r.status_code == 201 and r.json()["github_login"] == "Gina-Dev"
    assert c.post("/api/users", headers=H, json={"username": "gina2", "password": "g" * 12,
                                                 "github_login": "gina-dev"}).status_code == 409

    async def fake_user(code, redirect_uri):
        assert redirect_uri.endswith("/api/auth/github/callback")
        return {"ok": "gina-dev", "x": "sconosciuto"}[code]
    monkeypatch.setattr(accounts, "_github_user", fake_user)

    start = c.get("/api/auth/github/start", follow_redirects=False)
    assert start.status_code == 302 and start.headers["location"].startswith("https://github.com/login/oauth/authorize?")
    state = start.headers["location"].split("state=")[1].split("&")[0]
    cookie = start.cookies.get(accounts.STATE_COOKIE)

    # forged state refused
    bad = c.get(f"/api/auth/github/callback?code=ok&state=altro", cookies={accounts.STATE_COOKIE: cookie},
                follow_redirects=False)
    assert bad.headers["location"].endswith("#login-error=state")
    # a GitHub account not linked to any user
    r = c.get(f"/api/auth/github/callback?code=x&state={state}", cookies={accounts.STATE_COOKIE: cookie},
              follow_redirects=False)
    assert r.headers["location"].endswith("#login-error=unknown")
    # the linked one gets a session
    r = c.get(f"/api/auth/github/callback?code=ok&state={state}", cookies={accounts.STATE_COOKIE: cookie},
              follow_redirects=False)
    tok = r.headers["location"].split("#login=")[1]
    assert c.get("/api/auth/me", headers={"Authorization": "Bearer " + tok}).json()["username"] == "gina"
    ev = c.get("/api/audit?user=gina", headers=H).json()
    assert ev[0]["action"] == "login" and "GitHub" in ev[0]["detail"]
    c.cookies.clear()


def test_login_throttle(c):
    from app import accounts
    accounts._FAILS.clear()
    for _ in range(5):
        assert c.post("/api/auth/login", json={"username": "nessuno", "password": "x"}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "nessuno", "password": "x"}).status_code == 429
    accounts._FAILS.clear()


def test_password_hash_roundtrip():
    from app.auth import check_password, hash_password
    h = hash_password("segreta-lunga")
    assert h.startswith("scrypt$") and "segreta" not in h
    assert check_password("segreta-lunga", h) and not check_password("altra", h) and not check_password("x", "rotto")


def test_backup_progress(c):
    """While a backup runs the console can read how far it is; a second one on the same branch is refused."""
    import asyncio
    import threading
    from pathlib import Path
    from app import backups
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "avanza"}).json()
    wait_build(c, c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"])
    assert c.get(f"/api/projects/{p['id']}/backups/running", headers=H).json() == []
    go, seen = threading.Event(), []
    orig = rt.dump_db

    def slow_dump(db, rel_file):  # writes half of the estimate, then waits to be let go
        f = Path(TMP) / "backups" / rel_file
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x" * int(rt.db_size(db) * backups.DUMP_RATIO / 2))
        go.wait(5)
        orig(db, rel_file)

    async def run():
        task = asyncio.create_task(backups.backup(p["id"], "avanza", "main", "manual"))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if backups.running(p["id"]) and backups.running(p["id"])[0]["done_bytes"]:
                break
        seen.extend(c.get(f"/api/projects/{p['id']}/backups/running", headers=H).json())
        seen.append(c.post(f"/api/projects/{p['id']}/backups", headers=H, json={}).status_code)
        go.set()
        return await task

    rt.dump_db = slow_dump
    try:
        asyncio.run(run())
    finally:
        rt.dump_db = orig
    r, busy = seen
    assert r["branch_name"] == "main" and r["phase"] == "db" and 40 <= r["percent"] <= 60, r
    assert busy == 409
    assert c.get(f"/api/projects/{p['id']}/backups/running", headers=H).json() == []
    assert c.post(f"/api/projects/{p['id']}/backups", headers=H, json={}).status_code == 201


def test_update_schedule_due():
    from datetime import datetime
    from types import SimpleNamespace as N
    from app.updates import due, slot
    armed = datetime(2026, 12, 1)
    daily = N(frequency="daily", hour=4, weekday=6, last_scheduled_at=None, armed_at=datetime(2026, 12, 16, 15, 0))
    # turned on at 15:00: today's 4:00 is already past, the first run is tomorrow at 4:00
    assert not due(daily, datetime(2026, 12, 16, 15, 5), datetime(2026, 12, 16, 15, 5))
    assert not due(daily, datetime(2026, 12, 17, 3, 59), datetime(2026, 12, 17, 3, 59))
    assert due(daily, datetime(2026, 12, 17, 4, 1), datetime(2026, 12, 17, 4, 1))
    daily.last_scheduled_at = datetime(2026, 12, 17, 4, 1)
    assert not due(daily, datetime(2026, 12, 17, 23, 0), datetime(2026, 12, 17, 23, 0))
    # server off at 4:00: caught up when it comes back
    assert due(daily, datetime(2026, 12, 18, 9, 0), datetime(2026, 12, 18, 9, 0))
    # weekly on Wednesday (2) at 22:00; 16/12/2026 is a Wednesday
    weekly = N(frequency="weekly", hour=22, weekday=2, last_scheduled_at=None, armed_at=armed)
    assert slot(weekly, datetime(2026, 12, 16, 21, 0)) == datetime(2026, 12, 9, 22, 0)
    assert slot(weekly, datetime(2026, 12, 16, 22, 30)) == datetime(2026, 12, 16, 22, 0)
    weekly.last_scheduled_at = datetime(2026, 12, 9, 22, 1)
    assert not due(weekly, datetime(2026, 12, 16, 21, 0), datetime(2026, 12, 16, 21, 0))
    assert due(weekly, datetime(2026, 12, 16, 22, 30), datetime(2026, 12, 16, 22, 30))
    assert not due(N(frequency="off", hour=4, weekday=6, last_scheduled_at=None, armed_at=armed),
                   datetime(2026, 12, 16, 5), datetime(2026, 12, 16, 5))


def _wait_update(c):
    for _ in range(200):
        j = c.get("/api/system/updates", headers=H).json()["job"]
        if not j.get("running"):
            return j
        time.sleep(0.05)
    raise AssertionError("aggiornamento bloccato")


def test_update_community_rebuilds_dev_never_prod(c):
    from app.runtime import get_runtime
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "agg-com", "odoo_version": "17.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-agg"}).json()
    st = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "st-agg", "stage": "staging"}).json()
    for b in (dev, st):
        for bd in c.get(f"/api/branches/{b['id']}/builds", headers=H).json():
            wait_build(c, bd["id"])
    count = {b["id"]: len(c.get(f"/api/branches/{b['id']}/builds", headers=H).json()) for b in (prod, dev, st)}

    v = next(x for x in c.get("/api/system/updates", headers=H).json()["versions"] if x["version"] == "17.0")
    assert v["frequency"] == "off" and "agg-com" in v["projects"] and v["image"] == "odoo:17.0"
    # validation
    assert c.put("/api/system/updates/17.0", headers=H, json={"frequency": "hourly"}).status_code == 422
    assert c.put("/api/system/updates/17.0", headers=H, json={"hour": 24}).status_code == 422
    assert c.put("/api/system/updates/17.0", headers=H, json={"rebuild": "prod"}).status_code == 422
    assert c.put("/api/system/updates/1x;rm", headers=H, json={}).status_code == 400
    assert c.post("/api/system/updates/17.0;rm/run", headers=H).status_code == 400
    r = c.put("/api/system/updates/17.0", headers=H, json={"frequency": "weekly", "weekday": 0, "hour": 5,
                                                            "enterprise": True, "community": True, "rebuild": "dev"})
    assert r.status_code == 200 and r.json()["rebuild"] == "dev"
    v = next(x for x in c.get("/api/system/updates", headers=H).json()["versions"] if x["version"] == "17.0")
    assert v["frequency"] == "weekly" and v["next_run"]

    # a new image on Docker Hub: pulled, the dev branch is rebuilt, staging and production are not
    from app import changelog
    rt.image_ids["odoo:17.0"] = "sha256:vecchia000000000000"
    rt.published["odoo:17.0"] = "sha256:nuova00000000000000"
    rt.releases.update({"sha256:vecchia000000000000": "20261201", "sha256:nuova00000000000000": "20261208"})
    asked = []
    def fake_github(url, params, token):
        asked.append((url, params))
        return [{"sha": f"{n:040x}", "commit": {"message": m + "\n\nbody", "committer": {"date": "2026-12-05T10:00:00Z"}}}
                for n, m in enumerate(["[FIX] stock: wrong amount on returns", "[IMP] sale: faster search",
                                       "[REF] base: cleanup", "Merge pull request #1"])]
    old_fetch, changelog.fetch_json = changelog.fetch_json, fake_github
    try:
        assert c.post("/api/system/updates/17.0/run", headers=H).status_code == 202
        j = _wait_update(c)
    finally:
        changelog.fetch_json = old_fetch
    assert asked and asked[0][0].endswith("/repos/odoo/odoo/commits") and asked[0][1]["sha"] == "17.0"
    assert asked[0][1]["since"] == "2026-12-02T00:00:00Z" and asked[0][1]["until"] == "2026-12-09T00:00:00Z"
    com = c.get("/api/system/updates/17.0/changes", headers=H).json()["community"]
    assert com["total"] == 4 and com["counts"]["fix"] == 1 and com["counts"]["important"] == 1
    assert com["items"][0]["module"] == "stock" and com["items"][0]["url"].startswith("https://github.com/odoo/odoo/")
    assert j["rc"] == 0, j["lines"]
    text = "\n".join(j["lines"])
    assert "New image" in text and "feat-agg: rebuild started" in text
    assert "is not rebuilt automatically" in text
    v = next(x for x in c.get("/api/system/updates", headers=H).json()["versions"] if x["version"] == "17.0")
    assert v["last_status"] == "updated" and v["last_community"] == "updated" and v["last_rebuilt"] == 1
    assert v["last_enterprise"] == "" and v["last_trigger"] == "manual" and "New image" in v["last_log"]
    builds = c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()
    assert len(builds) == count[dev["id"]] + 1 and builds[0]["trigger"] == "update"
    assert builds[0]["message"] == "Odoo 17.0 update"
    wait_build(c, builds[0]["id"])
    for b in (prod, st):
        assert len(c.get(f"/api/branches/{b['id']}/builds", headers=H).json()) == count[b["id"]]

    # nothing new: nothing rebuilt
    assert c.post("/api/system/updates/17.0/run", headers=H).status_code == 202
    j = _wait_update(c)
    v = next(x for x in c.get("/api/system/updates", headers=H).json()["versions"] if x["version"] == "17.0")
    assert v["last_status"] == "unchanged" and v["last_rebuilt"] == 0
    assert len(c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()) == count[dev["id"]] + 1

    # "staging" rebuilds development and staging, still never production
    c.put("/api/system/updates/17.0", headers=H, json={"frequency": "off", "community": True, "rebuild": "staging"})
    rt.published["odoo:17.0"] = "sha256:ancora-piu-nuova000"
    c.post("/api/system/updates/17.0/run", headers=H)
    _wait_update(c)
    assert len(c.get(f"/api/branches/{st['id']}/builds", headers=H).json()) == count[st["id"]] + 1
    assert len(c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()) == count[prod["id"]]
    for b in (dev, st):
        for bd in c.get(f"/api/branches/{b['id']}/builds", headers=H).json():
            wait_build(c, bd["id"])
    # the audit log has both actions
    acts = {e["action"] for e in c.get("/api/audit", headers=H).json()}
    assert {"system.update_plan", "system.update"} <= acts


def test_scheduled_update_runs_when_due(c):
    import asyncio
    from datetime import timedelta
    from app import updates
    from app.db import SessionLocal
    from app.models import UpdatePlan, utcnow
    c.put("/api/system/updates/16.0", headers=H, json={"frequency": "daily", "hour": 0, "community": True})
    with SessionLocal() as s:  # saved yesterday: today's slot is due
        s.get(UpdatePlan, "16.0").armed_at = utcnow() - timedelta(days=2)
        s.commit()
    asyncio.run(updates.scheduled_updates())
    v = next(x for x in c.get("/api/system/updates", headers=H).json()["versions"] if x["version"] == "16.0")
    assert v["last_trigger"] == "scheduled" and v["last_status"] in ("updated", "unchanged")
    with SessionLocal() as s:
        assert s.get(UpdatePlan, "16.0").last_scheduled_at is not None
    asyncio.run(updates.scheduled_updates())  # not due again until tomorrow
    with SessionLocal() as s:
        assert s.get(UpdatePlan, "16.0").last_scheduled_at == s.get(UpdatePlan, "16.0").last_run_at


def test_changelog_classification():
    from app.changelog import classify_one, release_date
    assert classify_one("[FIX] account: traceback on refund") == ("fix", "account", True)
    assert classify_one("[FIX] web: typo") == ("fix", "web", False)
    assert classify_one("[IMP] sale, stock: faster") == ("improvement", "sale,stock", False)
    assert classify_one("[ADD] new_mod: new module")[0] == "improvement"
    assert classify_one("[FIX] website: prevent XSS")[0] == "security"
    assert classify_one("[SEC] base: fix")[0] == "security"
    assert classify_one("[REV] mail: revert x")[0] == "fix"
    assert classify_one("[FW][FIX] point_of_sale: x")[:2] == ("fix", "point_of_sale")
    assert classify_one("[MERGE] forward port branch saas-18.4")[0] == "other"
    assert classify_one("[I18N] *: export")[0] == "other"
    assert classify_one("random message") == ("other", "", False)
    assert release_date("20261210") .day == 10 and release_date("latest") is None and release_date(None) is None


class FakeMailpit:
    """Mailpit's API in memory: tags by SMTP user, search by tag, delete by search."""

    def __init__(self):
        self.msgs: dict[str, dict] = {}

    def send(self, user, subject, attach=False):
        mid = f"m{len(self.msgs) + 1}"
        self.msgs[mid] = {"ID": mid, "Username": user, "Tags": [user], "Subject": subject, "Read": False,
                          "From": {"Name": "Shop", "Address": "shop@example.com"},
                          "To": [{"Name": "", "Address": "cliente@example.com"}], "Cc": None, "ReplyTo": [],
                          "Created": "2026-12-16T10:00:00Z", "Date": "2026-12-16T10:00:00Z", "Size": 900,
                          "Snippet": "Ciao", "Text": "Ciao", "HTML": "<p>Ciao</p>",
                          "Attachments": [{"PartID": "2", "FileName": "fattura.pdf", "ContentType": "application/pdf",
                                           "Size": 4}] if attach else []}
        return mid

    def handler(self, request):
        import httpx
        path, q = request.url.path, request.url.params.get("query", "")
        tag = q[len('tag:"'):-1] if q.startswith('tag:"') else None
        if path.endswith("/search"):
            hit = [m for m in self.msgs.values() if tag in m["Tags"]]
            if request.method == "DELETE":
                for m in hit:
                    self.msgs.pop(m["ID"])
                return httpx.Response(200, text="ok")
            listed = [{**m, "Attachments": len(m["Attachments"])} for m in hit]
            return httpx.Response(200, json={"total": len(self.msgs), "messages_count": len(hit),
                                             "messages_unread": len(hit), "messages": listed})
        parts = path.split("/message/")[1].split("/") if "/message/" in path else []
        m = self.msgs.get(parts[0]) if parts else None
        if m is None:
            return httpx.Response(404, text="not found")
        if len(parts) == 3:  # /message/<id>/part/<n>
            return httpx.Response(200, content=b"%PDF")
        return httpx.Response(200, json=m)


def test_mail_catcher(c, monkeypatch):
    import httpx
    from app import mailcatcher, odoo
    from app.db import SessionLocal
    from app.models import Branch
    fake = FakeMailpit()
    monkeypatch.setattr(mailcatcher, "client", lambda: httpx.Client(base_url="http://mp/mail/api/v1",
                                                                     transport=httpx.MockTransport(fake.handler)))
    p = c.post("/api/projects", headers=H, json={"name": "posta", "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    st = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "collaudo", "stage": "staging"}).json()
    dv = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-mail", "stage": "dev"}).json()
    for x in (st, dv):
        done = wait_build(c, c.get(f"/api/branches/{x['id']}/builds", headers=H).json()[0]["id"])
        assert done["status"] == "success" and "mail catcher" in done["log"]

    # Odoo outside production sends to the catcher, signed in with its own branch name; production never
    rt = get_runtime()
    with SessionLocal() as s:
        bp, bs, bd = (s.get(Branch, x["id"]) for x in (prod, st, dv))
        tags = {x: odoo.mail_tag(bb.project, bb) for x, bb in (("s", bs), ("d", bd))}
        assert odoo.mail_args(bp.project, bp) == []
        for bb in (bs, bd):
            assert odoo.mail_args(bb.project, bb)[:4] == ["--smtp", "forgia-mailpit", "--smtp-port", "1025"]
            assert odoo.mail_tag(bb.project, bb) in odoo.service_cmd(bb.project, bb)
            assert "forgia-mailpit" in odoo.update_cmd(bb.project, bb, ["sale"])
        assert "forgia-mailpit" not in odoo.service_cmd(bp.project, bp)
        assert "forgia-mailpit" not in odoo.update_cmd(bp.project, bp, ["sale"])
        assert "forgia-mailpit" in rt.command(names.container("posta", "collaudo"))
        assert "forgia-mailpit" not in rt.command(names.container("posta", prod["name"]))
    assert tags["s"] != tags["d"]

    m1 = fake.send(tags["s"], "Ordine S00012", attach=True)
    fake.send(tags["d"], "Benvenuto")
    r = c.get(f"/api/branches/{st['id']}/mails", headers=H).json()
    assert r["catching"] is True and r["total"] == 1 and [x["subject"] for x in r["messages"]] == ["Ordine S00012"]
    assert r["messages"][0]["attachments"] == 1 and r["messages"][0]["from"] == "Shop <shop@example.com>"
    one = c.get(f"/api/branches/{st['id']}/mails/{m1}", headers=H).json()
    assert one["html"] == "<p>Ciao</p>" and one["files"][0]["name"] == "fattura.pdf"
    att = c.get(f"/api/branches/{st['id']}/mails/{m1}/part/2", headers=H)
    assert att.content == b"%PDF" and att.headers["content-disposition"].startswith("attachment")
    assert c.get(f"/api/branches/{st['id']}/mails/{m1}/part/9", headers=H).status_code == 404
    # another branch's message is not reachable through this branch
    assert c.get(f"/api/branches/{dv['id']}/mails/{m1}", headers=H).status_code == 404
    assert c.get(f"/api/branches/{dv['id']}/mails/{m1}/part/2", headers=H).status_code == 404
    # production really sends: nothing to catch
    assert c.get(f"/api/branches/{prod['id']}/mails", headers=H).status_code == 400

    # roles as for logs and shell: Tester development + staging, Developer development only
    ids = {}
    for name in ("teo", "dina"):
        ids[name] = c.post("/api/users", headers=H, json={"username": name, "password": name * 5, "role": "user"}).json()["id"]
    c.put(f"/api/projects/{p['id']}/members/{ids['teo']}", headers=H, json={"role": "tester"})
    c.put(f"/api/projects/{p['id']}/members/{ids['dina']}", headers=H, json={"role": "developer"})
    T, D = _login(c, "teo", "teo" * 5), _login(c, "dina", "dina" * 5)
    assert c.get(f"/api/branches/{st['id']}/mails", headers=T).status_code == 200
    assert c.get(f"/api/branches/{dv['id']}/mails", headers=T).status_code == 200
    assert c.get(f"/api/branches/{st['id']}/mails", headers=D).status_code == 403
    assert c.get(f"/api/branches/{st['id']}/mails/{m1}", headers=D).status_code == 403
    assert c.delete(f"/api/branches/{st['id']}/mails", headers=D).status_code == 403
    assert c.get(f"/api/branches/{dv['id']}/mails", headers=D).json()["total"] == 1
    assert c.post("/api/mailcatcher/session", headers=T).status_code == 403

    # emptying a branch's mailbox leaves the others alone; both actions are in the log
    assert c.delete(f"/api/branches/{st['id']}/mails", headers=T).status_code == 204
    assert c.get(f"/api/branches/{st['id']}/mails", headers=H).json()["total"] == 0
    assert c.get(f"/api/branches/{dv['id']}/mails", headers=H).json()["total"] == 1
    acts = [(e["username"], e["action"], e["target"]) for e in c.get("/api/audit", headers=H).json()]
    assert ("teo", "branch.mail_clear", "posta/collaudo") in acts and ("token", "branch.mail", "posta/collaudo") in acts

    # Mailpit unreachable: a clear error, not a crash
    def down():
        raise httpx.ConnectError("no")
    monkeypatch.setattr(mailcatcher, "client", lambda: httpx.Client(transport=httpx.MockTransport(lambda r: down())))
    r = c.get(f"/api/branches/{dv['id']}/mails", headers=H)
    assert r.status_code == 503 and r.json()["detail"] == "mail catcher not reachable"


def test_mail_catcher_admin_page(c):
    assert c.get("/api/mailcatcher/check").status_code == 401
    assert c.post("/api/mailcatcher/session").status_code == 401
    r = c.post("/api/mailcatcher/session", headers=H)
    assert r.status_code == 200 and r.json()["url"] == "/mail/"
    cookie = r.cookies.get("forgia_mail")
    assert cookie and "path=/mail" in r.headers["set-cookie"].lower()
    assert c.get("/api/mailcatcher/check", cookies={"forgia_mail": cookie}).status_code == 200
    # the Adminer cookie does not open the mail page, and vice versa
    assert c.get("/api/dbadmin/check", cookies={"forgia_db": cookie}).status_code == 401
    exp, sig = cookie.split(".")
    assert c.get("/api/mailcatcher/check", cookies={"forgia_mail": f"{int(exp) + 1}.{sig}"}).status_code == 401
    c.cookies.clear()


def test_standby_primary_side(c, monkeypatch):
    from app import standby
    from app.config import settings
    rt = get_runtime()
    # not paired yet: only the hint about the domain (tests use forgia.localhost, a name of your own)
    st = c.get("/api/system/standby", headers=H).json()
    assert st["paired"] is False and st["problems"] == [] and st["portable_domain"] is True
    assert standby.portable_domain("77-81-234-229.sslip.io") is False and standby.portable_domain("erp.acme.it")
    assert c.get("/api/system/standby").status_code == 401

    # a one-time code: console address + secret; Postgres gets the replication role and the pg_hba line
    r = c.post("/api/system/standby/pair-code", headers=H)
    assert r.status_code == 200, r.text
    code = r.json()["code"]
    assert code.startswith("http://console.forgia.localhost#")
    sql = " ".join(x[1] for x in rt.calls if x[0] == "pg_admin")
    assert "forgia_replica" in sql and "max_slot_wal_keep_size" in sql
    assert any(x[0] == "pg_shell" and "host replication forgia_replica" in x[1] for x in rt.calls)
    assert c.get("/api/system/standby", headers=H).json()["pair_pending"]

    # pairing (public, but only with the code): wrong code, bad key, then the right one
    key = "ssh-ed25519 " + "A" * 68
    assert c.post("/api/standby/pair", json={"code": code + "x", "public_key": key}).status_code == 403
    assert c.post("/api/standby/pair", json={"code": code, "public_key": "ssh-rsa AAAA"}).status_code == 400
    r = c.post("/api/standby/pair", json={"code": code, "public_key": key + " root@riserva", "standby_ip": "5.6.7.8"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["repl_user"] == "forgia_replica" and d["slot"] == "forgia_riserva" and d["pg_port"] == 55432
    assert d["host_keys"] and d["ssh_port"] == 22 and len(d["repl_password"]) == 48
    host = [x for x in rt.calls if x[0] == "host" and len(x[1]) == 3][-1][1]
    assert host[1] == key and host[2] == "55432"
    gate = base64.b64decode(host[0]).decode()
    assert "rsync --server --sender" in gate and settings.data_dir in gate and "/root/forgia-backend" in gate
    assert "pg_create_physical_replication_slot('forgia_riserva'" in " ".join(x[1] for x in rt.calls if x[0] == "pg_admin")
    # the code works only once
    assert c.post("/api/standby/pair", json={"code": code, "public_key": key}).status_code == 403

    # status: replication as Postgres reports it, last copy as the standby reported it
    rt.pg_answers = {"FROM pg_stat_replication": [["streaming", "1024", "0.4"]],
                     "FROM pg_replication_slots WHERE": [["t", "2048", "reserved"]]}
    (standby.state_dir() / "status.json").write_text(json.dumps(
        {"at": utcnow_iso(), "ok": True, "seconds": 12, "message": "", "volumes": 3, "lag_s": 1}))
    st = c.get("/api/system/standby", headers=H).json()
    assert st["paired"] and st["standby_ip"] == "5.6.7.8" and st["problems"] == []
    assert st["replication"]["connected"] and st["replication"]["lag_bytes"] == 1024 and st["sync"]["volumes"] == 3
    # standby gone quiet: problems the console explains
    rt.pg_answers = {}
    (standby.state_dir() / "status.json").write_text(json.dumps({"at": "2020-01-01T00:00:00Z", "ok": False}))
    st = c.get("/api/system/standby", headers=H).json()
    assert {"not_connected", "sync_failed", "sync_old"} <= set(st["problems"])

    # interval: only the offered values; the gate reads it from a plain file
    assert c.put("/api/system/standby", headers=H, json={"interval_min": 7}).status_code == 400
    assert c.put("/api/system/standby", headers=H, json={"interval_min": 10}).json()["interval_min"] == 10
    assert (standby.state_dir() / "interval").read_text().strip() == "10"

    # the standby-only endpoints refuse on a primary
    assert c.get("/api/standby/local", headers=H).status_code == 409
    assert c.post("/api/standby/promote", headers=H, json={"confirm": "PROMUOVI"}).status_code == 409

    # disconnect: slot dropped, key line removed (empty key), settings gone
    assert c.delete("/api/system/standby", headers=H).status_code == 204
    assert [x for x in rt.calls if x[0] == "host"][-1][1][1] == ""
    assert c.get("/api/system/standby", headers=H).json()["paired"] is False
    acts = [e["target"] for e in c.get("/api/audit", headers=H).json() if e["action"] == "system.standby"]
    assert {"collegata", "scollegata", "intervallo"} <= set(acts)


@__import__("pytest").mark.skipif(__import__("sys").platform == "win32", reason="needs POSIX file permissions, atomic rename and symlinks")
def test_standby_install_from_console(c, monkeypatch):
    """The console installs the standby: root password used once, then only its own key."""
    import re as _re
    from app import standby
    log_bytes = ("\x1b[1m1/7 Controllo del sistema\x1b[0m\nRiserva pronta\n").encode()
    calls, conns = [], []

    class Cli:
        def __init__(self, **kw):
            self.kw = kw
        def open_sftp(self):
            class S:
                def put(self, src, dst):
                    calls.append(("put", dst))
                def close(self):
                    pass
            return S()
        def close(self):
            pass

    def connect(ip, port, password=None, pkey=None, trust_new=False):
        conns.append((ip, port, password, type(pkey).__name__ if pkey else None, trust_new))
        if password == "sbagliata":
            raise standby.InstallError("auth_failed")
        return Cli()

    def run_bytes(cli, cmd, timeout=120):
        calls.append(("cmd", cmd))
        if cmd.startswith("id -u"):
            return 0, b"0\n"
        if "nohup" in cmd:
            m = _re.search(r"--codice='([^']+)'", cmd)
            if m:   # what install-riserva.sh does on the VPS: pair with the code
                r = c.post("/api/standby/pair", json={"code": m.group(1), "public_key": "ssh-ed25519 " + "B" * 68,
                                                      "standby_ip": "5.6.7.9"})
                assert r.status_code == 200, r.text
            return 0, b"4242\n"
        if cmd.startswith("tail -c +"):
            off = int(cmd.split("+")[1].split()[0]) - 1
            return 0, log_bytes[off:]
        if cmd.startswith("kill -0"):
            return 0, b"finito\n"
        return 0, b""

    monkeypatch.setattr(standby, "ssh_connect", connect)
    monkeypatch.setattr(standby, "_run_bytes", run_bytes)
    monkeypatch.setattr(standby.time, "sleep", lambda s: None)

    def wait():
        for _ in range(200):
            st = c.get("/api/system/standby", headers=H).json()
            if st["install"] and st["install"]["state"] != "running":
                return st
            time.sleep(0.05)
        raise AssertionError("install did not finish")

    # checks before anything starts
    url = "/api/system/standby/install"
    assert c.post(url, headers=H, json={"ip": "5.6.7"}).status_code == 400
    assert c.post(url, headers=H, json={"ip": "5.6.7.9"}).status_code == 400          # no password, no key
    assert c.post(url, json={"ip": "5.6.7.9", "password": "x"}).status_code == 401
    # wrong password: a clear error, nothing installed
    assert c.post(url, headers=H, json={"ip": "5.6.7.9", "password": "sbagliata"}).status_code == 202
    st = wait()
    assert st["install"]["state"] == "failed" and st["install"]["error"] == "auth_failed" and not st["paired"]
    # right password: key added, then only the key; package uploaded; install-riserva.sh run with a code
    calls.clear(); conns.clear()
    r = c.post(url, headers=H, json={"ip": "5.6.7.9", "password": "segreta", "overwrite": True})
    assert r.status_code == 202, r.text
    st = wait()
    assert st["install"]["state"] == "ok", st["install"]
    assert st["paired"] and st["can_update"] and st["install"]["log"][-1] == "== done"
    assert "Riserva pronta" in st["install"]["log"] and "1/7 Controllo del sistema" in st["install"]["log"]
    assert conns[0] == ("5.6.7.9", 22, "segreta", None, True)
    assert all(x[2] is None and x[3] == "Ed25519Key" for x in conns[1:])
    pub = (standby.state_dir() / "console_key.pub").read_text().strip()
    assert any(x[0] == "cmd" and pub in x[1] and "authorized_keys" in x[1] for x in calls)
    assert ("put", "/root/forgia.tar.gz") in calls
    assert any(x[0] == "cmd" and "install-riserva.sh --codice=" in x[1] and "--sovrascrivi" in x[1] for x in calls)
    # the password is nowhere on disk
    for f in standby.state_dir().iterdir():
        if f.is_file():
            assert b"segreta" not in f.read_bytes(), f
    # a second install while one is paired is refused; the update uses the key only
    assert c.post(url, headers=H, json={"ip": "5.6.7.9", "password": "segreta"}).status_code == 409
    calls.clear(); conns.clear()
    log_bytes = b"Riserva aggiornata\n"
    assert c.post("/api/system/standby/update", headers=H).status_code == 202
    st = wait()
    assert st["install"]["state"] == "ok" and st["install"]["mode"] == "update"
    assert conns and all(x[2] is None for x in conns)
    assert any("install-riserva.sh  >" in x[1] for x in calls if x[0] == "cmd")
    # disconnect: the console forgets the key and the standby
    assert c.delete("/api/system/standby", headers=H).status_code == 204
    assert not (standby.state_dir() / "console_key").exists()
    assert c.post("/api/system/standby/update", headers=H).status_code == 409


def test_standby_side(c, monkeypatch, tmp_path):
    from app import standby
    from app.config import settings
    monkeypatch.setattr(settings, "role", "standby")
    monkeypatch.setattr(settings, "standby_dir", str(tmp_path))
    (tmp_path / "riserva.conf").write_text("PRIMARIO=77.81.234.229\nRISERVA_IP=5.6.7.8\n")
    (tmp_path / "stato-sync.json").write_text(json.dumps({"at": utcnow_iso(), "ok": True, "volumes": 2}))
    rt = get_runtime()
    rt.pg_answers = {"pg_is_in_recovery()": [["t", "streaming", "2026-12-17T10:00:00Z", "3", "0"]]}
    assert c.get("/api/health").json()["role"] == "standby"
    st = c.get("/api/standby/local", headers=H).json()
    assert st["primary_ip"] == "77.81.234.229" and st["own_ip"] == "5.6.7.8"
    assert st["replica"]["in_recovery"] is True and st["replica"]["receiver"] == "streaming"
    assert st["sync"]["volumes"] == 2 and st["promotion"]["state"] == ""
    # configuration of a standby happens on the primary
    assert c.get("/api/system/standby", headers=H).status_code == 409
    # Promote: needs the confirmation word, starts the script on the host, then refuses a second start
    assert c.post("/api/standby/promote", headers=H, json={"confirm": "si"}).status_code == 422
    n = len([x for x in rt.calls if x[0] == "host"])
    assert c.post("/api/standby/promote", headers=H, json={"confirm": "PROMUOVI"}).status_code == 202
    assert [x for x in rt.calls if x[0] == "host"][n:][0][1] == ["/root/forgia-backend"]
    (tmp_path / "promozione").write_text("in corso\n")
    assert c.post("/api/standby/promote", headers=H, json={"confirm": "PROMUOVI"}).status_code == 409
    rt.pg_answers = {}


def test_standby_revive_after_promotion(c):
    """After a promotion every branch restarts from the data it has: a 'failover' build, no new database."""
    from app import standby
    p = c.post("/api/projects", headers=H, json={"name": "riserva-erp"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    rt = get_runtime()
    cname = names.container("riserva-erp", prod["name"])
    rt.remove(cname)
    before = len(rt.calls)
    (names.backups_dir().parent / standby.REVIVE_FLAG).touch()
    assert standby.revive_pending()
    c.portal.call(standby.revive_all)
    assert not standby.revive_pending()
    builds = c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()
    fo = [b for b in builds if b["trigger"] == "failover"]
    assert fo and fo[0]["status"] == "success", fo
    assert rt.status(cname) == "running"
    # nothing was initialised, updated or restored on the way: only the service was started again
    from app.config import settings
    assert [x[1] for x in rt.calls[before:] if x[0] == "service"].count(cname) == 1
    # no Odoo run (init, update, neutralize) on the way: only the chown of the files
    assert not [x for x in rt.calls[before:] if x[0] == "task" and x[1] != settings.helper_image]
    # a branch without its database is reported, not recreated
    db = names.db_name("riserva-erp", prod["name"])
    rt.dbs.discard(db)
    (names.backups_dir().parent / standby.REVIVE_FLAG).touch()
    c.portal.call(standby.revive_all)
    last = c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]
    assert last["trigger"] == "failover" and last["status"] == "failed" and db not in rt.dbs


# Odoo's own command-line options for outgoing mail (odoo/tools/config.py, the same in 16.0 to 19.0 and master):
# Odoo refuses any other "--smtp..." option and the build fails ("no such option: --smtp-server").
ODOO_SMTP_OPTIONS = {"--smtp", "--smtp-port", "--smtp-ssl", "--smtp-user", "--smtp-password",
                     "--smtp-ssl-certificate-filename", "--smtp-ssl-private-key-filename"}


def test_mail_catcher_options_known_to_odoo(c):
    from app import odoo
    from app.db import SessionLocal
    from app.models import Branch, Project
    with SessionLocal() as s:
        for b in s.query(Branch).all():
            for cmd in (odoo.service_cmd(b.project, b), odoo.update_cmd(b.project, b, ["sale"]),
                        odoo.init_cmd(b.project, b, ["sale"], with_demo=False, tests=False)):
                flags = {a for a in cmd if a.startswith("--smtp")}
                assert flags <= ODOO_SMTP_OPTIONS, flags
                if b.stage != "prod":
                    i = cmd.index("--smtp")
                    assert cmd[i + 1] == "forgia-mailpit" and cmd[cmd.index("--smtp-port") + 1] == "1025"
                else:
                    assert not flags


def test_open_signs_in_as_odoo_admin(c, monkeypatch):
    """Open = Connect on Odoo.sh: a one-time link that sets Odoo's admin session on the instance's host."""
    from app import connect
    p = c.post("/api/projects", headers=H, json={"name": "connetti", "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-c", "stage": "dev"}).json()
    wait_build(c, c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()[0]["id"])
    uid = c.post("/api/users", headers=H, json={"username": "colla", "password": "colla" * 3, "role": "user"}).json()["id"]
    c.put(f"/api/projects/{p['id']}/members/{uid}", headers=H, json={"role": "developer"})
    D = _login(c, "colla", "colla" * 3)

    rt = get_runtime()
    seen = []

    def fake_exec(name, cmd, env=None):
        seen.append((name, cmd, env))
        return 0, "WARNING something\nFORGIA_SID=abc123sid\nFORGIA_LOGIN=admin\n"
    monkeypatch.setattr(rt, "exec", fake_exec)

    # role rules of the branch: a developer opens development, not production
    assert c.post(f"/api/branches/{prod['id']}/connect", headers=D).status_code == 403
    r = c.post(f"/api/branches/{dev['id']}/connect", headers=D)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["login"] == "admin" and out["url"].startswith(dev["url"] + "/__forgia/connect?t=")
    name, cmd, env = [x for x in seen if x[1].startswith("odoo shell")][-1]
    assert name == names.container("connetti", "feat-c") and cmd.startswith("odoo shell -d ")
    assert "_compute_session_token" in cmd and env["PGHOST"]

    ticket = out["url"].split("t=", 1)[1]
    host = dev["url"].split("://", 1)[1]
    # wrong host: refused, and the ticket is gone
    assert c.get(f"/__forgia/connect?t={ticket}", headers={"host": "altro.forgia.localhost"},
                 follow_redirects=False).status_code == 403
    t2 = c.post(f"/api/branches/{dev['id']}/connect", headers=D).json()["url"].split("t=", 1)[1]
    ok = c.get(f"/__forgia/connect?t={t2}", headers={"host": host}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/web"
    assert "session_id=abc123sid" in ok.headers["set-cookie"] and "HttpOnly" in ok.headers["set-cookie"]
    # once only
    assert c.get(f"/__forgia/connect?t={t2}", headers={"host": host}, follow_redirects=False).status_code == 403

    # no admin in the database, or the container is stopped: clear errors
    connect._spares.clear()   # a session made ahead would answer instead
    monkeypatch.setattr(rt, "exec", lambda *a, **k: (0, "FORGIA_ERROR=noadmin\n"))
    assert c.post(f"/api/branches/{dev['id']}/connect", headers=H).json()["detail"].startswith("the database has no active")
    rt.containers[names.container("connetti", "feat-c")] = "exited"
    assert c.post(f"/api/branches/{dev['id']}/connect", headers=H).status_code == 409

    # the activity log records who signed in where
    ev = c.get("/api/audit?user=colla", headers=H).json()
    assert any(e["action"] == "branch.connect" and e["target"] == "connetti/feat-c" and e["detail"] == "Odoo: admin"
               for e in ev)
    assert connect.parse("x\nFORGIA_SID=s\n") == {"FORGIA_SID": "s"}


def test_changed_paths_and_modules_touched(tmp_path, monkeypatch):
    """After a push only the modules whose files changed are updated; a folder of modules
    (e.g. a submodule) counts for all of its modules; files outside modules for none."""
    import asyncio
    import subprocess
    from types import SimpleNamespace as N
    from app import gitops, odoo
    from app.config import settings

    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True, text=True).stdout.strip()

    def mod(path):
        (tmp_path / path).mkdir(parents=True)
        (tmp_path / path / "__manifest__.py").write_text(repr({"name": path, "depends": ["base"]}))
    for m in ("mod_a", "mod_b", "pack/mod_c", "pack/mod_d"):
        mod(m)
    (tmp_path / "README.md").write_text("x")
    git("init", "-q"); git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "uno")
    old = git("rev-parse", "HEAD")
    (tmp_path / "mod_a" / "models.py").write_text("# nuovo")
    (tmp_path / "pack" / "mod_c" / "__manifest__.py").write_text(repr({"name": "c", "depends": ["base"], "version": "2"}))
    (tmp_path / "README.md").write_text("y")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "due")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tre")
    new = git("rev-parse", "HEAD")

    monkeypatch.setattr(settings, "runtime", "docker")
    p = N(repo="acme/x", git_token=None)
    logged = []
    paths = asyncio.run(gitops.changed_paths(p, tmp_path, old, new, logged.append))
    assert sorted(paths) == ["README.md", "mod_a/models.py", "pack/mod_c/__manifest__.py"]
    every = odoo.detect_modules(tmp_path)
    assert every == ["mod_a", "mod_b", "mod_c", "mod_d"]
    assert odoo.modules_touched(tmp_path, tmp_path, paths, every) == ["mod_a", "mod_c"]
    assert odoo.modules_touched(tmp_path, tmp_path, ["pack"], every) == ["mod_c", "mod_d"]   # submodule moved
    assert odoo.modules_touched(tmp_path, tmp_path, ["README.md"], every) == []
    assert asyncio.run(gitops.changed_paths(p, tmp_path, new, new, logged.append)) == []
    assert asyncio.run(gitops.changed_paths(p, tmp_path, None, new, logged.append)) is None
    # a commit that is not there any more (history rewritten): unknown difference
    assert asyncio.run(gitops.changed_paths(p, tmp_path, "f" * 40, new, logged.append)) is None


def test_push_updates_only_changed_modules(c, monkeypatch):
    from app import builder, gitops
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "veloce", "repo": "acme/veloce"}).json()
    prod = p["branches"][0]
    assert wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])["status"] == "success"
    src = names.src_dir("veloce", prod["name"])
    for m in ("mod_a", "mod_b"):
        (src / m).mkdir(parents=True, exist_ok=True)
        (src / m / "__manifest__.py").write_text(repr({"name": m, "depends": ["base"]}))

    def updates():
        return [x[2][x[2].index("-u") + 1] for x in rt.calls if x[0] == "task" and "-u" in x[2]
                and "veloce" in x[2][x[2].index("-d") + 1]]

    def push(sha):
        body = json.dumps({"ref": f"refs/heads/{prod['name']}", "after": sha,
                           "repository": {"full_name": "acme/veloce"}, "head_commit": {"message": "fix"}}).encode()
        sig = "sha256=" + hmac.new(p["webhook_secret"].encode(), body, hashlib.sha256).hexdigest()
        r = c.post("/api/webhooks/github", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "push"})
        return wait_build(c, r.json()["builds"][0]["build_id"])

    seen = []

    async def diff(p_, dest, old, new, log):
        seen.append((old, new))
        return answer
    monkeypatch.setattr(gitops, "changed_paths", diff)

    answer = ["mod_a/views/x.xml", "README.md"]
    before = len(updates())
    b = push("1" * 40)
    assert b["status"] == "success", b["log"]
    assert updates()[before:] == ["mod_a"]
    assert "updating only 1 of 2 modules (mod_a)" in b["log"]
    assert seen[-1][1] == "1" * 40 and seen[-1][0]            # compared with the last good build

    answer = ["README.md"]                                     # nothing inside a module: just a restart
    before = len(updates())
    b = push("2" * 40)
    assert b["status"] == "success" and updates()[before:] == []
    assert "no update, restart only" in b["log"] and "Service started" in b["log"]
    assert seen[-1][0] == "1" * 40

    answer = None                                              # difference unknown: everything, as before
    before = len(updates())
    b = push("3" * 40)
    assert updates()[before:] == ["mod_a,mod_b"]
    assert "Updating all modules" in b["log"]

    answer = ["mod_b/x.py"]                                     # manual rebuild: always everything
    before = len(updates())
    r = c.post(f"/api/branches/{prod['id']}/builds", headers=H)
    assert r.status_code < 300, r.text
    wait_build(c, r.json()["id"])
    assert updates()[before:] == ["mod_a,mod_b"]


def test_tests_run_with_web_server_and_time_limit():
    """Builds with tests keep Odoo's web server on (PDF reports and browser tests need it, as on
    Odoo.sh) and are stopped after a time limit, so that a hung test cannot block the queue."""
    import asyncio
    from types import SimpleNamespace as N
    from app import builder, odoo
    from app.config import settings
    p = N(name="t", odoo_version="19.0", edition="community", addons_subdir="", custom_image=None)
    b = N(name="dev1", stage="dev")
    with_tests = odoo.init_cmd(p, b, ["mod_a"], with_demo=True, tests=True)
    assert "--test-enable" in with_tests and "--no-http" not in with_tests
    assert "--no-http" in odoo.init_cmd(p, b, ["mod_a"], with_demo=True, tests=False)
    assert "--no-http" in odoo.update_cmd(p, b, ["mod_a"])

    rt = get_runtime()
    rt.timeouts.clear()

    async def go(cmd):
        log = builder.BuildLog.__new__(builder.BuildLog)
        log.lines, log.errors = [], 0
        log.write = log.lines.append
        log.threadsafe = lambda: log.lines.append
        return await builder._odoo(p, b, cmd, log)
    asyncio.run(go(with_tests))
    assert rt.timeouts == [settings.test_timeout_minutes * 60]
    asyncio.run(go(odoo.update_cmd(p, b, ["mod_a"])))          # no tests: no limit
    assert rt.timeouts == [settings.test_timeout_minutes * 60]


def test_dev_build_removes_leftover_task_before_its_volume():
    """A one-shot task left running (e.g. a hung test) keeps the files volume in use: a new
    development build must remove it before removing the volume."""
    import asyncio
    from types import SimpleNamespace as N
    from app import builder
    rt = get_runtime()
    p = N(name="avanzi", odoo_version="19.0", edition="community")
    b = N(name="wip")
    task = names.container("avanzi", "wip") + "-task"
    rt.containers[task] = "running"
    log = builder.BuildLog.__new__(builder.BuildLog)
    log.lines = []
    log.write = log.lines.append
    asyncio.run(builder._drop_database(p, b, log))
    assert task not in rt.containers


def test_killed_test_run_is_not_blamed_on_a_module(tmp_path):
    """A run stopped from outside (time limit, out of memory, docker kill) ends the build:
    it must not start skipping repository modules and trying again."""
    import asyncio
    from types import SimpleNamespace as N
    from app import builder
    (tmp_path / "mod_a").mkdir()
    (tmp_path / "mod_a" / "__manifest__.py").write_text(repr({"name": "a", "depends": ["base"]}))
    rt = get_runtime()
    runs = []

    def task(name, image, command, env, volumes, on_line, user=None, timeout=None):
        rt.dbs.add(command[command.index("-d") + 1])
        mods = command[command.index("-i") + 1].split(",")
        if "mod_a" not in mods:
            return 0
        runs.append(mods)
        on_line("INFO x odoo.modules.loading: Loading module mod_a (3/9)")
        return 137

    async def go():
        log = N(lines=[], errors=0, write=lambda l: log.lines.append(l), threadsafe=lambda: log.write)
        orig, rt.run_task = rt.run_task, task
        try:
            p = N(name="ucciso", odoo_version="19.0", edition="community", addons_subdir="", custom_image=None)
            rc = await builder._init_db(p, N(name="dev", stage="dev"), ["mod_a"], ["account"], with_demo=True,
                                        tests=True, log=log, repo_dir=tmp_path)
            return rc, log.lines
        finally:
            rt.run_task = orig
    rc, lines = asyncio.run(go())
    assert rc == 137 and len(runs) == 1
    assert not any("salto mod_a" in l for l in lines)


def test_delete_branch_stops_its_build(c):
    """Deleting a development branch while it builds: the build must not recreate its database."""
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "via-il-branch", "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    br = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "wip", "stage": "dev"})
    assert br.status_code < 300, br.text
    bid = br.json()["id"]
    old, rt.delay = rt.delay, 0.5
    try:
        time.sleep(0.1)
        assert c.delete(f"/api/branches/{bid}", headers=H).status_code == 204
    finally:
        rt.delay = old
    time.sleep(2)
    assert not [n for n in rt.containers if n.startswith(names.container("via-il-branch", "wip"))]
    assert not [d for d in rt.dbs if d == names.db_name("via-il-branch", "wip")]


def test_dev_build_options(c):
    """Like Odoo.sh branch settings: a development branch installs only a list of modules and runs
    the tests chosen with test tags; bad values are refused."""
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "opz-dev", "repo": "acme/opz"}).json()
    wait_build(c, c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"])
    br = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-opz"}).json()
    wait_build(c, c.get(f"/api/branches/{br['id']}/builds", headers=H).json()[0]["id"])
    assert br["install_mode"] == "repo" and br["test_mode"] == "project" and br["test_tags"] == ""

    bad = c.patch(f"/api/branches/{br['id']}", headers=H, json={"install_mode": "list", "install_modules": "Sale!"})
    assert bad.status_code == 422
    assert c.patch(f"/api/branches/{br['id']}", headers=H, json={"install_mode": "list", "install_modules": ""}).status_code == 422
    assert c.patch(f"/api/branches/{br['id']}", headers=H, json={"install_mode": "list"}).status_code == 400
    assert c.patch(f"/api/branches/{br['id']}", headers=H, json={"test_tags": "a b;rm"}).status_code == 422

    r = c.patch(f"/api/branches/{br['id']}", headers=H, json={
        "install_mode": "list", "install_modules": "sale_management, website", "test_mode": "on",
        "test_tags": "custom_tags, -at_install"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["install_modules"] == "sale_management,website" and out["test_tags"] == "custom_tags,-at_install"

    n = len(rt.calls)
    bd = c.post(f"/api/branches/{br['id']}/builds", headers=H).json()
    done = wait_build(c, bd["id"])
    assert done["status"] == "success", done["log"]
    odoo_cmds = [x[2] for x in rt.calls[n:] if x[0] == "task" and x[2] and x[2][0] == "odoo"]
    init = next(cmd for cmd in odoo_cmds if "-i" in cmd)
    assert init[init.index("-i") + 1] == "base,sale_management,website"
    assert init[init.index("--test-tags") + 1] == "custom_tags,-at_install"
    assert "Modules chosen for this branch: sale_management, website" in done["log"]

    # tests off for this branch, whatever the project says
    c.patch(f"/api/branches/{br['id']}", headers=H, json={"test_mode": "off"})
    n = len(rt.calls)
    done = wait_build(c, c.post(f"/api/branches/{br['id']}/builds", headers=H).json()["id"])
    cmds = [x[2] for x in rt.calls[n:] if x[0] == "task" and x[2] and x[2][0] == "odoo"]
    assert done["status"] == "success" and not any("--test-enable" in x for x in cmds)
    assert "Tests disabled for this branch" in done["log"]


def test_dev_selection_follows_dependencies(tmp_path):
    from types import SimpleNamespace
    from app import builder, odoo

    for m, deps in (("a", ["b", "sale"]), ("b", ["base"]), ("c", ["base"])):
        (tmp_path / m).mkdir()
        (tmp_path / m / "__manifest__.py").write_text(repr({"name": m, "depends": deps}))
    p = SimpleNamespace(name="x", edition="community", addons_subdir="", odoo_version="18.0")
    b = SimpleNamespace(name="dev", install_mode="list", install_modules="a")
    lines = []
    log = SimpleNamespace(write=lines.append)
    orig = odoo.addons_dir
    odoo.addons_dir = lambda *_: tmp_path
    try:
        mods, deps = builder._dev_selection(p, b, ["a", "b", "c"], ["sale"], log)
        assert mods == ["a", "b"] and deps == ["sale"]
        b.install_mode = "repo"
        assert builder._dev_selection(p, b, ["a", "b", "c"], ["sale"], log) == (["a", "b", "c"], ["sale"])
    finally:
        odoo.addons_dir = orig


def test_notifications(c):
    """System > Notifications: only Forgia Admins, password never returned, test email, and an email
    when a build or a backup fails."""
    from app import notify
    notify.SENT.clear()
    notify._last.clear()
    s = c.get("/api/system/notify", headers=H).json()
    assert s["enabled"] is False and s["has_password"] is False and s["on_build"] == "prod"
    assert c.post("/api/system/notify/test", headers=H).status_code == 400

    assert c.put("/api/system/notify", headers=H, json={"enabled": True, "host": "smtp.example.com",
                                                         "recipients": "nope"}).status_code == 422
    assert c.put("/api/system/notify", headers=H, json={"enabled": True, "host": "",
                                                         "recipients": "ops@example.com"}).status_code == 400
    r = c.put("/api/system/notify", headers=H, json={
        "enabled": True, "host": "smtp.example.com", "port": 465, "security": "ssl", "username": "u",
        "password": "segreta", "sender": "Forgia <forgia@example.com>", "recipients": "ops@example.com; it@example.com",
        "lang": "en", "on_build": "all"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["has_password"] is True and "password" not in out and out["recipients"] == "ops@example.com, it@example.com"
    # saving again without a password keeps it
    again = c.put("/api/system/notify", headers=H, json={**{k: out[k] for k in (
        "enabled", "host", "port", "security", "username", "sender", "recipients", "lang", "on_build")}}).json()
    assert again["has_password"] is True

    t = c.post("/api/system/notify/test", headers=H).json()
    assert t["ok"] is True and notify.SENT[-1]["subject"] == "[Forgia] Test email"
    assert notify.SENT[-1]["to"] == ["ops@example.com", "it@example.com"]

    # a failed build sends an alert with the reason
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "avvisi"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    notify.SENT.clear()
    orig = rt.run_task
    rt.run_task = lambda *a, **k: 1
    try:
        done = wait_build(c, c.post(f"/api/branches/{prod['id']}/reset", headers=H).json()["id"])
    finally:
        rt.run_task = orig
    assert done["status"] == "failed"
    end = time.time() + 5
    while not notify.SENT and time.time() < end:
        time.sleep(0.05)
    mail = notify.SENT[-1]
    assert mail["subject"] == "[Forgia] Build failed: avvisi / main (production)"
    assert "Reason:" in mail["body"] and f"/#/p/{p['id']}" in mail["body"]

    # only production: a development build that fails says nothing
    assert notify.wanted({**out, "enabled": True, "on_build": "prod"}, "build", "dev") is False
    assert notify.wanted({**out, "enabled": True, "on_build": "prod_staging"}, "build", "staging") is True
    assert notify.wanted({**out, "enabled": False}, "backup") is False

    # a backup that fails: one email, not one every retry
    notify.SENT.clear()
    from app.models import NotifySettings  # noqa: F401
    import asyncio
    from app import backups

    async def two():
        for _ in range(2):
            try:
                await backups.backup(p["id"], "avvisi", "manca", "scheduled")
            except Exception:
                pass
        await asyncio.sleep(0.2)
    asyncio.run(two())
    assert len(notify.SENT) == 1 and notify.SENT[0]["subject"] == "[Forgia] Backup failed: avvisi / manca"
    assert "scheduled backup" in notify.SENT[0]["body"]
    c.put("/api/system/notify", headers=H, json={"enabled": False})


def test_notifications_admin_only(c):
    r = c.post("/api/users", headers=H, json={"username": "solodev", "password": "Password-123", "role": "user"})
    assert r.status_code == 201, r.text
    tok = c.post("/api/auth/login", json={"username": "solodev", "password": "Password-123"}).json()
    assert c.get("/api/system/notify", headers={"Authorization": f"Bearer {tok['token']}"}).status_code == 403


def test_open_as_another_odoo_user(c, monkeypatch):
    """Connect as on Odoo.sh: list the database's users and open Odoo as one of them."""
    p = c.post("/api/projects", headers=H, json={"name": "connetti-come"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-as"}).json()
    wait_build(c, c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()[0]["id"])
    uid = c.post("/api/users", headers=H, json={"username": "colla2", "password": "colla2" * 3, "role": "user"}).json()["id"]
    c.put(f"/api/projects/{p['id']}/members/{uid}", headers=H, json={"role": "developer"})
    D = _login(c, "colla2", "colla2" * 3)
    rt = get_runtime()
    seen = []

    def fake_exec(name, cmd, env=None):
        seen.append((cmd, dict(env or {})))
        if "FORGIA_USER=" in cmd:
            return 0, ('noise\nFORGIA_USER={"login": "admin", "name": "Mitchell Admin", "portal": false, "admin": true}\n'
                       'FORGIA_USER={"login": "marc@ex.com", "name": "Marc", "portal": false, "admin": false}\n'
                       'FORGIA_USER=not json\nFORGIA_USER={"login": "joel@portal", "name": "Joel", "portal": true}\n')
        if env.get("FORGIA_AS") == "nobody":
            return 0, "FORGIA_ERROR=nouser\n"
        return 0, f"FORGIA_SID=sid-{env.get('FORGIA_AS', 'admin')}\nFORGIA_LOGIN={env.get('FORGIA_AS') or 'admin'}\n"
    monkeypatch.setattr(rt, "exec", fake_exec)

    assert c.get(f"/api/branches/{prod['id']}/odoo-users", headers=D).status_code == 403
    r = c.get(f"/api/branches/{dev['id']}/odoo-users", headers=D)
    assert r.status_code == 200, r.text
    users = r.json()["users"]
    assert [u["login"] for u in users] == ["admin", "marc@ex.com", "joel@portal"]
    assert users[2]["portal"] and users[0]["admin"] and not users[1]["admin"]

    r = c.post(f"/api/branches/{dev['id']}/connect", headers=D, json={"login": "marc@ex.com"})
    assert r.status_code == 200, r.text
    assert r.json()["login"] == "marc@ex.com"
    cmd, env = seen[-1]
    assert env["FORGIA_AS"] == "marc@ex.com" and "marc@ex.com" not in cmd   # never pasted into the script
    ticket = r.json()["url"].split("t=", 1)[1]
    ok = c.get(f"/__forgia/connect?t={ticket}", headers={"host": dev["url"].split("://", 1)[1]}, follow_redirects=False)
    assert "session_id=sid-marc@ex.com" in ok.headers["set-cookie"] or "sid-marc" in ok.headers["set-cookie"]

    # without a login: the administrator, as before
    assert c.post(f"/api/branches/{dev['id']}/connect", headers=D).json()["login"] == "admin"
    assert "FORGIA_AS" not in seen[-1][1]
    r = c.post(f"/api/branches/{dev['id']}/connect", headers=D, json={"login": "nobody"})
    assert r.status_code == 404 and r.json()["detail"].startswith("the database has no active user")
    ev = c.get("/api/audit?user=colla2", headers=H).json()
    assert any(e["action"] == "branch.connect" and e["detail"] == "Odoo: marc@ex.com" for e in ev)

    rt.containers[names.container("connetti-come", "feat-as")] = "exited"
    assert c.get(f"/api/branches/{dev['id']}/odoo-users", headers=H).status_code == 409


def test_custom_domains(c, monkeypatch):
    """Like Odoo.sh: a branch answers also on the customer's own domains, each with its own
    certificate; the container is recreated with the new routing, the DNS can be checked."""
    from app import api
    from app.config import settings
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "dom", "repo": "acme/dom"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    assert prod["domains"] == []
    url = f"/api/branches/{prod['id']}"
    assert c.patch(url, headers=H, json={"domains": ["https://www.acme.it/shop"]}).status_code == 422
    assert c.patch(url, headers=H, json={"domains": ["not a domain"]}).status_code == 422
    assert c.patch(url, headers=H, json={"domains": [f"x.{settings.base_domain}"]}).status_code == 400

    n = len(rt.calls)
    r = c.patch(url, headers=H, json={"domains": ["WWW.Acme.it.", "acme.it", "www.acme.it"]})
    assert r.status_code == 200, r.text
    assert r.json()["domains"] == ["www.acme.it", "acme.it"]
    rel = [x for x in rt.calls[n:] if x[0] == "relabel"]
    assert len(rel) == 1
    rule = rel[0][2][f"traefik.http.routers.{rel[0][1]}.rule"]
    assert "Host(`www.acme.it`)" in rule and "Host(`acme.it`)" in rule and rule.startswith("(")
    # unchanged list: no new restart
    n = len(rt.calls)
    c.patch(url, headers=H, json={"domains": ["www.acme.it", "acme.it"]})
    assert not [x for x in rt.calls[n:] if x[0] == "relabel"]

    # a domain belongs to one branch only
    br = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-dom"}).json()
    assert c.patch(f"/api/branches/{br['id']}", headers=H, json={"domains": ["acme.it"]}).status_code == 409

    ips = {"www.acme.it": {"1.2.3.4"}, "acme.it": set()}
    monkeypatch.setattr(api, "_resolve", lambda h: ips.get(h, {"1.2.3.4"}))
    chk = c.get(f"{url}/domains/check", headers=H).json()
    assert [d["state"] for d in chk["domains"]] == ["ok", "missing"]
    assert chk["http_port"] == "80" and "cert" in chk
    ips["acme.it"] = {"9.9.9.9"}
    assert c.get(f"{url}/domains/check", headers=H).json()["domains"][1]["state"] == "other"

    # the next build keeps the domains
    n = len(rt.calls)
    wait_build(c, c.post(f"/api/branches/{prod['id']}/builds", headers=H).json()["id"])
    svc = [x for x in rt.calls[n:] if x[0] == "service" and x[2].get("forgia.branch") == "main"]
    assert svc and any("Host(`acme.it`)" in v for v in svc[-1][2].values())
    assert c.patch(url, headers=H, json={"domains": []}).json()["domains"] == []


def test_branch_odoo_version_and_pin(c):
    """Like Odoo.sh: a development branch can run another Odoo version (the database starts again)
    and pin the current Odoo revision, which updates then leave alone for three months."""
    from datetime import timedelta
    from app import odoo, updates
    from app.db import SessionLocal
    from app.models import Branch
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "ver", "repo": "acme/ver", "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    br = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "mig19"}).json()
    wait_build(c, c.get(f"/api/branches/{br['id']}/builds", headers=H).json()[0]["id"])
    assert br["effective_version"] == "18.0" and br["odoo_version"] == ""
    assert c.patch(f"/api/branches/{prod['id']}", headers=H, json={"odoo_version": "19.0"}).status_code == 400
    assert c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": "21.0"}).status_code == 422

    n = len(rt.calls)
    r = c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": "19.0"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["odoo_version"] == "19.0" and out["effective_version"] == "19.0"
    bd = out["last_build"]
    assert bd["trigger"] == "reset" and "19.0" in bd["message"]
    done = wait_build(c, bd["id"])
    assert done["status"] == "success", done["log"]
    assert "Odoo version chosen for this branch: 19.0" in done["log"]

    # pin the revision: a local tag of today's image, kept by builds and skipped by updates
    r = c.patch(f"/api/branches/{br['id']}", headers=H, json={"pin_odoo": True}).json()
    assert r["pinned_until"] and r["pin_label"].startswith("forgia-odoo-pin:19.0-")
    assert any(x[0] == "tag" and x[1].endswith(":19.0") for x in rt.calls)
    said = []
    assert updates._rebuild("19.0", ("dev", "staging"), False, said.append) == 0
    assert any("pinned" in x for x in said)
    done = wait_build(c, c.post(f"/api/branches/{br['id']}/builds", headers=H).json()["id"])
    assert "Odoo revision pinned until" in done["log"]
    # after three months the pin no longer counts
    with SessionLocal() as s:
        b = s.get(Branch, br["id"])
        b.pinned_at -= timedelta(days=odoo.PIN_DAYS + 1)
        s.commit()
    assert c.get(f"/api/projects/{p['id']}", headers=H).json()["branches"][1]["pinned_until"] is None

    # back to the project's version: the pin goes, the database starts again
    r = c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": ""}).json()
    assert r["effective_version"] == "18.0" and r["pinned_until"] is None and r["last_build"]["trigger"] == "reset"
    wait_build(c, r["last_build"]["id"])
    # staging follows production
    c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": "19.0"})
    r = c.patch(f"/api/branches/{br['id']}", headers=H, json={"stage": "staging"})
    assert r.status_code in (200, 409)


def test_upgrade_database(c):
    """Like Odoo.sh's Upgrade tab: production goes to Odoo's upgrade service and comes back on a
    development branch set to the new version; its next builds keep the upgraded database."""
    from app import upgrade
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "upg", "repo": "acme/upg", "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    br = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "to19"}).json()
    wait_build(c, c.get(f"/api/branches/{br['id']}/builds", headers=H).json()[0]["id"])
    # refused: same version as production, staging/prod branches
    r = c.post(f"/api/branches/{br['id']}/upgrade", headers=H, json={})
    assert r.status_code == 400 and "version" in r.json()["detail"]
    assert c.post(f"/api/branches/{prod['id']}/upgrade", headers=H, json={}).status_code == 400
    out = c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": "19.0"}).json()
    wait_build(c, out["last_build"]["id"])

    # no subscription code in production and none given: the build fails and leaves nothing behind
    rt.query_result = []
    bd = c.post(f"/api/branches/{br['id']}/upgrade", headers=H, json={}).json()
    assert bd["trigger"] == "upgrade" and "19.0" in bd["message"]
    done = wait_build(c, bd["id"])
    assert done["status"] == "failed" and "subscription code" in done["log"]

    # the code registered in production is used
    rt.query_result = ["M1234567890"]
    done = wait_build(c, c.post(f"/api/branches/{br['id']}/upgrade", headers=H, json={}).json()["id"])
    assert done["status"] == "success", done["log"]
    assert "Upgrade to Odoo 19.0" in done["log"] and "Neutralization" in done["log"]
    assert "M1234567890" not in done["log"]
    assert any(x[0] == "query" and "database.enterprise_code" in x[2] for x in rt.calls)
    wd = upgrade.work_dir("upg", done["id"])
    assert (wd / upgrade.REPORT).is_file() and not (wd / upgrade.ORIGIN).exists()
    assert not (wd / "upgraded.dump").exists()
    b = c.get(f"/api/projects/{p['id']}", headers=H).json()["branches"][1]
    assert b["upgraded_db"] and b["upgrade_report"] == done["id"]
    r = c.get(f"/api/builds/{done['id']}/upgrade-report", headers=H)
    assert r.status_code == 200 and "Upgrade report" in r.text
    assert c.get(f"/api/builds/{bd['id']}/upgrade-report", headers=H).status_code == 404

    # a push keeps the upgraded database
    done = wait_build(c, c.post(f"/api/branches/{br['id']}/builds", headers=H).json()["id"])
    assert "database migrated by the Odoo service" in done["log"], done["log"]
    assert "demo data" not in done["log"]
    # "recreate from scratch" goes back to demo data
    done = wait_build(c, c.post(f"/api/branches/{br['id']}/reset", headers=H).json()["id"])
    assert "demo data" in done["log"]
    assert not c.get(f"/api/projects/{p['id']}", headers=H).json()["branches"][1]["upgraded_db"]


def test_slow_queries(c):
    """Like pg_slow_queries.log on Odoo.sh: a threshold per branch, the lines of its database from
    Postgres's log, and the same queries grouped."""
    from app import slowlog
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "slow", "repo": "acme/slow"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    db = names.db_name("slow", prod["name"])
    r = c.get(f"/api/branches/{prod['id']}/slow-queries", headers=H).json()
    assert r["threshold_ms"] == 0 and r["entries"] == []
    assert c.patch(f"/api/branches/{prod['id']}", headers=H, json={"slow_ms": 10}).status_code == 400
    n = len(rt.calls)
    r = c.patch(f"/api/branches/{prod['id']}", headers=H, json={"slow_ms": 500})
    assert r.status_code == 200 and r.json()["slow_ms"] == 500
    sqls = [x[1] for x in rt.calls[n:] if x[0] == "pg_admin"]
    assert any("log_line_prefix" in x and "db=%d" in x for x in sqls)
    assert any("ALTER SYSTEM SET log_min_duration_statement = 500" in x for x in sqls)
    assert any(f'ALTER DATABASE "{db}" SET log_min_duration_statement = 500' in x for x in sqls)
    rt.pg_log_text = "\n".join([
        f"2026-12-20 10:00:00.100 UTC [41] db={db} LOG:  duration: 812.500 ms  statement: SELECT * FROM res_partner",
        "\tWHERE name ilike '%rossi%' AND id IN (1, 2, 3)",
        f"2026-12-20 10:01:00.100 UTC [41] db={db} LOG:  duration: 1200.000 ms  statement: SELECT * FROM res_partner",
        "\tWHERE name ilike '%bianchi%' AND id IN (4, 5)",
        f"2026-12-20 10:02:00.100 UTC [42] db={db} LOG:  duration: 300.000 ms  statement: SELECT 1",
        "2026-12-20 10:03:00.100 UTC [43] db=altro LOG:  duration: 9000.000 ms  statement: SELECT 2",
        f"2026-12-20 10:04:00.100 UTC [44] db={db} LOG:  checkpoint starting: time",
    ])
    r = c.get(f"/api/branches/{prod['id']}/slow-queries?hours=2", headers=H).json()
    assert r["threshold_ms"] == 500 and r["hours"] == 2
    assert [e["ms"] for e in r["entries"]] == [812.5, 1200.0]
    assert "bianchi" in r["entries"][1]["query"] and "\n" in r["entries"][1]["query"]
    assert len(r["summary"]) == 1
    sm = r["summary"][0]
    assert sm["count"] == 2 and sm["max_ms"] == 1200.0 and sm["avg_ms"] == 1006.2
    assert "?" in sm["query"] and "rossi" not in sm["query"] and "(?, ...)" in sm["query"]
    # builds give a new database its threshold
    done = wait_build(c, c.post(f"/api/branches/{prod['id']}/builds", headers=H).json()["id"])
    assert "Slow queries logged from 500 ms" in done["log"]
    # off: the server-wide value goes back to -1 when no branch uses it
    n = len(rt.calls)
    c.patch(f"/api/branches/{prod['id']}", headers=H, json={"slow_ms": 0})
    sqls = [x[1] for x in rt.calls[n:] if x[0] == "pg_admin"]
    assert any("log_min_duration_statement = -1" in x for x in sqls) or slowlog._thresholds()
    assert any(f'ALTER DATABASE "{db}" RESET' in x for x in sqls)
    rt.pg_log_text = ""


def test_github_commit_status_and_webhook_check(c):
    """Like Odoo.sh: the build result on its commit, and a check (and fix) of the GitHub webhook."""
    from app import github
    github.CALLS.clear()
    github.FAKE.clear()
    p = c.post("/api/projects", headers=H, json={"name": "ghs", "repo": "acme/ghs", "git_token": "tok"}).json()
    prod = p["branches"][0]
    done = wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    import time
    time.sleep(0.3)
    st = [x for x in github.CALLS if x[0] == "POST" and "/statuses/" in x[1]]
    assert [x[2]["state"] for x in st] == ["pending", "success"], github.CALLS
    assert st[0][1] == f"/repos/acme/ghs/statuses/{done['commit']}"
    assert st[1][2]["context"] == f"forgia/{prod['name']}"
    assert st[1][2]["target_url"].endswith(f"/#/p/{p['id']}/b/{prod['id']}/build/{done['id']}")
    assert st[1][2]["description"] == "Build riuscita"
    # token without the permission: the build goes on and says so
    github.CALLS.clear()
    github.FAKE["POST /repos/acme/ghs/statuses/" + "x"] = (403, {})
    real_call = github.call

    async def refuse(token, method, path, json=None):
        github.CALLS.append((method, path, json))
        return (403, {}) if "/statuses/" in path else (200, {})
    github.call = refuse
    try:
        done = wait_build(c, c.post(f"/api/branches/{prod['id']}/builds", headers=H).json()["id"])
    finally:
        github.call = real_call
    assert done["status"] == "success" and "Commit statuses: write" in done["log"]
    assert len([x for x in github.CALLS if "/statuses/" in x[1]]) == 1   # no final status after a refusal
    # switched off in the project
    c.patch(f"/api/projects/{p['id']}", headers=H, json={"commit_status": False})
    github.CALLS.clear()
    wait_build(c, c.post(f"/api/branches/{prod['id']}/builds", headers=H).json()["id"])
    assert not [x for x in github.CALLS if "/statuses/" in x[1]]
    assert c.get(f"/api/projects/{p['id']}", headers=H).json()["commit_status"] is False

    # webhook check: wrong address and no secret, then fixed
    url = github.webhook_url()
    github.FAKE["GET /repos/acme/ghs/hooks?per_page=100"] = (200, [
        {"id": 7, "active": True, "events": ["push"], "config": {"url": "https://x.example:8444/api/webhooks/github",
                                                              "content_type": "json", "insecure_ssl": "0"},
         "last_response": {"code": 200, "status": "active"}},
        {"id": 8, "active": True, "events": ["push"], "config": {"url": "https://ci.example/hook"}}])
    r = c.get(f"/api/projects/{p['id']}/webhook", headers=H).json()
    assert r["expected_url"] == url and r["verdict"] == "problems" and len(r["hooks"]) == 1
    assert set(r["hooks"][0]["problems"]) == {"url", "secret"}
    github.CALLS.clear()
    assert c.post(f"/api/projects/{p['id']}/webhook/ping", headers=H, json={"hook_id": 7}).status_code == 200
    assert github.CALLS[0][:2] == ("POST", "/repos/acme/ghs/hooks/7/pings")
    github.CALLS.clear()
    c.post(f"/api/projects/{p['id']}/webhook/fix", headers=H, json={"hook_id": 7})
    m, path, body = github.CALLS[0]
    assert (m, path) == ("PATCH", "/repos/acme/ghs/hooks/7")
    assert body["config"]["url"] == url and body["config"]["secret"] == p["webhook_secret"] and body["events"] == ["push"]
    # no hook at all: created
    github.FAKE["GET /repos/acme/ghs/hooks?per_page=100"] = (200, [])
    assert c.get(f"/api/projects/{p['id']}/webhook", headers=H).json()["verdict"] == "missing"
    github.CALLS.clear()
    c.post(f"/api/projects/{p['id']}/webhook/fix", headers=H, json={})
    assert github.CALLS[0][:2] == ("POST", "/repos/acme/ghs/hooks")
    # token without access
    github.FAKE["GET /repos/acme/ghs/hooks?per_page=100"] = (404, {})
    r = c.get(f"/api/projects/{p['id']}/webhook", headers=H).json()
    assert r["verdict"] == "denied" and r["status"] == 404
    # the last event received is remembered
    import hashlib, hmac, json as _j
    body = _j.dumps({"repository": {"full_name": "acme/ghs"}, "zen": "hi"}).encode()
    sig = "sha256=" + hmac.new(p["webhook_secret"].encode(), body, hashlib.sha256).hexdigest()
    assert c.post("/api/webhooks/github", content=body, headers={"X-Hub-Signature-256": sig,
                                                                 "X-GitHub-Event": "ping"}).status_code == 200
    r = c.get(f"/api/projects/{p['id']}/webhook", headers=H).json()
    assert r["last_event"] == "ping" and r["last_event_at"]
    github.FAKE.clear()


def test_private_submodules_use_the_project_token():
    """Like Odoo.sh's deploy key: GitHub submodules (https, git@ or ssh://) are fetched with the
    project's token, for that git command only."""
    import types
    from app import gitops
    assert gitops.submodule_auth(types.SimpleNamespace(git_token=None)) == []
    a = gitops.submodule_auth(types.SimpleNamespace(git_token="tok"))
    assert a[::2] == ["-c"] * 3
    assert {x.split("=", 1)[1] for x in a[1::2]} == {"https://github.com/", "git@github.com:", "ssh://git@github.com/"}
    assert all(x.startswith("url.https://x-access-token:tok@github.com/.insteadOf=") for x in a[1::2])


def test_dev_database_modes(c):
    """Development branches can keep their database between builds, or start from a neutralized copy
    of production (Odoo.sh always starts again from demo data)."""
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "ddb", "repo": "acme/ddb"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    br = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat"}).json()
    wait_build(c, c.get(f"/api/branches/{br['id']}/builds", headers=H).json()[0]["id"])
    assert br["dev_db"] == "new"
    assert c.patch(f"/api/branches/{prod['id']}", headers=H, json={"dev_db": "keep"}).status_code == 400
    rebuild = lambda: wait_build(c, c.post(f"/api/branches/{br['id']}/builds", headers=H).json()["id"])  # noqa: E731
    assert "demo data" in rebuild()["log"]

    # keep: the database stays, the modules are updated
    assert c.patch(f"/api/branches/{br['id']}", headers=H, json={"dev_db": "keep"}).json()["dev_db"] == "keep"
    done = rebuild()
    assert done["status"] == "success" and "database kept between builds" in done["log"], done["log"]
    assert "demo data" not in done["log"] and "Tests not run" in done["log"]
    # recreate from scratch: a new database once, then kept again
    done = wait_build(c, c.post(f"/api/branches/{br['id']}/reset", headers=H).json()["id"])
    assert "demo data" in done["log"]
    assert "database kept" in rebuild()["log"]

    # prod: a neutralized copy at the next build, then kept; asked again with refresh_from_prod
    n = len(rt.calls)
    assert c.patch(f"/api/branches/{br['id']}", headers=H, json={"dev_db": "prod"}).json()["refresh_from_prod"]
    done = rebuild()
    assert done["status"] == "success", done["log"]
    assert f"Development: copying the production database ({prod['name']})" in done["log"]
    assert any(x[0] == "run_task" or "neutral" in str(x) for x in rt.calls[n:]) or "neutral" in done["log"].lower()
    done = rebuild()
    assert "database kept between builds, updating the modules (copy of production)" in done["log"]
    c.patch(f"/api/branches/{br['id']}", headers=H, json={"refresh_from_prod": True})
    assert "copying the production database" in rebuild()["log"]
    # another Odoo version: no copy of production possible
    out = c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": "19.0"}).json()
    done = wait_build(c, out["last_build"]["id"])
    assert "does not run on a different Odoo version" in done["log"] and "demo data" in done["log"]
    # staging resets the choice
    c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": ""})
    wait_build(c, c.get(f"/api/branches/{br['id']}/builds", headers=H).json()[0]["id"])
    r = c.patch(f"/api/branches/{br['id']}", headers=H, json={"stage": "staging"})
    if r.status_code == 200:
        assert r.json()["dev_db"] == "new"


def test_online_editor(c):
    """Editor of Odoo.sh: JupyterLab beside a development or staging branch, behind Forgia's own check."""
    from app import ide
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "editor", "odoo_version": "19.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-e", "stage": "dev"}).json()
    wait_build(c, c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()[0]["id"])
    uid = c.post("/api/users", headers=H, json={"username": "edi", "password": "edi" * 4, "role": "user"}).json()["id"]
    c.put(f"/api/projects/{p['id']}/members/{uid}", headers=H, json={"role": "developer"})
    D = _login(c, "edi", "edi" * 4)

    # never on production, and only with the role of the branch
    assert c.post(f"/api/branches/{prod['id']}/ide", headers=H).status_code == 409
    assert c.post(f"/api/branches/{prod['id']}/ide", headers=D).status_code == 403
    first = c.post(f"/api/branches/{dev['id']}/ide", headers=D).json()
    assert first["state"] == "preparing"
    end = time.time() + 5
    while (r := c.post(f"/api/branches/{dev['id']}/ide", headers=D).json())["state"] == "preparing" and time.time() < end:
        time.sleep(0.05)
    assert r["state"] == "ready", r
    cname = names.container("editor", "feat-e") + "-ide"
    assert c.get(f"/api/branches/{dev['id']}/ide", headers=D).json()["state"] == "running"
    args = rt.service_args[cname]
    assert args["image"].startswith("forgia-ide:") and args["restart"] == "no" and args["user"] == "101:101"
    assert any(x[:2] == ("build", args["image"]) for x in rt.calls)
    files = ide.image_files("odoo:19.0")
    assert "odoo-update" in files and "jupyterlab" in files["install-ide.sh"].decode()
    vols = {v["bind"]: v["mode"] for v in args["volumes"].values()}
    assert vols["/mnt/extra-addons"] == "rw" and vols["/var/lib/odoo"] == "rw"
    assert json.loads(args["env"]["FORGIA_ODOO_ARGS"])[:2] == ["-d", names.db_name("editor", "feat-e")]
    labels = next(x[2] for x in reversed(rt.calls) if x[:2] == ("service", cname))
    host = dev["url"].split("://", 1)[1]
    assert labels[f"traefik.http.routers.{cname}.rule"] == f"Host(`{host}`) && PathPrefix(`/__forgia/ide/`)"
    assert labels[f"traefik.http.middlewares.{cname}-auth.forwardauth.authResponseHeaders"] == "Authorization"
    assert odoo_router_untouched(labels)

    # Traefik's check: the ticket, once, on the branch's host, becomes a cookie for /__forgia/ide/
    url = r["url"]
    assert url.startswith(dev["url"] + "/__forgia/ide/lab?forgia_t=")
    ticket = url.split("forgia_t=", 1)[1]
    fw = lambda h, uri, **kw: c.get("/api/ide/check", headers={"x-forwarded-host": h, "x-forwarded-uri": uri,  # noqa: E731
                                                              "x-forwarded-proto": "https"}, follow_redirects=False, **kw)
    assert fw("altro.forgia.localhost", f"/__forgia/ide/lab?forgia_t={ticket}").status_code == 403
    t2 = c.post(f"/api/branches/{dev['id']}/ide", headers=D).json()["url"].split("forgia_t=", 1)[1]
    ok = fw(host, f"/__forgia/ide/lab?forgia_t={t2}")
    assert ok.status_code == 303 and ok.headers["location"] == f"https://{host}/__forgia/ide/lab"
    cookie = ok.headers["set-cookie"]
    assert "forgia_ide=" in cookie and "Path=/__forgia/ide/" in cookie and "HttpOnly" in cookie and "Secure" in cookie
    assert fw(host, f"/__forgia/ide/lab?forgia_t={t2}").status_code == 403   # once only
    value = cookie.split("forgia_ide=", 1)[1].split(";", 1)[0].strip('"')
    c.cookies.clear()
    good = fw(host, "/__forgia/ide/api/kernels", cookies={"forgia_ide": value})
    assert good.status_code == 200 and good.headers["authorization"] == "token " + ide.token(cname)
    assert args["env"]["JUPYTER_TOKEN"] == ide.token(cname)
    assert fw(host, "/__forgia/ide/lab").status_code == 401                     # no cookie
    assert fw("altro.forgia.localhost", "/x", cookies={"forgia_ide": value}).status_code == 401
    assert fw(host, "/x", cookies={"forgia_ide": value[:-2] + "00"}).status_code == 401
    # the user leaves the project: the next check (after the short cache) refuses
    ide._checked.clear()
    c.delete(f"/api/projects/{p['id']}/members/{uid}", headers=H)
    assert fw(host, "/__forgia/ide/lab", cookies={"forgia_ide": value}).status_code == 401
    c.cookies.clear()

    # Restart Odoo: reads the Python code again, with the role of the branch
    assert c.post(f"/api/branches/{dev['id']}/restart", headers=H).json() == {"ok": True}
    assert ("restart", names.container("editor", "feat-e")) in rt.calls

    # a build closes the editor and says so
    done = wait_build(c, c.post(f"/api/branches/{dev['id']}/builds", headers=H).json()["id"])
    assert "Online editor closed for the build" in done["log"] and rt.status(cname) == "absent"
    # closed by hand, and removed with the branch
    c.post(f"/api/branches/{dev['id']}/ide", headers=H)
    end = time.time() + 5
    while c.post(f"/api/branches/{dev['id']}/ide", headers=H).json()["state"] != "ready" and time.time() < end:
        time.sleep(0.05)
    assert c.delete(f"/api/branches/{dev['id']}/ide", headers=H).json()["state"] == "absent"
    assert rt.status(cname) == "absent"
    ev = c.get("/api/audit?user=edi", headers=H).json()
    assert any(e["action"] == "branch.ide" and e["target"] == "editor/feat-e" for e in ev)


def odoo_router_untouched(labels):
    return not any(k.endswith(".rule") and "PathPrefix" not in v for k, v in labels.items())


def test_manual_assistant(c):
    """Questions answered only from the manual: settings in System, sections found per language,
    citations turned into sources with pages; the call to OpenRouter is replaced by assistant.FAKE."""
    from app import assistant
    assistant.FAKE.clear()
    assistant._calls.clear()
    assistant.FAKE["answer"] = "x"
    s = c.get("/api/system/assistant", headers=H).json()
    assert s["enabled"] is False and s["model"] == assistant.DEFAULT_MODEL and s["manual"] is True
    assert c.get("/api/assistant", headers=H).json()["enabled"] is False
    r = c.post("/api/assistant/ask", headers=H, json={"question": "come faccio un backup?", "lang": "it"})
    assert r.status_code == 400 and "provider" in r.json()["detail"]
    assert c.post("/api/system/assistant/test", headers=H).status_code == 400
    assert c.put("/api/system/assistant", headers=H, json={"api_key": "bad key with spaces", "model": "x"}).status_code == 400
    assert c.put("/api/system/assistant", headers=H, json={"model": "bad model name"}).status_code == 422
    key = "sk-or-v1-" + "a1" * 32
    out = c.put("/api/system/assistant", headers=H, json={"api_key": key, "model": "~anthropic/claude-haiku-latest"}).json()
    assert out["enabled"] and out["key_hint"] == "…" + key[-4:] and "api_key" not in out
    assert key not in json.dumps(c.get("/api/system/assistant", headers=H).json())
    # empty key keeps the stored one
    assert c.put("/api/system/assistant", headers=H, json={"model": "~anthropic/claude-sonnet-latest"}).json()["has_key"]
    st = c.get("/api/assistant", headers=H).json()
    assert st == {"enabled": True, "model": "~anthropic/claude-sonnet-latest", "provider": "openrouter"}
    t = c.post("/api/system/assistant/test", headers=H).json()
    assert t["ok"] is True

    # Italian question: the notifications section is found and sent to the model; [8.11] becomes a source
    assistant.FAKE["calls"] = []
    assistant.FAKE["answer"] = "Vai in **Sistema → Notifiche** e scrivi il server SMTP [8.11]. Vedi anche [9.9]."
    r = c.post("/api/assistant/ask", headers=H, json={"question": "Come imposto le notifiche email con il server SMTP?", "lang": "it"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["found"] and [x["s"] for x in j["sources"]] == ["8.11"]  # 9.9 does not exist: dropped
    src = j["sources"][0]
    assert src["title"].startswith("8.11") and src["from"] and src["to"] >= src["from"]
    call = assistant.FAKE["calls"][-1]
    assert call["model"] == "~anthropic/claude-sonnet-latest"
    system = call["system"]
    assert "[8.11]" in system and "Answer in Italian" in system and call["messages"][-1]["content"].startswith("Come imposto")

    # same question in French: French manual, answer asked in French; follow-up keeps the history
    r = c.post("/api/assistant/ask", headers=H, json={
        "question": "Et pour le mot de passe ?", "lang": "fr",
        "history": [{"role": "user", "content": "Comment configurer les notifications par e-mail SMTP ?"},
                    {"role": "assistant", "content": "Dans Système → Notifications [8.11]."}]})
    assert r.status_code == 200
    call = assistant.FAKE["calls"][-1]
    assert "Answer in French" in call["system"] and "Notifications par e-mail" in call["system"]
    assert [m["role"] for m in call["messages"]] == ["user", "assistant", "user"]

    # no citation in the answer: the best sections found are shown
    assistant.FAKE["answer"] = "Il manuale non tratta questo argomento."
    j = c.post("/api/assistant/ask", headers=H, json={"question": "backup fuori sede", "lang": "it"}).json()
    assert 1 <= len(j["sources"]) <= 3
    # nothing in the manual: no call to the model
    n = len(assistant.FAKE["calls"])
    j = c.post("/api/assistant/ask", headers=H, json={"question": "zzqx wwkk", "lang": "es"}).json()
    assert j == {"answer": "", "found": False, "sources": [], "model": "~anthropic/claude-sonnet-latest"}
    assert len(assistant.FAKE["calls"]) == n
    # OpenRouter errors reach the console as they are
    assistant.FAKE["error"] = "OpenRouter ha risposto 401: User not found."
    r = c.post("/api/assistant/ask", headers=H, json={"question": "backup", "lang": "en"})
    assert r.status_code == 502 and r.json()["detail"].startswith("OpenRouter ha risposto 401")
    assert c.post("/api/system/assistant/test", headers=H).json()["ok"] is False
    del assistant.FAKE["error"]

    # every signed-in user can ask, only Admins change the settings; questions are rate limited
    c.post("/api/users", headers=H, json={"username": "chiede", "password": "Password-123", "role": "user"})
    tok = c.post("/api/auth/login", json={"username": "chiede", "password": "Password-123"}).json()["token"]
    U = {"Authorization": f"Bearer {tok}"}
    assert c.get("/api/system/assistant", headers=U).status_code == 403
    assert c.get("/api/assistant", headers=U).json()["enabled"] is True
    assert c.post("/api/assistant/ask", headers=U, json={"question": "build", "lang": "en"}).status_code == 200
    assert c.get("/api/assistant").status_code == 401
    assistant._calls["chiede"] = [time.time()] * assistant.RATE[0]
    assert c.post("/api/assistant/ask", headers=U, json={"question": "build", "lang": "en"}).status_code == 429

    # any OpenRouter model, not only Claude: the name goes to OpenRouter as it is
    for m in ("openai/gpt-4o-mini", "meta-llama/llama-3.3-70b-instruct:free", "google/gemini-2.5-flash"):
        assert c.put("/api/system/assistant", headers=H, json={"model": m}).json()["model"] == m
        c.post("/api/assistant/ask", headers=H, json={"question": "backup", "lang": "it"})
        assert assistant.FAKE["calls"][-1]["model"] == m

    # other providers: each keeps its own key and model; the active one answers
    out = c.put("/api/system/assistant", headers=H, json={"provider": "anthropic", "api_key": "sk-ant-api03-" + "x" * 30}).json()
    assert out["provider"] == "anthropic" and out["model"] == "claude-opus-5-5" and out["enabled"]
    prov = {p["id"]: p for p in out["providers"]}
    assert prov["openrouter"]["has_key"] and prov["openrouter"]["model"] == "google/gemini-2.5-flash"
    assert prov["anthropic"]["key_hint"].endswith("xxxx") and not prov["openai"]["has_key"]
    c.post("/api/assistant/ask", headers=H, json={"question": "backup", "lang": "it"})
    assert assistant.FAKE["calls"][-1]["provider"] == "anthropic" and assistant.FAKE["calls"][-1]["model"] == "claude-opus-5-5"
    # a provider without a default model needs one
    out = c.put("/api/system/assistant", headers=H, json={"provider": "deepseek", "api_key": "sk-" + "d" * 30}).json()
    assert out["provider"] == "deepseek" and out["enabled"] is False and out["model"] == ""
    assert c.post("/api/system/assistant/test", headers=H).status_code == 400
    out = c.put("/api/system/assistant", headers=H, json={"provider": "deepseek", "model": "deepseek-chat"}).json()
    assert out["enabled"] and {p["id"]: p for p in out["providers"]}["anthropic"]["has_key"]
    # any OpenAI-compatible service at an address of your choice (a local Ollama needs no key)
    assert c.put("/api/system/assistant", headers=H, json={"provider": "custom", "base_url": "ftp://x", "model": "m"}).status_code == 400
    assert c.put("/api/system/assistant", headers=H, json={"provider": "custom", "base_url": "", "model": "m"}).status_code == 400
    out = c.put("/api/system/assistant", headers=H, json={"provider": "custom", "base_url": "http://ollama:11434/v1/", "model": "llama3.3"}).json()
    assert out["enabled"] and out["provider"] == "custom"
    c.post("/api/assistant/ask", headers=H, json={"question": "backup", "lang": "it"})
    assert assistant.FAKE["calls"][-1]["base"] == "http://ollama:11434/v1" and assistant.FAKE["calls"][-1]["model"] == "llama3.3"
    # a different address for a known provider, and back to its own with ""
    out = c.put("/api/system/assistant", headers=H, json={"provider": "openai", "api_key": "sk-proj-" + "o" * 30, "model": "gpt-x", "base_url": "https://proxy.example.com/v1"}).json()
    assert {p["id"]: p for p in out["providers"]}["openai"]["base_url"] == "https://proxy.example.com/v1"
    out = c.put("/api/system/assistant", headers=H, json={"provider": "openai", "base_url": ""}).json()
    assert {p["id"]: p for p in out["providers"]}["openai"]["base_url"] == "https://api.openai.com/v1"
    assert out["model"] == "gpt-x"
    assert c.get("/api/system/assistant/models?provider=openai", headers=H).status_code == 200
    # back to OpenRouter: its key and model were kept
    out = c.put("/api/system/assistant", headers=H, json={"provider": "openrouter"}).json()
    assert out["enabled"] and out["model"] == "google/gemini-2.5-flash"

    # removing the key turns the assistant off
    assert c.put("/api/system/assistant", headers=H, json={"clear_key": True, "model": "~anthropic/claude-sonnet-latest"}).json()["enabled"] is False
    c.put("/api/system/assistant", headers=H, json={"provider": "anthropic", "clear_key": True})
    assert c.get("/api/assistant", headers=H).json()["enabled"] is False
    assistant.FAKE.clear()


def test_manual_text_covers_every_section():
    """web/manual/text.json (written by docs/manual_forgia.py) has the same sections as pages.json."""
    base = os.path.join(os.path.dirname(__file__), "..", "web", "manual")
    text = json.load(open(os.path.join(base, "text.json"), encoding="utf-8"))
    pages = json.load(open(os.path.join(base, "pages.json"), encoding="utf-8"))
    for lang in ("it", "en", "es", "fr"):
        assert {c["s"] for c in text[lang]} == set(pages[lang]["sections"]), lang


def _tested_upgrade(c, name):
    """A project on 18.0 with a development branch on 19.0 whose test migration went well."""
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": name, "repo": f"acme/{name}", "git_token": "tok",
                                                 "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    br = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "to19"}).json()
    wait_build(c, c.get(f"/api/branches/{br['id']}/builds", headers=H).json()[0]["id"])
    out = c.patch(f"/api/branches/{br['id']}", headers=H, json={"odoo_version": "19.0"}).json()
    wait_build(c, out["last_build"]["id"])
    rt.query_result = ["M1234567890"]
    done = wait_build(c, c.post(f"/api/branches/{br['id']}/upgrade", headers=H, json={}).json()["id"])
    assert done["status"] == "success", done["log"]
    return p, prod, br


def test_upgrade_production(c, monkeypatch):
    """Like "Upgrade production" on Odoo.sh: after the test, production stops, its current database goes
    to Odoo's service in production mode, and it starts again on the new version with the tested code."""
    from app import github, upgrade
    rt = get_runtime()
    github.CALLS.clear()
    github.FAKE.clear()
    p, prod, br = _tested_upgrade(c, "upgp")
    proj = lambda: c.get(f"/api/projects/{p['id']}", headers=H).json()  # noqa: E731
    assert proj()["branches"][1]["upgrade_ready"]
    url = f"/api/branches/{br['id']}/upgrade-production"
    # the project's name must be typed again; production itself is refused
    assert c.post(url, headers=H, json={"confirm": "x"}).status_code == 400
    assert c.post(f"/api/branches/{prod['id']}/upgrade-production", headers=H, json={"confirm": "upgp"}).status_code == 400
    tested = c.get(f"/api/branches/{br['id']}/builds", headers=H).json()[0]["commit"]
    # the tested branch must contain production's commits
    github.FAKE[f"GET /repos/acme/upgp/compare/{prod['name']}...{tested}"] = (200, {"status": "diverged"})
    r = c.post(url, headers=H, json={"confirm": "upgp"})
    assert r.status_code == 409 and "production's commits" in r.json()["detail"]
    github.FAKE[f"GET /repos/acme/upgp/compare/{prod['name']}...{tested}"] = (200, {"status": "ahead"})

    # the service fails: production goes back as it was, GitHub untouched
    real = upgrade.run_service

    async def broken(*a, **k):
        return None
    monkeypatch.setattr(upgrade, "run_service", broken)
    bd = c.post(url, headers=H, json={"confirm": "upgp"}).json()
    assert bd["trigger"] == "upgrade-prod" and bd["commit"] == tested
    done = wait_build(c, bd["id"])
    assert done["status"] == "failed" and "Rollback" in done["log"], done["log"]
    assert proj()["odoo_version"] == "18.0" and rt.status(names.container("upgp", prod["name"])) == "running"
    assert not any(x[0] == "PATCH" for x in github.CALLS)
    db = names.db_name("upgp", prod["name"])
    assert rt.db_exists(db) and not rt.db_exists(upgrade.new_db_name(db))

    # it works: backup, upgraded database swapped in, project on 19.0, GitHub branch moved
    monkeypatch.setattr(upgrade, "run_service", real)
    modes = []

    async def spy(wd, target, contract, out, mode="test"):
        modes.append(mode)
        return await real(wd, target, contract, out, mode)
    monkeypatch.setattr(upgrade, "run_service", spy)
    done = wait_build(c, c.post(url, headers=H, json={"confirm": "upgp"}).json()["id"])
    assert done["status"] == "success", done["log"]
    assert modes == ["production"]
    assert "the site stays down" in done["log"] and "Production upgraded to Odoo 19.0" in done["log"]
    assert "M1234567890" not in done["log"]
    after = proj()
    assert after["odoo_version"] == "19.0"
    b2 = next(x for x in after["branches"] if x["id"] == br["id"])
    assert b2["odoo_version"] == "" and not b2["upgrade_ready"]
    assert ("PATCH", f"/repos/acme/upgp/git/refs/heads/{prod['name']}", {"sha": tested, "force": False}) in github.CALLS
    assert rt.db_exists(db) and not rt.db_exists(upgrade.old_db_name(db))
    kinds = [x["kind"] for x in c.get(f"/api/projects/{p['id']}/backups", headers=H).json()]
    assert kinds.count("pre-upgrade") == 2
    ev = c.get("/api/audit", headers=H).json()
    assert any(e["action"] == "project.upgrade" and e["target"] == "upgp" for e in ev)


def _ed25519():
    """A new ed25519 key: (paramiko key, OpenSSH public line)."""
    import io
    import paramiko
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                          serialization.NoEncryption()).decode()
    pub = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    return paramiko.Ed25519Key.from_private_key(io.StringIO(pem)), pub


def _ssh(port, user, key, command=None, env=None, pty=False, send=b""):
    """(exit code, stdout, stderr) of one SSH session to Forgia."""
    import paramiko
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        cli.connect("127.0.0.1", port=port, username=user, pkey=key, look_for_keys=False, allow_agent=False, timeout=10)
        ch = cli.get_transport().open_session()
        for k, v in (env or {}).items():
            ch.set_environment_variable(k, v)
        if pty:
            ch.get_pty(width=100, height=30)
        ch.exec_command(command) if command is not None else ch.invoke_shell()
        if send:
            time.sleep(0.3)
            ch.sendall(send)
        out, err = b"", b""
        end = time.time() + 10
        while time.time() < end:
            if ch.recv_ready():
                out += ch.recv(65536)
            elif ch.recv_stderr_ready():
                err += ch.recv_stderr(65536)
            elif ch.exit_status_ready() and not ch.recv_ready() and not ch.recv_stderr_ready():
                break
            else:
                time.sleep(0.02)
        return ch.recv_exit_status(), out.decode(errors="replace"), err.decode(errors="replace")
    finally:
        cli.close()


def test_ssh_for_collaborators(c, monkeypatch):
    """SSH like Odoo.sh: personal keys, the console's role rules, the Odoo commands ready."""
    import paramiko
    from app import sshgate
    from app.auth import audit  # noqa: F401
    rt = get_runtime()
    p = c.post("/api/projects", headers=H, json={"name": "sshprj", "odoo_version": "18.0"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "feat-ssh", "stage": "dev"}).json()
    wait_build(c, c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()[0]["id"])
    dev = c.get(f"/api/projects/{p['id']}", headers=H).json()["branches"]
    dev_b = next(b for b in dev if b["name"] == "feat-ssh")
    prod_b = next(b for b in dev if b["stage"] == "prod")
    assert dev_b["container"] == names.container("sshprj", "feat-ssh")
    uid = c.post("/api/users", headers=H, json={"username": "sven", "password": "sven" * 3, "role": "user"}).json()["id"]
    c.put(f"/api/projects/{p['id']}/members/{uid}", headers=H, json={"role": "developer"})
    D = _login(c, "sven", "sven" * 3)

    # keys: personal, validated, one owner only; the emergency token has none
    key, pub = _ed25519()
    assert c.get("/api/auth/ssh-keys", headers=H).status_code == 409
    assert c.post("/api/auth/ssh-keys", headers=D, json={"key": "ciao"}).status_code == 400
    assert "privata" in c.post("/api/auth/ssh-keys", headers=D, json={"key": "-----BEGIN OPENSSH PRIVATE KEY----- x"}).json()["detail"]
    weak = paramiko.RSAKey.generate(1024)
    assert "RSA" in c.post("/api/auth/ssh-keys", headers=D, json={"key": f"ssh-rsa {weak.get_base64()}"}).json()["detail"]
    r = c.post("/api/auth/ssh-keys", headers=D, json={"key": pub + " sven@pc", "name": ""})
    assert r.status_code == 201, r.text
    k = r.json()
    assert k["name"] == "sven@pc" and k["type"] == "ssh-ed25519" and k["fingerprint"].startswith("SHA256:")
    assert c.post("/api/auth/ssh-keys", headers=D, json={"key": pub}).json()["detail"] == "questa chiave è già registrata"
    assert c.post("/api/auth/ssh-keys", headers=H, json={"key": pub}).status_code == 409
    assert [x["id"] for x in c.get("/api/auth/ssh-keys", headers=D).json()] == [k["id"]]
    assert next(u for u in c.get("/api/users", headers=H).json() if u["username"] == "sven")["ssh_keys"] == 1

    # GitHub import: the keys of the linked account, duplicates skipped
    assert c.post("/api/auth/ssh-keys/github", headers=D).status_code == 409
    c.patch(f"/api/users/{uid}", headers=H, json={"github_login": "sven-gh"})
    key2, pub2 = _ed25519()
    monkeypatch.setattr(sshgate, "github_keys", lambda login: f"{pub}\n{pub2}\n\n")
    r = c.post("/api/auth/ssh-keys/github", headers=D).json()
    assert (r["added"], r["skipped"]) == (1, 1) and r["keys"][0]["name"] == "GitHub sven-gh"

    # the server: off in tests until started on a free port
    assert c.get("/api/ssh", headers=D).json()["enabled"] is False
    monkeypatch.setattr(sshgate.settings, "ssh_listen", 2222)
    port = sshgate.start(port=0, host="127.0.0.1")
    try:
        info = c.get("/api/ssh", headers=D).json()
        assert info["enabled"] and info["port"] == 2222 and info["host_key"].startswith("SHA256:")
        # unknown key: refused before anything
        stranger, _ = _ed25519()
        with pytest.raises(paramiko.AuthenticationException):
            _ssh(port, dev_b["container"], stranger, "true")
        # the list of reachable branches, in the client's language
        code, out, _ = _ssh(port, "forgia", key, "", env={"LANG": "en_US.UTF-8"})
        assert code == 0 and "Branches sven can reach over SSH" in out
        assert dev_b["container"] in out and prod_b["container"] not in out
        # a developer: development yes, production no (role message), other containers do not exist
        code, out, err = _ssh(port, prod_b["container"], key, "id")
        assert code == 1 and "non permette l'accesso SSH ai branch di produzione" in err
        code, _, err = _ssh(port, "forgia-nessuno-x", key, "id", env={"LANG": "fr_FR"})
        assert code == 1 and "Branche introuvable" in err
        # one command: run in the container with the ready commands defined, audited
        n = len(rt.calls)
        code, out, _ = _ssh(port, dev_b["container"], key2, "odoo-update sale")
        assert code == 0 and "(simulato) $ odoo-update sale" in out
        call = next(x for x in rt.calls[n:] if x[0] == "open_exec")
        assert call[1] == dev_b["container"] and call[4] is False
        script = call[2][-1]
        assert "odoo-update()" in script and "odoo-test()" in script and "--test-enable" in script
        assert call[3]["PGDATABASE"] == names.db_name("sshprj", "feat-ssh")
        ev = c.get("/api/audit?user=sven", headers=H).json()
        assert any(e["action"] == "branch.ssh" and e["detail"] == "odoo-update sale" for e in ev)
        assert any(e["action"] == "ssh.key_add" for e in ev)
        assert any(x["last_used"] for x in c.get("/api/auth/ssh-keys", headers=D).json())
        # the server log, read by Forgia itself
        code, out, _ = _ssh(port, dev_b["container"], key, "odoo-log 50")
        assert code == 0
        # an interactive shell with a terminal: banner and functions in the rc file, typed lines reach the container
        n = len(rt.calls)
        code, out, _ = _ssh(port, dev_b["container"], key, None, pty=True, send=b"psql -c 'select 1'\rexit\r")
        assert "(simulato) $ psql -c 'select 1'" in out
        call = next(x for x in rt.calls[n:] if x[0] == "open_exec")
        assert call[4] is True and call[3]["TERM"] == "vt100"
        rc = call[2][-1]
        assert "--rcfile" in rc and "sven, ruolo developer" in rc and "odoo-shell()" in rc
        assert any(x[0] == "resize" for x in rt.calls[n:])
        # production for an Admin: no tests there
        P = c.post("/api/auth/ssh-keys", headers=D, json={"key": pub}).status_code
        assert P == 400
        c.put(f"/api/projects/{p['id']}/members/{uid}", headers=H, json={"role": "admin"})
        n = len(rt.calls)
        code, out, _ = _ssh(port, prod_b["container"], key, "odoo-help")
        assert code == 0
        script = next(x for x in rt.calls[n:] if x[0] == "open_exec")[2][-1]
        assert "I test girano solo sui branch di sviluppo" in script
        # a deleted key no longer opens anything; a deactivated user neither
        c.delete(f"/api/auth/ssh-keys/{k['id']}", headers=D)
        with pytest.raises(paramiko.AuthenticationException):
            _ssh(port, dev_b["container"], key, "true")
        c.patch(f"/api/users/{uid}", headers=H, json={"active": False})
        with pytest.raises(paramiko.AuthenticationException):
            _ssh(port, dev_b["container"], key2, "true")
        # the revocation check of an open session uses the same rules
        assert sshgate.access(uid, dev_b["container"])[0] == "unknown"
    finally:
        sshgate.stop()
        c.patch(f"/api/users/{uid}", headers=H, json={"active": True})


def test_public_demo_link_for_clients(c, monkeypatch):
    """A link to a development or staging branch for clients: no Forgia account, Odoo opens as the chosen user."""
    from datetime import timedelta
    from app import connect
    from app.db import SessionLocal
    from app.models import Branch
    p = c.post("/api/projects", headers=H, json={"name": "demo-clienti"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    dev = c.post(f"/api/projects/{p['id']}/branches", headers=H, json={"name": "demo-x"}).json()
    wait_build(c, c.get(f"/api/branches/{dev['id']}/builds", headers=H).json()[0]["id"])
    uid = c.post("/api/users", headers=H, json={"username": "colla3", "password": "colla3" * 3, "role": "user"}).json()["id"]
    c.put(f"/api/projects/{p['id']}/members/{uid}", headers=H, json={"role": "developer"})
    D = _login(c, "colla3", "colla3" * 3)
    rt = get_runtime()
    seen = []

    def fake_exec(name, cmd, env=None):
        seen.append(dict(env or {}))
        return 0, f"FORGIA_SID=sid-pub\nFORGIA_LOGIN={(env or {}).get('FORGIA_AS') or 'admin'}\n"
    monkeypatch.setattr(rt, "exec", fake_exec)

    # project Admins only, never production
    assert c.get(f"/api/branches/{dev['id']}/public", headers=D).status_code == 403
    assert c.get(f"/api/branches/{dev['id']}/public", headers=H).json()["enabled"] is False
    r = c.put(f"/api/branches/{prod['id']}/public", headers=H, json={"enabled": True})
    assert r.status_code == 409 and r.json()["detail"].startswith("the public link is not available")
    r = c.put(f"/api/branches/{dev['id']}/public", headers=H, json={"enabled": True, "login": "demo@ex.com", "days": 7})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["enabled"] and out["login"] == "demo@ex.com" and out["until"] and not out["expired"]
    assert out["url"].startswith(dev["url"] + "/__forgia/connect/demo/")
    token = out["url"].rsplit("/", 1)[1]
    host = dev["url"].split("://", 1)[1]
    br = [b for b in c.get(f"/api/projects/{p['id']}", headers=H).json()["branches"] if b["id"] == dev["id"]][0]
    assert br["public"] is True

    # anyone with the link, on the branch's own host, many times
    for _ in range(2):
        ok = c.get(f"/__forgia/connect/demo/{token}", headers={"host": host, "x-forwarded-for": "203.0.113.9"},
                   follow_redirects=False)
        assert ok.status_code == 303 and ok.headers["location"] == "/web"
        assert "session_id=sid-pub" in ok.headers["set-cookie"] and "Max-Age=86400" in ok.headers["set-cookie"]
    assert seen[-1]["FORGIA_AS"] == "demo@ex.com"
    # wrong host or token: a page in the visitor's language first
    bad = c.get(f"/__forgia/connect/demo/{token}", headers={"host": "altro.forgia.localhost", "accept-language": "es-ES"})
    assert bad.status_code == 403 and bad.text.index("Enlace no válido") < bad.text.index("Link non valido")
    assert c.get("/__forgia/connect/demo/" + "x" * 32, headers={"host": host}).status_code == 403
    # the activity log has every opening, with the visitor's address
    ev = c.get("/api/audit?action=branch.public_open", headers=H).json()
    ev = ev["events"] if isinstance(ev, dict) else ev
    assert any(e["target"] == "demo-clienti/demo-x" and e["ip"] == "203.0.113.9" for e in ev)

    # too many openings
    monkeypatch.setattr(connect, "DEMO_RATE", (3, 600))
    codes = [c.get(f"/__forgia/connect/demo/{token}", headers={"host": host}, follow_redirects=False).status_code
             for _ in range(3)]
    assert codes[-1] == 429
    connect._opens.clear()

    # stopped instance
    cname = names.container("demo-clienti", "demo-x")
    rt.containers[cname] = "exited"
    assert c.get(f"/__forgia/connect/demo/{token}", headers={"host": host}).status_code == 503
    rt.containers[cname] = "running"

    # expired
    with SessionLocal() as s:
        b = s.get(Branch, dev["id"])
        b.public_until = b.public_until - timedelta(days=8)
        s.commit()
    assert c.get(f"/api/branches/{dev['id']}/public", headers=H).json()["expired"] is True
    assert c.get(f"/__forgia/connect/demo/{token}", headers={"host": host}).status_code == 403

    # new link: the old one stops working; no expiry and the administrator
    r = c.put(f"/api/branches/{dev['id']}/public", headers=H, json={"enabled": True, "days": 0, "new_link": True}).json()
    t2 = r["url"].rsplit("/", 1)[1]
    assert t2 != token and r["until"] is None and r["login"] == ""
    assert c.get(f"/__forgia/connect/demo/{token}", headers={"host": host}).status_code == 403
    assert c.get(f"/__forgia/connect/demo/{t2}", headers={"host": host}, follow_redirects=False).status_code == 303
    assert "FORGIA_AS" not in seen[-1]
    # off
    assert c.put(f"/api/branches/{dev['id']}/public", headers=H, json={"enabled": False}).json()["url"] == ""
    assert c.get(f"/__forgia/connect/demo/{t2}", headers={"host": host}).status_code == 403
    ev = c.get("/api/audit?action=branch.public", headers=H).json()
    ev = ev["events"] if isinstance(ev, dict) else ev
    assert any(e["detail"] == "disattivato" for e in ev)


def test_project_creates_its_github_repository(c):
    """New project: the GitHub repository is created with it (README, Python .gitignore, the production branch,
    the push webhook), or nothing is saved."""
    from app import github
    github.CALLS.clear()
    github.FAKE.clear()
    try:
        # the token's user owns it; production branch "production" instead of GitHub's "main"
        github.FAKE["GET /user"] = (200, {"login": "maria"})
        github.FAKE["POST /user/repos"] = (201, {"full_name": "maria/nuovo-erp", "html_url": "https://github.com/maria/nuovo-erp",
                                                 "default_branch": "main", "private": True})
        github.FAKE["GET /repos/maria/nuovo-erp/git/ref/heads/main"] = (200, {"object": {"sha": "abc"}})
        r = c.post("/api/projects", headers=H, json={"name": "nuovo-erp", "repo": "Maria/nuovo-erp", "git_token": "tok",
                                                     "production_branch": "production", "create_repo": True})
        assert r.status_code == 201, r.text
        calls = [(m, path) for m, path, _ in github.CALLS]
        body = next(j for m, path, j in github.CALLS if path == "/user/repos")
        assert body["name"] == "nuovo-erp" and body["private"] is True and body["auto_init"] is True
        assert ("POST", "/repos/maria/nuovo-erp/git/refs") in calls
        assert next(j for m, path, j in github.CALLS if m == "PATCH") == {"default_branch": "production"}
        hook = next(j for m, path, j in github.CALLS if path == "/repos/Maria/nuovo-erp/hooks")
        assert hook["events"] == ["push"] and hook["config"]["secret"]
        assert r.json()["branches"][0]["name"] == "production"
        ev = c.get("/api/audit?action=project.repo_create", headers=H).json()
        ev = ev["events"] if isinstance(ev, dict) else ev
        assert any(e["target"] == "nuovo-erp" for e in ev)

        # an organization, public
        github.CALLS.clear()
        r = c.post("/api/projects", headers=H, json={"name": "org-erp", "repo": "acme/org-erp", "git_token": "tok",
                                                     "create_repo": True, "repo_private": False})
        assert r.status_code == 201, r.text
        body = next(j for m, path, j in github.CALLS if path == "/orgs/acme/repos")
        assert body["private"] is False and not any(m == "PATCH" for m, _, _ in github.CALLS)

        # already there, missing token, token without permission: nothing saved
        github.FAKE["POST /user/repos"] = (422, {"message": "name already exists"})
        r = c.post("/api/projects", headers=H, json={"name": "doppio", "repo": "maria/doppio", "git_token": "tok",
                                                     "create_repo": True})
        assert r.status_code == 409 and r.json()["detail"].startswith("a repository with this name already exists")
        r = c.post("/api/projects", headers=H, json={"name": "doppio", "repo": "maria/doppio", "create_repo": True})
        assert r.status_code == 400 and r.json()["detail"].startswith("to create the repository")
        github.FAKE["POST /user/repos"] = (403, {})
        r = c.post("/api/projects", headers=H, json={"name": "doppio", "repo": "maria/doppio", "git_token": "tok",
                                                     "create_repo": True})
        assert r.status_code == 400 and "Administration: write" in r.json()["detail"]
        github.FAKE["GET /user"] = (401, {})
        r = c.post("/api/projects", headers=H, json={"name": "doppio", "repo": "maria/doppio", "git_token": "tok",
                                                     "create_repo": True})
        assert r.status_code == 400 and r.json()["detail"] == "GitHub token not valid or expired"
        assert all(x["name"] != "doppio" for x in c.get("/api/projects", headers=H).json())
    finally:
        github.FAKE.clear()


def test_open_uses_a_session_made_ahead(c, monkeypatch):
    """Open is immediate: the Odoo session is made in the background before the click (odoo shell is slow)."""
    from app import connect
    p = c.post("/api/projects", headers=H, json={"name": "apri-veloce"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    rt = get_runtime()
    shells, checks = [], []
    n = iter(range(1, 1000))

    def fake_exec(name, cmd, env=None):
        if cmd.startswith("for f in /var/lib/odoo/sessions/"):
            checks.append(cmd)
            return (0 if "gone" not in cmd else 1), ""
        shells.append(cmd)
        return 0, f"FORGIA_SID=sid{next(n):04d}abcdefghijklmnop\nFORGIA_LOGIN=admin\n"
    monkeypatch.setattr(rt, "exec", fake_exec)
    connect._spares.clear()

    assert c.post(f"/api/branches/{prod['id']}/connect/warm", headers=H).json() == {"ready": False}
    assert len(shells) == 1 and (prod["id"], "") in connect._spares
    assert c.post(f"/api/branches/{prod['id']}/connect/warm", headers=H).json() == {"ready": True}
    assert len(shells) == 1                      # nothing made twice

    # Open hands out the ready session (one check of its file, no odoo shell) and makes the next one
    r = c.post(f"/api/branches/{prod['id']}/connect", headers=H).json()
    t = r["url"].split("t=", 1)[1]
    assert connect._tickets[t][0] == "sid0001abcdefghijklmnop" and len(checks) == 1
    assert len(shells) == 2 and connect._spares[(prod["id"], "")][0] == "sid0002abcdefghijklmnop"

    # a spare whose file Odoo removed (logout, renewal) is not used
    sid, login, key, made = connect._spares[(prod["id"], "")]
    connect._spares[(prod["id"], "")] = ("gone" + sid, login, key, made)
    r = c.post(f"/api/branches/{prod['id']}/connect", headers=H).json()
    assert connect._tickets[r["url"].split("t=", 1)[1]][0] == "sid0003abcdefghijklmnop"
    # nor one made before the last build, nor a stale one
    connect._spares[(prod["id"], "")] = ("sid9999abcdefghijklmnop", "admin", "old-build", time.time())
    r = c.post(f"/api/branches/{prod['id']}/connect", headers=H).json()
    assert connect._tickets[r["url"].split("t=", 1)[1]][0] != "sid9999abcdefghijklmnop"
    connect._spares[(prod["id"], "")] = ("sid8888abcdefghijklmnop", "admin", connect._spares[(prod["id"], "")][2],
                                          time.time() - connect.SPARE_TTL - 1)
    r = c.post(f"/api/branches/{prod['id']}/connect", headers=H).json()
    assert connect._tickets[r["url"].split("t=", 1)[1]][0] != "sid8888abcdefghijklmnop"
    connect._spares.clear()


def test_open_makes_the_session_without_odoo_shell(c, monkeypatch):
    """The quick way (SQL + Odoo's session store, checked by the instance itself); odoo shell only if it is refused."""
    from app import connect
    p = c.post("/api/projects", headers=H, json={"name": "apri-sql"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    rt = get_runtime()
    seen = []
    mode = {"fast": "ok"}

    def fake_exec(name, cmd, env=None):
        env = dict(env or {})
        seen.append(("fast" if cmd.startswith("python3 - <<") else "shell" if cmd.startswith("odoo shell") else "other", env))
        if cmd.startswith("python3 - <<"):
            if env.get("FORGIA_WARM_SID"):
                return 0, "FORGIA_WARMED=1\n"
            if mode["fast"] == "ok":
                return 0, "FORGIA_SID=fastsid0123456789abcdefgh\nFORGIA_LOGIN=admin\nFORGIA_FORM=st\nFORGIA_MS=80\n"
            return 0, "FORGIA_FALLBACK=token\n"
        if cmd.startswith("odoo shell"):
            return 0, "FORGIA_SID=shellsid0123456789abcdefg\nFORGIA_LOGIN=admin\n"
        return 0, ""
    monkeypatch.setattr(rt, "exec", fake_exec)
    connect._spares.clear()
    connect._forms.clear()

    r = c.post(f"/api/branches/{prod['id']}/connect", headers=H).json()
    assert connect._tickets[r["url"].split("t=", 1)[1]][0] == "fastsid0123456789abcdefgh"
    kind, env = seen[0]
    assert kind == "fast" and env["FORGIA_DB"] == names.db_name("apri-sql", "main") and env["FORGIA_ASSETS"] == "0"
    assert not any(k == "shell" for k, _ in seen)
    # the spare made afterwards also loads the interface files, and the form found is tried first next time
    assert seen[-1][0] == "fast" and seen[-1][1]["FORGIA_ASSETS"] == "1" and seen[-1][1]["FORGIA_FORM"] == "st"

    # refused by the instance: odoo shell for this opening only; the spare made in the background
    # never loads the whole registry with odoo shell (it would slow the instance down for nothing)
    connect._spares.clear()
    seen.clear()
    mode["fast"] = "refused"
    r = c.post(f"/api/branches/{prod['id']}/connect", headers=H).json()
    assert connect._tickets[r["url"].split("t=", 1)[1]][0] == "shellsid0123456789abcdefg"
    kinds = [k for k, _ in seen]
    assert kinds[:2] == ["fast", "shell"] and kinds.count("shell") == 1
    assert seen[-1][0] == "fast" and seen[-1][1]["FORGIA_ASSETS"] == "1"
    assert (prod["id"], "") not in connect._spares
    connect._spares.clear()


def test_open_waits_for_the_domain_certificate(c, monkeypatch):
    """A new domain: until Let's Encrypt issues its certificate Traefik serves its own, and Open says so."""
    from app import connect
    p = c.post("/api/projects", headers=H, json={"name": "apri-cert"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    rt = get_runtime()
    calls = []
    monkeypatch.setattr(rt, "exec", lambda name, cmd, env=None: calls.append(cmd) or
                        (0, "FORGIA_SID=certsid0123456789abcdefgh\nFORGIA_LOGIN=admin\nFORGIA_FORM=n\n"))
    monkeypatch.setattr(connect.settings, "cert_resolver", "le")
    asked = []
    served = {"der": b"0\x82...TRAEFIK DEFAULT CERT..."}
    monkeypatch.setattr(connect, "_served_cert", lambda host: asked.append(host) or served["der"])
    connect._spares.clear()
    r = c.post(f"/api/branches/{prod['id']}/connect", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == connect.CERT_WAIT
    assert asked == [prod["url"].split("://", 1)[1].split("/")[0].split(":")[0]] and not calls   # no session made for nothing
    served["der"] = b"0\x82...apri-cert.example..."      # the real certificate
    assert c.post(f"/api/branches/{prod['id']}/connect", headers=H).status_code == 200
    served["der"] = None                                    # Traefik not reachable: no judgement, Open goes on
    assert c.post(f"/api/branches/{prod['id']}/connect", headers=H).status_code == 200
    connect._spares.clear()


def test_restart_queues_interrupted_builds_again(c, monkeypatch):
    """Forgia restarted (an update): builds cut short are failed, the newest plain one of each branch runs again, once."""
    from types import SimpleNamespace

    from app import builder
    from app.db import SessionLocal
    from app.models import Build
    p = c.post("/api/projects", headers=H, json={"name": "riavvio"}).json()
    prod = p["branches"][0]
    wait_build(c, c.get(f"/api/branches/{prod['id']}/builds", headers=H).json()[0]["id"])
    queued = []
    monkeypatch.setattr(builder, "queue_build", lambda s, br, trigger, **kw: queued.append((br.id, trigger, kw)) or
                        SimpleNamespace(id=9000 + len(queued)))
    with SessionLocal() as s:
        a = Build(branch_id=prod["id"], trigger="push", commit="a" * 40, message="feat: uno", status="running", log="x")
        b = Build(branch_id=prod["id"], trigger="push", commit="b" * 40, message="feat: due", status="queued")
        s.add_all([a, b])
        s.commit()
        assert builder.recover_interrupted(s) and len(queued) == 1      # only the newest of the branch
        s.refresh(a); s.refresh(b)
        assert a.status == b.status == "failed" and a.log.endswith(builder.RESTART_NOTE)  # noqa: E702
        assert queued[0][0] == prod["id"] and queued[0][1] == "push" and queued[0][2]["commit"] == "b" * 40
        assert "Rimessa in coda come build 9001" in b.log
        # cut short again with the same code: not queued a second time
        c2 = Build(branch_id=prod["id"], trigger="push", commit="b" * 40, message="feat: due", status="running")
        s.add(c2)
        s.commit()
        assert builder.recover_interrupted(s) == [] and len(queued) == 1
        # special builds (restore, import, upgrade, reset) are not repeated by themselves
        d = Build(branch_id=prod["id"], trigger="restore", message="ripristino", status="running")
        s.add(d)
        s.commit()
        assert builder.recover_interrupted(s) == [] and len(queued) == 1
        s.refresh(d)
        assert d.status == "failed"


def test_registration(c):
    """Optional registration: off without FORGIA_REGISTER_URL, nothing sent without consent,
    later / never, sent payload limited to the form, withdrawal sends a deletion request."""
    from app import register
    from app.config import settings
    register.SENT.clear()
    orig = settings.register_url
    try:
        settings.register_url = ""
        r = c.get("/api/system/register", headers=H).json()
        assert r["available"] is False and r["ask"] is False
        assert c.post("/api/system/register", headers=H, json={"email": "a@b.it", "consent": True}).status_code == 400

        settings.register_url = "https://formspree.io/f/test"
        r = c.get("/api/system/register", headers=H).json()
        assert r["available"] is True and r["ask"] is True and r["status"] == ""
        # no consent, bad email: nothing leaves
        assert c.post("/api/system/register", headers=H, json={"email": "a@b.it"}).status_code == 400
        assert c.post("/api/system/register", headers=H, json={"email": "nope", "consent": True}).status_code == 422
        assert register.SENT == []

        r = c.post("/api/system/register/skip", headers=H, json={"answer": "later"}).json()
        assert r["status"] == "later" and r["ask"] is False and r["ask_after"]
        r = c.post("/api/system/register/skip", headers=H, json={"answer": "never"}).json()
        assert r["status"] == "never" and r["ask"] is False
        assert register.SENT == []

        r = c.post("/api/system/register", headers=H, json={
            "email": " ops@example.com ", "name": "Mario  Rossi", "company": "ACME", "lang": "en", "consent": True})
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["status"] == "done" and out["email"] == "ops@example.com" and out["name"] == "Mario Rossi"
        sent = register.SENT[-1]
        assert set(sent) == {"email", "name", "company", "language", "consent", "consent_at", "request", "source", "_subject"}
        assert sent["request"] == "register" and sent["language"] == "en"
        assert c.post("/api/system/register/skip", headers=H, json={"answer": "later"}).status_code == 400

        r = c.delete("/api/system/register", headers=H).json()
        assert r["status"] == "withdrawn" and r["email"] == "" and r["ask"] is False
        assert register.SENT[-1]["request"] == "delete" and register.SENT[-1]["email"] == "ops@example.com"
        assert c.delete("/api/system/register", headers=H).status_code == 400
    finally:
        settings.register_url = orig


def test_version_and_release_notes(c):
    """The number in the API, in the console's release notes and in the four changelogs is the same."""
    import re
    from pathlib import Path

    from app.version import VERSION
    assert c.get("/openapi.json").json()["info"]["version"] == VERSION
    assert c.get("/api/auth/me", headers=H).json()["version"] == VERSION
    assert "version" not in c.get("/api/health").json()
    root = Path(__file__).resolve().parent.parent
    web = (root / "web/index.html").read_text(encoding="utf-8")
    assert re.search(r"const NEWS=\[\{v:'([^']+)'", web).group(1) == VERSION.split("+")[0]
    for name in ("CHANGELOG.md", "CHANGELOG.it.md", "CHANGELOG.es.md", "CHANGELOG.fr.md"):
        log = (root / name).read_text(encoding="utf-8")
        assert re.search(r"^## (\S+) - ", log, re.M).group(1) == VERSION.split("+")[0], name


def test_save_while_the_database_is_busy(c, monkeypatch):
    """Turning the backups off while something else reads the database: the save waits for it; if the wait
    is not enough it says so, and the refused save leaves no lock behind (it used to block every request)."""
    import sqlite3
    import threading

    from app import db
    p = c.post("/api/projects", headers=H, json={"name": "busy-db", "odoo_version": "19.0"}).json()
    wait_build(c, c.get(f"/api/branches/{p['branches'][0]['id']}/builds", headers=H).json()[0]["id"])
    url, body = f"/api/projects/{p['id']}", {"backup_frequency": "off", "backup_keep_days": 3, "offsite": []}

    def reader():
        x = sqlite3.connect(f"{TMP}/forgia.db", isolation_level=None, check_same_thread=False)
        x.execute("begin")
        x.execute("select count(*) from projects").fetchall()
        return x

    x = reader()     # longer than SQLite's own 5 seconds
    timer = threading.Timer(6, x.close)
    timer.start()
    r = c.patch(url, headers=H, json=body)
    timer.join()
    assert r.status_code == 200 and r.json()["backup_frequency"] == "off", r.text
    assert c.get(url, headers=H).json()["backup_frequency"] == "off"

    monkeypatch.setitem(db._args, "timeout", 0.2)
    from sqlalchemy import create_engine, event
    short = create_engine(db.settings.database_url, connect_args=db._args)
    event.listen(short, "checkin", db._no_open_transaction)
    old = db.engine
    db.SessionLocal.configure(bind=short)
    try:
        x = reader()
        r = c.patch(url, headers=H, json={"backup_frequency": "daily"})
        assert r.status_code == 503 and "occupato" in r.json()["detail"], r.text
        x.close()
        for _ in range(3):
            r = c.get(url, headers=H)
            assert r.status_code == 200 and r.json()["backup_frequency"] == "off", r.text
        assert c.patch(url, headers=H, json={"backup_frequency": "daily"}).json()["backup_frequency"] == "daily"
    finally:
        db.SessionLocal.configure(bind=old)
        short.dispose()


def test_project_list_does_not_read_the_logs(c):
    """The console asks for the projects every few seconds: the logs of the old builds stay on disk."""
    from sqlalchemy import event

    from app.db import engine
    seen = []
    event.listen(engine, "before_cursor_execute", lambda *a: seen.append(a[2]))
    assert c.get("/api/projects", headers=H).status_code == 200
    q = [x for x in seen if "FROM builds" in x]
    assert q and not any("builds.log" in x for x in q)
