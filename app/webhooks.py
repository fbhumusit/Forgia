# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""GitHub webhook: every push builds the matching branch (Odoo.sh-style)."""
import hashlib
import hmac
import json

from fastapi import APIRouter, Header, HTTPException, Request
from sqlalchemy import func, select

from . import builder
from .db import SessionLocal
from .models import Branch, Build, Project, utcnow

router = APIRouter(prefix="/api/webhooks")


def _signed(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature or not signature.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature[7:])


@router.post("/github")
async def github(request: Request, x_hub_signature_256: str | None = Header(None),
                 x_github_event: str = Header("push")):
    body = await request.body()
    try:
        payload = json.loads(body)
        repo = payload["repository"]["full_name"]
    except (ValueError, KeyError) as e:
        raise HTTPException(400, "invalid payload") from e

    results, skipped = [], []
    with SessionLocal() as s:
        projects = s.scalars(select(Project).where(func.lower(Project.repo) == repo.lower())).all()
        projects = [p for p in projects if _signed(p.webhook_secret, body, x_hub_signature_256)]
        if not projects:
            raise HTTPException(403, "invalid signature or unknown repository")
        for p in projects:  # for the webhook check in the project settings
            p.webhook_last_at, p.webhook_last_event = utcnow(), x_github_event[:40]
        s.commit()
        if x_github_event == "ping":
            return {"ok": True, "projects": [p.name for p in projects]}
        if x_github_event != "push" or not payload.get("ref", "").startswith("refs/heads/"):
            return {"ok": True, "ignored": x_github_event}
        if payload.get("deleted"):
            return {"ok": True, "ignored": "branch eliminato"}

        name = payload["ref"].removeprefix("refs/heads/")
        sha = payload.get("after")
        head = payload.get("head_commit") or {}
        for p in projects:
            b = next((x for x in p.branches if x.name == name), None)
            if b is None:
                if not p.auto_branches:
                    continue
                b = Branch(project_id=p.id, name=name, stage="dev")
                s.add(b)
                s.commit()
            if b.auto_build is False:  # build automatica spenta per questo branch
                skipped.append({"project": p.name, "branch": name, "reason": "build automatica disattivata"})
                continue
            # skip if this exact commit was already queued (e.g. by /merge)
            if sha and s.scalar(select(Build.id).where(Build.branch_id == b.id, Build.commit == sha)):
                continue
            bd = builder.queue_build(s, b, "push", commit=sha,
                                     message=(head.get("message") or "").split("\n")[0],
                                     author=(head.get("author") or {}).get("name", ""))
            results.append({"project": p.name, "branch": name, "build_id": bd.id})
    return {"ok": True, "builds": results, "skipped": skipped}
