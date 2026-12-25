# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""GitHub beyond git, like Odoo.sh: the result of every build on its commit (commit statuses) and the
check of the repository's webhook.

Both use the project's GitHub token. Commit statuses need "Commit statuses: write"; the webhook check
needs "Webhooks: read" (and "write" to fix it). Without them Forgia says so and goes on: a status that
cannot be written never makes a build fail."""
import logging
from collections.abc import Callable

from .config import settings
from .notify import console_url

log = logging.getLogger("forgia")
API = "https://api.github.com"
CALLS: list[tuple] = []                       # fake runtime: what would have been sent
FAKE: dict[str, tuple[int, object]] = {}      # fake runtime: "METHOD path" -> (status, json)
STATES = {"running": "pending", "success": "success", "warning": "success", "failed": "failure",
          "cancelled": "error"}
DESCR = {"pending": ("Build in corso", "Build running", "Build en curso", "Build en cours"),
         "success": ("Build riuscita", "Build succeeded", "Build correcta", "Build réussi"),
         "warning": ("Build riuscita con avvisi", "Build succeeded with warnings", "Build correcta con avisos",
                     "Build réussi avec des avertissements"),
         "failed": ("Build fallita", "Build failed", "Build fallida", "Build échoué"),
         "cancelled": ("Build interrotta", "Build stopped", "Build interrumpida", "Build interrompu")}
LANGS = ("it", "en", "es", "fr")


def webhook_url() -> str:
    return console_url() + "/api/webhooks/github"


def build_link(project_id: int, branch_id: int, build_id: int) -> str:
    return f"{console_url()}/#/p/{project_id}/b/{branch_id}/build/{build_id}"


def _lang() -> int:
    """Statuses are written in the language chosen for the notifications (System > Notifications)."""
    try:
        from .db import SessionLocal
        from .models import NotifySettings
        with SessionLocal() as s:
            row = s.get(NotifySettings, 1)
            lang = getattr(row, "lang", None) or "it"
    except Exception:  # noqa: BLE001
        lang = "it"
    return LANGS.index(lang) if lang in LANGS else 0


async def call(token: str, method: str, path: str, json: dict | None = None) -> tuple[int, object]:
    if settings.runtime == "fake":
        CALLS.append((method, path, json))
        return FAKE.get(f"{method} {path}", (201 if method == "POST" else 200, {}))
    import httpx
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.request(method, API + path, json=json,
                            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                     "X-GitHub-Api-Version": "2022-11-28"})
    try:
        data = r.json() if r.content else {}
    except ValueError:
        data = {}
    return r.status_code, data


def wants_status(p) -> bool:
    return bool(p.repo and p.git_token and (getattr(p, "commit_status", True) is not False))


async def commit_status(p, b, sha: str, build_id: int, status: str, out: Callable[[str], None]) -> bool:
    """Write the build's result on its commit; False (and a line in the log) if GitHub refused it."""
    if not wants_status(p) or not sha:
        return False
    state = STATES.get(status, "error")
    li = _lang()
    body = {"state": state, "context": f"forgia/{b.name}"[:100],
            "description": DESCR.get(status, DESCR["failed"])[li],
            "target_url": build_link(p.id, b.id, build_id)}
    try:
        code, _ = await call(p.git_token, "POST", f"/repos/{p.repo}/statuses/{sha}", body)
    except Exception as e:  # noqa: BLE001 - never fatal
        out(f"GitHub: build result not written on the commit ({e})")
        return False
    if code != 201:
        out(f"GitHub: build result not written on the commit (response {code}): the token must have the "
            "'Commit statuses: write' permission (you can remove it in the project settings)")
        return False
    return True


# ---------- webhook check ----------
def _expected_ssl() -> str:
    return "1" if settings.cert_resolver == "self" else "0"


def _hook_out(h: dict) -> dict:
    cfg = h.get("config") or {}
    last = h.get("last_response") or {}
    url = cfg.get("url") or ""
    problems = []
    if url.rstrip("/") != webhook_url():
        problems.append("url")
    if not cfg.get("secret"):
        problems.append("secret")
    if not h.get("active", False):
        problems.append("inactive")
    ev = h.get("events") or []
    if "push" not in ev and "*" not in ev:
        problems.append("events")
    if (cfg.get("content_type") or "form") != "json":
        problems.append("content_type")
    if str(cfg.get("insecure_ssl", "0")) != _expected_ssl():
        problems.append("ssl")
    if last.get("code") and not (200 <= int(last["code"]) < 300):
        problems.append("delivery")
    return {"id": h.get("id"), "url": url, "active": bool(h.get("active")), "events": ev,
            "insecure_ssl": str(cfg.get("insecure_ssl", "0")), "content_type": cfg.get("content_type") or "",
            "has_secret": bool(cfg.get("secret")), "last_code": last.get("code"),
            "last_status": last.get("status") or "", "last_message": (last.get("message") or "")[:300],
            "problems": problems}


def _ours(h: dict) -> bool:
    return "/api/webhooks/github" in ((h.get("config") or {}).get("url") or "")


async def check(p) -> dict:
    out = {"expected_url": webhook_url(), "expected_ssl": _expected_ssl(),
           "last_event_at": getattr(p, "webhook_last_at", None), "last_event": getattr(p, "webhook_last_event", "") or "",
           "access": "ok", "status": 0, "hooks": [], "verdict": "ok"}
    if not p.repo:
        out.update(access="no_repo", verdict="no_repo")
        return out
    if not p.git_token:
        out.update(access="no_token", verdict="no_token")
        return out
    code, data = await call(p.git_token, "GET", f"/repos/{p.repo}/hooks?per_page=100")
    if code != 200 or not isinstance(data, list):
        out.update(access="denied", status=code, verdict="denied")
        return out
    hooks = [_hook_out(h) for h in data if _ours(h)]
    hooks.sort(key=lambda h: (len(h["problems"]), h["url"] != webhook_url()))
    out["hooks"] = hooks
    out["verdict"] = "missing" if not hooks else ("ok" if not hooks[0]["problems"] else "problems")
    return out


async def ping(p, hook_id: int) -> int:
    code, _ = await call(p.git_token, "POST", f"/repos/{p.repo}/hooks/{int(hook_id)}/pings")
    return code


async def fix(p, hook_id: int | None) -> tuple[int, object]:
    """Point the webhook at this Forgia (or create it), with the project's secret: GitHub replaces the
    whole config, so the secret is always sent."""
    config = {"url": webhook_url(), "content_type": "json", "secret": p.webhook_secret,
              "insecure_ssl": _expected_ssl()}
    if hook_id:
        return await call(p.git_token, "PATCH", f"/repos/{p.repo}/hooks/{int(hook_id)}",
                          {"active": True, "events": ["push"], "config": config})
    return await call(p.git_token, "POST", f"/repos/{p.repo}/hooks",
                      {"name": "web", "active": True, "events": ["push"], "config": config})


# ---------- repository created together with the project ----------
class RepoError(Exception):
    """A message for the console (Italian, translated there) and the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


TOKEN_HELP = ("il token non può creare repository: serve un token classico con il permesso 'repo' "
              "oppure un token fine-grained con 'Administration: write' sul proprietario")


async def create_repo(token: str, repo: str, private: bool, branch: str, description: str = "") -> dict:
    """Create owner/name on GitHub with a first commit (README and Python .gitignore), so that the first
    build has something to clone, and make `branch` its default branch. The owner is the token's user
    or one of its organizations. Raises RepoError; returns {"url", "default_branch", "private"}."""
    owner, name = repo.split("/", 1)
    code, me = await call(token, "GET", "/user")
    if code != 200 or not isinstance(me, dict) or not me.get("login"):
        raise RepoError(400, "token GitHub non valido o scaduto")
    body = {"name": name, "private": bool(private), "auto_init": True, "gitignore_template": "Python",
            "description": (description or "Odoo")[:300]}
    path = "/user/repos" if owner.lower() == str(me["login"]).lower() else f"/orgs/{owner}/repos"
    code, data = await call(token, "POST", path, body)
    if code == 422:
        raise RepoError(409, "su GitHub esiste già un repository con questo nome")
    if code in (401, 403, 404):
        if path.startswith("/orgs/") and code == 404:
            raise RepoError(400, "organizzazione GitHub non trovata, o il token non può crearvi repository")
        raise RepoError(400, TOKEN_HELP)
    if code != 201 or not isinstance(data, dict):
        raise RepoError(502, f"creazione del repository su GitHub non riuscita (risposta {code})")
    default = data.get("default_branch") or "main"
    full = data.get("full_name") or repo
    if branch and branch != default:
        c1, ref = await call(token, "GET", f"/repos/{full}/git/ref/heads/{default}")
        sha = ((ref or {}).get("object") or {}).get("sha") if isinstance(ref, dict) else None
        ok = False
        if c1 == 200 and sha:
            c2, _ = await call(token, "POST", f"/repos/{full}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})
            if c2 in (201, 422):   # 422: it is already there
                c3, _ = await call(token, "PATCH", f"/repos/{full}", {"default_branch": branch})
                ok = c3 == 200
        if not ok:
            raise RepoError(502, f"repository creato, ma il branch {branch} non è stato creato: crealo su GitHub e riprova")
        default = branch
    return {"url": data.get("html_url") or f"https://github.com/{full}", "default_branch": default,
            "private": bool(data.get("private", private))}
