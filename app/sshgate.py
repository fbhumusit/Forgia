# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""SSH for collaborators, like Odoo.sh: everyone enters a branch's container with their own key and the
permissions of their role, with the Odoo commands ready.

    ssh -p 2222 <container>@<server>          a shell in the branch's container (user odoo)
    ssh -p 2222 <container>@<server> CMD      one command, its output and exit code (scripts, pipes)
    ssh -p 2222 forgia@<server>               the branches this key may enter, with their SSH user

How it works:

* every console user adds their public keys in "Your account" (or imports them from their GitHub
  account). A key belongs to one user only: the key says who is connecting, the SSH user name says
  which branch (its container name, shown in the Shell tab);
* forgia-api listens on FORGIA_SSH_LISTEN inside its container (2222), published by the compose files
  on FORGIA_SSH_PORT of the server. Keys only: no passwords, no port forwarding, no SFTP;
* the rules are those of the console's Shell: Admin of Forgia or of the project everywhere, Tester on
  development and staging, Developer on development. A project the user does not collaborate on looks
  like it does not exist. Every 30 seconds an open session checks user and role again: whoever loses
  access is disconnected within half a minute;
* the session is `docker exec` into the branch's container, with a terminal when the client asks for one;
  before the shell Forgia writes the ready commands (odoo-shell, odoo-update, odoo-install, odoo-restart,
  odoo-test, odoo-log, odoo-help) for that branch's database and addons, and psql works out of the box;
* every session (and every single command sent without a shell) goes in the activity log.

Messages follow the client's LANG (it, en, es, fr; Italian otherwise), sent by most SSH clients."""
import base64
import binascii
import hashlib
import logging
import re
import shlex
import socket
import struct
import threading
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import names
from .auth import Actor, audit, project_role, require_token, stage_allowed
from .config import settings
from .db import SessionLocal, get_session
from .models import Branch, Project, SshKey, User, utcnow
from .runtime import get_runtime

log = logging.getLogger("forgia.ssh")
router = APIRouter(prefix="/api")

KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")
MAX_KEYS = 20                 # per user
MIN_RSA_BITS = 2048
RECHECK_S = 30                # an open session checks user and role again this often
MAX_SESSIONS = 40             # on the whole server
MAX_USER_SESSIONS = 8
LIST_USER = "forgia"          # ssh forgia@server: the branches this key may enter

STAGES = {"prod": ("produzione", "production", "producción", "production"),
          "staging": ("staging", "staging", "staging", "staging"),
          "dev": ("sviluppo", "development", "desarrollo", "développement")}

# ---------- messages (it, en, es, fr) ----------
M = {
    "unknown": ("Branch non trovato o non accessibile con questa chiave: {t}",
                "Branch not found or not reachable with this key: {t}",
                "Branch no encontrado o no accesible con esta clave: {t}",
                "Branche introuvable ou inaccessible avec cette clé : {t}"),
    "role": ("Il tuo ruolo ({r}) non permette l'accesso SSH ai branch di {s}.",
             "Your role ({r}) does not allow SSH access to {s} branches.",
             "Tu rol ({r}) no permite el acceso SSH a los branches de {s}.",
             "Votre rôle ({r}) ne permet pas l'accès SSH aux branches de {s}."),
    "down": ("L'istanza Odoo di {t} non è in esecuzione: avviala o ricostruiscila dalla console.",
             "The Odoo instance of {t} is not running: start or rebuild it from the console.",
             "La instancia Odoo de {t} no está en ejecución: iníciala o reconstrúyela desde la consola.",
             "L'instance Odoo de {t} n'est pas en marche : démarrez-la ou reconstruisez-la depuis la console."),
    "revoked": ("Accesso revocato: sessione chiusa da Forgia.",
                "Access revoked: session closed by Forgia.",
                "Acceso revocado: sesión cerrada por Forgia.",
                "Accès révoqué : session fermée par Forgia."),
    "busy": ("Troppe sessioni SSH aperte: chiudine qualcuna e riprova.",
             "Too many open SSH sessions: close some and try again.",
             "Demasiadas sesiones SSH abiertas: cierra alguna e inténtalo de nuevo.",
             "Trop de sessions SSH ouvertes : fermez-en et réessayez."),
    "list": ("Branch raggiungibili via SSH da {u}:", "Branches {u} can reach over SSH:",
             "Branches accesibles por SSH para {u}:", "Branches accessibles en SSH pour {u} :"),
    "none": ("Nessun branch raggiungibile via SSH con il tuo ruolo.", "No branch reachable over SSH with your role.",
             "Ningún branch accesible por SSH con tu rol.", "Aucune branche accessible en SSH avec votre rôle."),
    "use": ("Entra in un branch con: ssh -p {p} <utente SSH>@<questo server>",
            "Enter a branch with: ssh -p {p} <SSH user>@<this server>",
            "Entra en un branch con: ssh -p {p} <usuario SSH>@<este servidor>",
            "Entrez dans une branche avec : ssh -p {p} <utilisateur SSH>@<ce serveur>"),
    "banner": ("Forgia · {pb} ({s}) · {u}, ruolo {r}", "Forgia · {pb} ({s}) · {u}, role {r}",
               "Forgia · {pb} ({s}) · {u}, rol {r}", "Forgia · {pb} ({s}) · {u}, rôle {r}"),
    "ready": ("Comandi pronti: odoo-shell, odoo-update, odoo-install, odoo-restart, odoo-test, odoo-log, psql. Dettagli: odoo-help",
              "Ready commands: odoo-shell, odoo-update, odoo-install, odoo-restart, odoo-test, odoo-log, psql. Details: odoo-help",
              "Comandos listos: odoo-shell, odoo-update, odoo-install, odoo-restart, odoo-test, odoo-log, psql. Detalles: odoo-help",
              "Commandes prêtes : odoo-shell, odoo-update, odoo-install, odoo-restart, odoo-test, odoo-log, psql. Détails : odoo-help"),
    "help": ("""Comandi pronti di Forgia per questo branch:
  odoo-shell                 shell Python di Odoo sul database del branch (env già pronto)
  odoo-update MODULI         aggiorna i moduli (separati da virgole), poi odoo-restart
  odoo-install MODULI        installa i moduli, poi odoo-restart
  odoo-restart               riavvia il servizio Odoo del branch (pochi secondi)
  odoo-test MODULI [TAG]     esegue i test dei moduli (solo branch di sviluppo)
  odoo-log [RIGHE]           ultime righe del log del server (da fuori: ssh ... odoo-log 500)
  psql                       database del branch""",
             """Forgia's ready commands for this branch:
  odoo-shell                 Odoo's Python shell on the branch's database (env ready)
  odoo-update MODULES        updates the modules (comma separated), then odoo-restart
  odoo-install MODULES       installs the modules, then odoo-restart
  odoo-restart               restarts the branch's Odoo service (a few seconds)
  odoo-test MODULES [TAGS]   runs the modules' tests (development branches only)
  odoo-log [LINES]           last lines of the server log (from outside: ssh ... odoo-log 500)
  psql                       the branch's database""",
             """Comandos listos de Forgia para este branch:
  odoo-shell                 shell Python de Odoo sobre la base de datos del branch (env listo)
  odoo-update MÓDULOS        actualiza los módulos (separados por comas), luego odoo-restart
  odoo-install MÓDULOS       instala los módulos, luego odoo-restart
  odoo-restart               reinicia el servicio Odoo del branch (unos segundos)
  odoo-test MÓDULOS [TAGS]   ejecuta los tests de los módulos (solo branches de desarrollo)
  odoo-log [LÍNEAS]          últimas líneas del log del servidor (desde fuera: ssh ... odoo-log 500)
  psql                       base de datos del branch""",
             """Commandes prêtes de Forgia pour cette branche :
  odoo-shell                 shell Python d'Odoo sur la base de la branche (env prêt)
  odoo-update MODULES        met à jour les modules (séparés par des virgules), puis odoo-restart
  odoo-install MODULES       installe les modules, puis odoo-restart
  odoo-restart               redémarre le service Odoo de la branche (quelques secondes)
  odoo-test MODULES [TAGS]   lance les tests des modules (branches de développement uniquement)
  odoo-log [LIGNES]          dernières lignes du log du serveur (depuis l'extérieur : ssh ... odoo-log 500)
  psql                       base de données de la branche"""),
    "usage": ("Uso: {c} MODULO[,MODULO...]", "Usage: {c} MODULE[,MODULE...]",
              "Uso: {c} MÓDULO[,MÓDULO...]", "Usage : {c} MODULE[,MODULE...]"),
    "restart": ("Fatto. Per usare il codice aggiornato: odoo-restart", "Done. To use the updated code: odoo-restart",
                "Hecho. Para usar el código actualizado: odoo-restart", "Terminé. Pour utiliser le code à jour : odoo-restart"),
    "restarting": ("Riavvio di Odoo in corso: il sito torna in pochi secondi.",
                   "Odoo is restarting: the site is back in a few seconds.",
                   "Odoo se está reiniciando: el sitio vuelve en unos segundos.",
                   "Odoo redémarre : le site revient dans quelques secondes."),
    "notest": ("I test girano solo sui branch di sviluppo: scrivono dati nel database.",
               "Tests run on development branches only: they write data in the database.",
               "Los tests solo se ejecutan en branches de desarrollo: escriben datos en la base de datos.",
               "Les tests ne tournent que sur les branches de développement : ils écrivent dans la base."),
    "logs_out": ("Il log del server si legge da fuori: ssh -p {p} {t}@<server> odoo-log 500, oppure nella scheda Log server della console.",
                 "Read the server log from outside: ssh -p {p} {t}@<server> odoo-log 500, or in the console's Server log tab.",
                 "El log del servidor se lee desde fuera: ssh -p {p} {t}@<servidor> odoo-log 500, o en la pestaña Log del servidor de la consola.",
                 "Le log du serveur se lit depuis l'extérieur : ssh -p {p} {t}@<serveur> odoo-log 500, ou dans l'onglet Log du serveur de la console."),
}
LANGS = ("it", "en", "es", "fr")


def msg(lang: str, key: str, **kw) -> str:
    return M[key][LANGS.index(lang) if lang in LANGS else 0].format(**kw)


def lang_of(env: dict) -> str:
    for k in ("FORGIA_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        v = (env.get(k) or "").lower()[:2]
        if v in LANGS:
            return v
    return "it"


# ---------- public keys ----------
class KeyError_(ValueError):
    pass


def fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def parse_key(text: str) -> tuple[str, bytes, str]:
    """(type, blob, comment) of one OpenSSH public key line; raises KeyError_ with an Italian message."""
    line = " ".join((text or "").strip().split())
    if not line:
        raise KeyError_("incolla la chiave pubblica")
    if "PRIVATE KEY" in line:
        raise KeyError_("questa è una chiave privata: incolla quella pubblica (il file .pub)")
    parts = line.split(" ", 2)
    if len(parts) < 2:
        raise KeyError_("chiave pubblica non valida")
    kt, data, comment = parts[0], parts[1], (parts[2] if len(parts) > 2 else "")
    if kt.startswith("sk-"):
        raise KeyError_("le chiavi su chiavetta di sicurezza (sk-) non sono supportate: usa una chiave ed25519")
    if kt not in KEY_TYPES:
        raise KeyError_("tipo di chiave non supportato: usa ed25519, ecdsa o rsa")
    try:
        blob = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise KeyError_("chiave pubblica non valida") from None
    import paramiko
    try:
        k = paramiko.PKey.from_type_string(kt, blob)
    except Exception:  # noqa: BLE001
        raise KeyError_("chiave pubblica non valida") from None
    if kt == "ssh-rsa" and k.get_bits() < MIN_RSA_BITS:
        raise KeyError_(f"chiave RSA troppo corta: servono almeno {MIN_RSA_BITS} bit")
    return kt, blob, comment.strip()[:80]


def key_out(k: SshKey) -> dict:
    return {"id": k.id, "name": k.name, "type": k.key_type, "fingerprint": k.fingerprint,
            "created_at": k.created_at, "last_used": k.last_used}


def add_key(s: Session, user: User, text: str, name: str = "") -> SshKey:
    kt, blob, comment = parse_key(text)
    fp = fingerprint(blob)
    other = s.scalar(select(SshKey).where(SshKey.fingerprint == fp))
    if other is not None:
        raise KeyError_("questa chiave è già registrata" if other.user_id == user.id
                        else "questa chiave è già registrata da un altro utente")
    n = len(s.scalars(select(SshKey.id).where(SshKey.user_id == user.id)).all())
    if n >= MAX_KEYS:
        raise KeyError_(f"al massimo {MAX_KEYS} chiavi per utente")
    k = SshKey(user_id=user.id, name=(name.strip() or comment or kt)[:80], key_type=kt,
               key_data=base64.b64encode(blob).decode(), fingerprint=fp)
    s.add(k)
    s.flush()
    return k


# ---------- the server's own key ----------
_host_key = None


def host_key():
    """Forgia's SSH host key (ed25519), made once in data_dir/ssh and kept: clients remember it."""
    global _host_key
    if _host_key is None:
        import paramiko
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        path = Path(settings.data_dir) / "ssh" / "host_ed25519_key"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            pem = Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(pem)
            tmp.chmod(0o600)
            tmp.replace(path)
        _host_key = paramiko.Ed25519Key.from_private_key_file(str(path))
    return _host_key


# ---------- console API ----------
class KeyIn(BaseModel):
    key: str = Field(..., max_length=16000)
    name: str = Field("", max_length=80)


def _me(actor: Actor, s: Session) -> User:
    u = s.get(User, actor.user_id) if actor.user_id else None
    if u is None:
        raise HTTPException(409, "il token di emergenza non ha un account: le chiavi SSH sono personali")
    return u


@router.get("/ssh")
def ssh_info(actor: Actor = Depends(require_token)):
    """What the console needs to show the command: whether SSH is on, its public port, the host key."""
    on = settings.ssh_listen > 0
    return {"enabled": on, "port": settings.ssh_port,
            "host_key": fingerprint(host_key().asbytes()) if on else "", "list_user": LIST_USER}


@router.get("/auth/ssh-keys")
def list_keys(actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    u = _me(actor, s)
    return [key_out(k) for k in s.scalars(select(SshKey).where(SshKey.user_id == u.id).order_by(SshKey.id))]


@router.post("/auth/ssh-keys", status_code=201)
def create_key(data: KeyIn, actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    u = _me(actor, s)
    try:
        k = add_key(s, u, data.key, data.name)
    except KeyError_ as e:
        raise HTTPException(400, str(e)) from None
    s.commit()
    audit(actor, "ssh.key_add", u.username, f"{k.name} {k.fingerprint}")
    return key_out(k)


@router.delete("/auth/ssh-keys/{kid}", status_code=204)
def delete_key(kid: int, actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    u = _me(actor, s)
    k = s.get(SshKey, kid)
    if k is None or k.user_id != u.id:
        raise HTTPException(404, "chiave non trovata")
    s.delete(k)
    s.commit()
    audit(actor, "ssh.key_delete", u.username, f"{k.name} {k.fingerprint}")


def github_keys(login: str) -> str:
    import httpx
    r = httpx.get(f"https://github.com/{login}.keys", timeout=15, follow_redirects=True)
    r.raise_for_status()
    return r.text


@router.post("/auth/ssh-keys/github")
def import_github(actor: Actor = Depends(require_token), s: Session = Depends(get_session)):
    """The public keys of the GitHub account linked to the user (github.com/<login>.keys), like Odoo.sh."""
    u = _me(actor, s)
    if not u.github_login:
        raise HTTPException(409, "il tuo utente non è collegato a un account GitHub")
    try:
        text = github_keys(u.github_login)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"GitHub non raggiungibile: {str(e)[:150]}") from None
    added, skipped = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            k = add_key(s, u, line, f"GitHub {u.github_login}")
            added.append(k)
        except KeyError_:
            skipped += 1
    s.commit()
    for k in added:
        audit(actor, "ssh.key_add", u.username, f"{k.name} {k.fingerprint}")
    return {"added": len(added), "skipped": skipped, "keys": [key_out(k) for k in added]}


# ---------- who may enter what ----------
def _user(uid: int) -> User | None:
    with SessionLocal() as s:
        u = s.get(User, uid)
        if u is None or not u.active:
            return None
        s.expunge(u)
        return u


def _actor(u: User, ip: str = "") -> Actor:
    return Actor(u.username, u.role, u.id, ip)


def _branch_by_container(target: str) -> tuple[int, str, str, str] | None:
    """(branch id, project, branch, stage) whose container is `target`."""
    if not target or not target.startswith("forgia-"):
        return None
    with SessionLocal() as s:
        for b, p in s.execute(select(Branch, Project).join(Project, Project.id == Branch.project_id)):
            if names.container(p.name, b.name) == target:
                return b.id, p.name, b.name, b.stage
    return None


def access(uid: int, target: str) -> tuple[str, dict]:
    """("ok", info) or (error key, format args): the console's Shell rules for this user and container."""
    u = _user(uid)
    found = _branch_by_container(target)
    if u is None or found is None:
        return "unknown", {"t": target}
    bid, pname, bname, stage = found
    with SessionLocal() as s:
        pid = s.get(Branch, bid).project_id
    role = project_role(_actor(u), pid)
    if role is None:
        return "unknown", {"t": target}
    if not stage_allowed(role, stage):
        return "role", {"r": role, "stage": stage}
    return "ok", {"bid": bid, "project": pname, "branch": bname, "stage": stage, "role": role, "user": u}


def reachable(uid: int) -> list[tuple[str, str, str, str]]:
    """(container, project, branch, stage) of every branch the user may enter."""
    u = _user(uid)
    if u is None:
        return []
    out = []
    with SessionLocal() as s:
        rows = s.execute(select(Branch, Project).join(Project, Project.id == Branch.project_id)
                         .order_by(Project.name, Branch.stage, Branch.name)).all()
        for b, p in rows:
            if stage_allowed(project_role(_actor(u), p.id), b.stage):
                out.append((names.container(p.name, b.name), p.name, b.name, b.stage))
    return out


# ---------- the commands ready in the container ----------
def rc_script(p: Project, b: Branch, lang: str, target: str, who: tuple[str, str] | None = None) -> str:
    """The ready commands as bash functions; with who=(user, role), an interactive shell's banner too."""
    from . import odoo
    args = " ".join(shlex.quote(a) for a in odoo.base_args(p, b))
    q = lambda key, **kw: shlex.quote(msg(lang, key, **kw))  # noqa: E731
    lines = [
        "FORGIA_ARGS=(" + args + ")",
        "_forgia_mods() { [ -n \"$1\" ] && return 0; printf " + q("usage", c="%s") + "'\\n' \"${FUNCNAME[1]}\" >&2; return 2; }",
        "odoo-help() { echo " + q("help") + "; }",
        "odoo-shell() { odoo shell \"${FORGIA_ARGS[@]}\" --no-http \"$@\"; }",
        "odoo-update() { _forgia_mods \"$1\" || return; local m=\"$1\"; shift; "
        "odoo \"${FORGIA_ARGS[@]}\" -u \"$m\" --stop-after-init --no-http \"$@\" && echo " + q("restart") + "; }",
        "odoo-install() { _forgia_mods \"$1\" || return; local m=\"$1\"; shift; "
        "odoo \"${FORGIA_ARGS[@]}\" -i \"$m\" --stop-after-init --no-http \"$@\" && echo " + q("restart") + "; }",
        "odoo-restart() { kill -HUP 1 && echo " + q("restarting") + "; }",
    ]
    if b.stage == "dev":
        lines.append("odoo-test() { _forgia_mods \"$1\" || return; local m=\"$1\" t=\"$2\"; "
                     "[ -n \"$t\" ] || { t=$(printf '/%s,' ${m//,/ }); t=${t%,}; }; "
                     "odoo \"${FORGIA_ARGS[@]}\" -u \"$m\" --test-enable --test-tags \"$t\" --stop-after-init --no-http; }")
    else:
        lines.append("odoo-test() { echo " + q("notest") + " >&2; return 1; }")
    lines.append("odoo-log() { echo " + q("logs_out", p=settings.ssh_port, t=target) + "; }")
    if who:
        st = STAGES.get(b.stage, (b.stage,) * 4)[LANGS.index(lang)]
        lines = ['rm -f "${BASH_SOURCE[0]}"', "[ -f ~/.bashrc ] && . ~/.bashrc"] + lines + [
            "PS1=" + shlex.quote(f"\\u@{p.name}/{b.name}:\\w\\$ "),
            "echo " + q("banner", pb=f"{p.name}/{b.name}", s=st, u=who[0], r=who[1]),
            "echo " + q("ready"),
        ]
    return "\n".join(lines) + "\n"


def shell_argv(rc: str) -> list[str]:
    return ["bash", "-c", "f=$(mktemp) && cat > \"$f\" <<'FORGIA_RC'\n" + rc + "FORGIA_RC\nexec bash --rcfile \"$f\" -i"]


def exec_argv(rc: str, command: str) -> list[str]:
    return ["bash", "-c", rc + command]


# ---------- the SSH server ----------
_sessions: dict[int, int] = {}   # user id -> open sessions
_lock = threading.Lock()


def _take(uid: int) -> bool:
    with _lock:
        if sum(_sessions.values()) >= MAX_SESSIONS or _sessions.get(uid, 0) >= MAX_USER_SESSIONS:
            return False
        _sessions[uid] = _sessions.get(uid, 0) + 1
        return True


def _give(uid: int) -> None:
    with _lock:
        _sessions[uid] = max(0, _sessions.get(uid, 0) - 1)


def _server_iface():
    import paramiko

    class Iface(paramiko.ServerInterface):
        def __init__(self) -> None:
            self.uid: int | None = None
            self.fp = ""
            self.env: dict[str, str] = {}
            self.pty: tuple[str, int, int] | None = None
            self.command: str | None = None
            self.ready = threading.Event()
            self.stream = None

        def get_allowed_auths(self, username):
            return "publickey"

        def check_auth_publickey(self, username, key):
            fp = fingerprint(key.asbytes())
            with SessionLocal() as s:
                row = s.execute(select(SshKey, User).join(User, User.id == SshKey.user_id)
                                .where(SshKey.fingerprint == fp)).first()
                if row is None or not row[1].active:
                    return paramiko.AUTH_FAILED
                # paramiko asks here before checking the signature, also for keys only offered: the last
                # call before success is the key that signed (no request is read after success)
                self.uid, self.fp = row[1].id, fp
            return paramiko.AUTH_SUCCESSFUL

        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

        def check_channel_env_request(self, channel, name, value):
            n = name.decode() if isinstance(name, bytes) else name
            if n in ("LANG", "LC_ALL", "LC_MESSAGES", "FORGIA_LANG"):
                self.env[n] = (value.decode(errors="replace") if isinstance(value, bytes) else value)[:40]
            return True

        def check_channel_pty_request(self, channel, term, width, height, pixelwidth, pixelheight, modes):
            t = term.decode(errors="replace") if isinstance(term, bytes) else term
            self.pty = (re.sub(r"[^A-Za-z0-9._-]", "", t)[:40] or "xterm", width, height)
            return True

        def check_channel_window_change_request(self, channel, width, height, pixelwidth, pixelheight):
            if self.pty:
                self.pty = (self.pty[0], width, height)
            if self.stream is not None and self.stream.tty:
                self.stream.resize(height, width)
            return True

        def check_channel_shell_request(self, channel):
            if self.ready.is_set():
                return False
            self.ready.set()
            return True

        def check_channel_exec_request(self, channel, command):
            if self.ready.is_set():
                return False
            self.command = command.decode(errors="replace") if isinstance(command, bytes) else command
            self.ready.set()
            return True

        def check_channel_subsystem_request(self, channel, name):
            return False

        def check_port_forward_request(self, address, port):
            return False

        def check_global_request(self, kind, msg_):
            return False

    return Iface()


def _say(chan, text: str, tty: bool, err: bool = False) -> None:
    data = (text.replace("\n", "\r\n") if tty else text).encode()
    try:
        (chan.sendall_stderr if err and not tty else chan.sendall)(data)
    except Exception:  # noqa: BLE001
        pass


def _recv_exact(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        part = sock.recv(n - len(buf))
        if not part:
            return b""
        buf += part
    return buf


def _pump(chan, es, done: threading.Event) -> None:
    """Container output to the client (frames demultiplexed without a terminal), client input to the container."""
    sock = es.sock

    def out() -> None:
        try:
            if es.tty:
                while (data := sock.recv(32768)):
                    chan.sendall(data)
            else:
                while (head := _recv_exact(sock, 8)):
                    kind, size = struct.unpack(">BxxxL", head)
                    data = _recv_exact(sock, size)
                    if size and not data:
                        break
                    (chan.sendall_stderr if kind == 2 else chan.sendall)(data)
        except Exception:  # noqa: BLE001 - client or container gone
            pass
        finally:
            done.set()

    def inp() -> None:
        try:
            while (data := chan.recv(32768)):
                sock.sendall(data)
            if es.tty:
                sock.sendall(b"\x04")
            else:
                sock.shutdown(socket.SHUT_WR)
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=out, daemon=True).start()
    threading.Thread(target=inp, daemon=True).start()


def _session(chan, iface, ip: str) -> int:
    """Runs the channel's shell or command; returns the exit code."""
    uid = iface.uid
    target = chan.get_transport().get_username() or ""
    lang = lang_of(iface.env)
    tty = iface.pty is not None
    u = _user(uid)
    if u is None:
        return 1
    if target in (LIST_USER, ""):
        rows = reachable(uid)
        lines = [msg(lang, "list", u=u.username) if rows else msg(lang, "none")]
        lines += [f"  {c}   {pn}/{bn} ({STAGES.get(st, (st,) * 4)[LANGS.index(lang)]})" for c, pn, bn, st in rows]
        if rows:
            lines += ["", msg(lang, "use", p=settings.ssh_port)]
        _say(chan, "\n".join(lines) + "\n", tty)
        return 0
    state, info = access(uid, target)
    if state != "ok":
        if state == "role":
            info = {"r": info["r"], "s": STAGES.get(info["stage"], (info["stage"],) * 4)[LANGS.index(lang)]}
        _say(chan, msg(lang, state, **info) + "\n", tty, err=True)
        return 1
    rt = get_runtime()
    with SessionLocal() as s:
        b = s.get(Branch, info["bid"])
        p = b.project
        cname = names.container(p.name, b.name)
        where = f"{p.name}/{b.name}"
        if rt.status(cname) != "running":
            _say(chan, msg(lang, "down", t=where) + "\n", tty, err=True)
            return 1
        env = {"PGHOST": settings.pg_container, "PGUSER": settings.pg_user, "PGPASSWORD": settings.pg_password,
               "PGDATABASE": names.db_name(p.name, b.name)}
        actor = _actor(info["user"], ip)
        command = (iface.command or "").strip() if iface.command is not None else None
        if command is not None and re.fullmatch(r"odoo-log(\s+\d{1,5})?", command):
            n = int(command.split()[1]) if len(command.split()) > 1 else 200
            audit(actor, "branch.ssh", where, command)
            _say(chan, rt.logs(cname, tail=max(1, min(n, 20000))), tty)
            return 0
        rc = rc_script(p, b, lang, cname, (u.username, info["role"]) if command is None else None)
    if command is None:
        argv = shell_argv(rc)
        audit(actor, "branch.ssh", where, "shell")
    else:
        argv = exec_argv(rc, command)
        audit(actor, "branch.ssh", where, command)
    if tty:
        env["TERM"] = iface.pty[0]
    es = rt.open_exec(cname, argv, env, tty=tty)
    if es is None:
        _say(chan, msg(lang, "down", t=where) + "\n", tty, err=True)
        return 1
    iface.stream = es
    if tty:
        es.resize(iface.pty[2], iface.pty[1])
    done = threading.Event()
    _pump(chan, es, done)
    revoked = False
    while not done.wait(RECHECK_S):
        if access(uid, target)[0] != "ok":
            revoked = True
            break
    try:
        es.sock.close()
    except OSError:
        pass
    if revoked:
        _say(chan, "\n" + msg(lang, "revoked") + "\n", tty, err=True)
        log.info("ssh: access revoked for %s on %s", u.username, where)
        return 255
    return es.exit_code()


def _handle(conn: socket.socket, addr) -> None:
    import paramiko
    ip = addr[0] if addr else ""
    t = paramiko.Transport(conn)
    t.local_version = "SSH-2.0-Forgia"
    t.add_server_key(host_key())
    t.banner_timeout = t.auth_timeout = 20
    iface = _server_iface()
    taken = None
    try:
        t.start_server(server=iface)
        chan = t.accept(30)
        if chan is None or iface.uid is None:
            return
        with SessionLocal() as s:
            s.query(SshKey).filter(SshKey.fingerprint == iface.fp).update({"last_used": utcnow()})
            s.commit()
        if not iface.ready.wait(30):
            return
        tty = iface.pty is not None
        if not _take(iface.uid):
            _say(chan, msg(lang_of(iface.env), "busy") + "\n", tty, err=True)
            chan.send_exit_status(1)
            return
        taken = iface.uid
        code = _session(chan, iface, ip)
        try:
            chan.send_exit_status(code)
            chan.shutdown_write()
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001 - scanners, dropped connections, wrong protocol
        log.debug("ssh: connessione da %s chiusa: %s", ip, e)
    finally:
        if taken is not None:
            _give(taken)
        try:
            t.close()
        except Exception:  # noqa: BLE001
            pass


_listener: socket.socket | None = None
_conns = threading.BoundedSemaphore(100)   # open connections, signed in or not


def start(port: int | None = None, host: str = "0.0.0.0") -> int:
    """Listen for SSH (a daemon thread, one more per connection); returns the bound port."""
    global _listener
    host_key()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, settings.ssh_listen if port is None else port))
    srv.listen(50)
    _listener = srv

    def loop() -> None:
        while True:
            try:
                conn, addr = srv.accept()
            except OSError:
                return
            if not _conns.acquire(blocking=False):   # too many connections at once (scanners): refuse
                conn.close()
                continue

            def run(conn=conn, addr=addr) -> None:
                try:
                    _handle(conn, addr)
                finally:
                    _conns.release()
            threading.Thread(target=run, daemon=True).start()

    threading.Thread(target=loop, daemon=True, name="forgia-ssh").start()
    bound = srv.getsockname()[1]
    log.info("SSH for collaborators listening on port %s (public %s)", bound, settings.ssh_port)
    return bound


def stop() -> None:
    global _listener
    if _listener is not None:
        try:
            _listener.close()
        except OSError:
            pass
        _listener = None

