# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Manual assistant: questions in plain language, answered only from Forgia's own manual.

The manual is split by section (web/manual/text.json, written by docs/manual_forgia.py next to
pages.json). A question is matched against the sections of the user's language with BM25, on
words without accents and cut to their stem, and the best few sections go to a language model
with the instruction to answer only from them, citing each section as [6.9]. The console shows
the cited sections as links that open the PDF at the right page.

The model is chosen in System > Assistant by a Forgia Admin: a provider (OpenRouter, Anthropic,
OpenAI, Google Gemini, DeepSeek, OpenCode Zen or Go, or any service with an OpenAI-compatible API
at an address of your choice, such as Groq, Mistral or a local Ollama), its key and the model.
Each provider keeps its own key, so switching back and forth needs no retyping; one provider is
active at a time. Without a key for the active provider the assistant is off. Nothing but the
question, the recent conversation and the matched manual sections leaves the server: no
project, branch, log or database data."""
import json
import logging
import math
import re
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Literal

import anthropic
import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .auth import Actor, audit, require_admin, require_token
from .config import settings
from .db import SessionLocal
from .models import AssistantSettings, utcnow

log = logging.getLogger("forgia")
router = APIRouter(prefix="/api/assistant", dependencies=[Depends(require_token)])
admin = APIRouter(prefix="/api/system/assistant", dependencies=[Depends(require_admin)])

DEFAULT_MODEL = "~anthropic/claude-sonnet-latest"   # OpenRouter, the provider of a new installation
# kind "openai": POST {base}/chat/completions with a Bearer key; "anthropic": Messages API (SDK).
# models: where the catalogue is (None: {base}/models). key: whether the service needs one.
PROVIDERS = {
    "openrouter": {"name": "OpenRouter", "kind": "openai", "base": "https://openrouter.ai/api/v1",
                   "default_model": DEFAULT_MODEL, "keys_url": "https://openrouter.ai/keys"},
    "anthropic": {"name": "Anthropic (Claude)", "kind": "anthropic", "base": "",
                  "default_model": "claude-opus-5-5", "keys_url": "https://platform.claude.com/settings/keys"},
    "openai": {"name": "OpenAI (ChatGPT)", "kind": "openai", "base": "https://api.openai.com/v1",
               "default_model": "", "keys_url": "https://platform.openai.com/api-keys"},
    "gemini": {"name": "Google Gemini", "kind": "openai",
               "base": "https://generativelanguage.googleapis.com/v1beta/openai",
               "default_model": "", "keys_url": "https://aistudio.google.com/apikey"},
    "deepseek": {"name": "DeepSeek", "kind": "openai", "base": "https://api.deepseek.com/v1",
                 "default_model": "", "keys_url": "https://platform.deepseek.com/api_keys"},
    "opencode_zen": {"name": "OpenCode Zen", "kind": "openai", "base": "https://opencode.ai/inference/openai/v1",
                     "models": "https://opencode.ai/inference/v1/models",
                     "default_model": "", "keys_url": "https://opencode.ai/auth"},
    "opencode_go": {"name": "OpenCode Go", "kind": "openai", "base": "https://opencode.ai/inference/go/openai/v1",
                    "models": "https://opencode.ai/inference/go/v1/models",
                    "default_model": "", "keys_url": "https://opencode.ai/auth"},
    "custom": {"name": "Compatibile OpenAI", "kind": "openai", "base": "", "default_model": "",
               "keys_url": "", "key_optional": True},
}
# Claude models where a refusal is retried on another Claude model by the API itself
FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
MANUAL = Path(__file__).resolve().parent.parent / "web" / "manual"
LANGS = ("it", "en", "es", "fr")
LANG_NAME = {"it": "Italian", "en": "English", "es": "Spanish", "fr": "French"}
TOP_K = 6                  # sections sent to the model
CONTEXT_CHARS = 14000      # at most this much manual text per question
MAX_TOKENS = 8000          # reasoning models spend part of it thinking
MAX_TOKENS_ANTHROPIC = 16000
RATE = (30, 600)           # questions per user in a window of seconds
_calls: dict[str, list[float]] = {}
FAKE: dict = {}            # tests: {"answer": "...", "error": "..."} replaces the call to OpenRouter


# ---------- the manual, split by section ----------
STOP = set("""
il lo la i gli le un una uno di da in con su per tra fra e ed o od a al allo alla ai agli alle del dello della dei
degli delle dal dallo dalla dai dagli dalle nel nello nella nei negli nelle sul sullo sulla sui sugli sulle che chi
non come cosa si se ma anche piu poi quando dove questo questa questi queste quello quella sono essere ha hanno ho
the a an of to in on at for from by with and or is are be it this that these those as not can do does how what
when where which who you your my i we there if then than so into about
el la los las un una unos unas de del al en con por para y o u que es son se lo como cuando donde mi tu su sus
le la les un une des de du au aux en dans avec pour par et ou que qui est sont se ce cette ces comment quand ou mon
votre vos ne pas plus
""".split())


def norm(text: str) -> list[str]:
    """Words without accents, lower case, stop words out, cut to a 6-letter stem (good enough
    for Italian, Spanish and French endings and for English plurals)."""
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    out = []
    for w in re.findall(r"[a-z0-9_]+", t):
        if w in STOP or len(w) < 2:
            continue
        out.append(w[:6] if not w.isdigit() else w)
    return out


class Index:
    def __init__(self, chunks: list[dict]):
        self.chunks = chunks
        self.docs = [Counter(norm(c["t"]) * 3 + norm(c["x"])) for c in chunks]
        self.lens = [sum(d.values()) for d in self.docs]
        self.avg = (sum(self.lens) / len(self.lens)) if self.lens else 1
        df = Counter()
        for d in self.docs:
            df.update(d.keys())
        n = len(self.docs)
        self.idf = {w: math.log(1 + (n - f + 0.5) / (f + 0.5)) for w, f in df.items()}

    def search(self, query: str, k: int = TOP_K) -> list[tuple[float, dict]]:
        q = Counter(norm(query))
        scored = []
        for i, d in enumerate(self.docs):
            s = 0.0
            for w, qn in q.items():
                f = d.get(w)
                if f:
                    s += qn * self.idf[w] * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * self.lens[i] / self.avg))
            if s > 0:
                scored.append((s, self.chunks[i]))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]


_cache: dict = {"mtime": None, "idx": {}, "pages": {}}


def _load() -> dict:
    """{lang: Index}; read again when text.json changes (a new manual installed with Forgia)."""
    f = MANUAL / "text.json"
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return {}
    if _cache["mtime"] != mtime:
        data = json.loads(f.read_text(encoding="utf-8"))
        _cache["idx"] = {lang: Index(data[lang]) for lang in LANGS if data.get(lang)}
        try:
            _cache["pages"] = json.loads((MANUAL / "pages.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _cache["pages"] = {}
        _cache["mtime"] = mtime
    return _cache["idx"]


def _source(lang: str, sec: str, title: str) -> dict:
    ed = _cache["pages"].get(lang) or {}
    pg = (ed.get("sections") or {}).get(sec)
    return {"s": sec, "title": pg[2] if pg else title, "from": pg[0] if pg else None, "to": pg[1] if pg else None}


# ---------- settings (System > Assistant, Forgia Admins) ----------
def _row(s) -> AssistantSettings:
    row = s.get(AssistantSettings, 1)
    if row is None:
        row = AssistantSettings(id=1, model=DEFAULT_MODEL)
        s.add(row)
        s.flush()
    return row


def _keys(row: AssistantSettings | None) -> dict:
    keys = dict(row.keys or {}) if row else {}
    if row and row.api_key and "openrouter" not in keys:   # key saved before there were several providers
        keys["openrouter"] = row.api_key
    return keys


def _cfg(row: AssistantSettings | None, provider: str | None = None) -> dict:
    """Everything needed to call one provider (the active one if not given)."""
    pid = provider or (row.provider if row and row.provider in PROVIDERS else "openrouter")
    p = PROVIDERS[pid]
    keys, bases, models = _keys(row), dict(row.bases or {}) if row else {}, dict(row.models or {}) if row else {}
    if row and pid == (row.provider or "openrouter") and row.model:
        models.setdefault(pid, row.model)
    return {"provider": pid, "name": p["name"], "kind": p["kind"], "key": keys.get(pid, ""),
            "base": (bases.get(pid) or p["base"]).rstrip("/"), "models_url": p.get("models"),
            "model": models.get(pid) or p["default_model"], "key_optional": p.get("key_optional", False)}


def _ready(c: dict) -> bool:
    return bool((c["key"] or c["key_optional"]) and c["model"] and (c["kind"] == "anthropic" or c["base"]))


def _config() -> dict:
    with SessionLocal() as s:
        return _cfg(s.get(AssistantSettings, 1))


def _hint(key: str) -> str:
    return ("…" + key[-4:]) if len(key) > 8 else ("…" if key else "")


def _out(row: AssistantSettings | None) -> dict:
    act = _cfg(row)
    provs = []
    for pid, p in PROVIDERS.items():
        c = _cfg(row, pid)
        provs.append({"id": pid, "name": p["name"], "kind": p["kind"], "has_key": bool(c["key"]),
                      "key_hint": _hint(c["key"]), "base_url": c["base"], "default_base": p["base"],
                      "model": c["model"], "default_model": p["default_model"], "keys_url": p["keys_url"],
                      "key_optional": c["key_optional"], "ready": _ready(c)})
    return {"enabled": _ready(act), "provider": act["provider"], "model": act["model"],
            "has_key": bool(act["key"]), "key_hint": _hint(act["key"]), "default_model": DEFAULT_MODEL,
            "providers": provs,
            "updated_at": row.updated_at.isoformat() + "Z" if row and row.updated_at else None,
            "manual": bool(_load())}


class AssistantIn(BaseModel):
    provider: Literal["openrouter", "anthropic", "openai", "gemini", "deepseek", "opencode_zen",
                      "opencode_go", "custom"] = "openrouter"
    api_key: str | None = Field(None, max_length=500)   # None or empty: keep the stored one
    clear_key: bool = False
    model: str = Field("", max_length=160, pattern=r"^[~A-Za-z0-9._:/@+-]*$")
    base_url: str | None = Field(None, max_length=300)  # None: keep; "": back to the provider's own


@admin.get("")
def get_settings():
    with SessionLocal() as s:
        return _out(s.get(AssistantSettings, 1))


@admin.put("")
def put_settings(data: AssistantIn, actor: Actor = Depends(require_admin)):
    key = (data.api_key or "").strip()
    if key and not re.fullmatch(r"[\x21-\x7e]{8,500}", key):
        raise HTTPException(400, "chiave non valida")
    base = (data.base_url or "").strip()
    if base and not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", base):
        raise HTTPException(400, "indirizzo non valido: deve cominciare con http:// o https://")
    if data.provider == "custom" and data.base_url is not None and not base:
        raise HTTPException(400, "serve l'indirizzo del servizio (URL base)")
    with SessionLocal() as s:
        row = _row(s)
        keys, bases, models = _keys(row), dict(row.bases or {}), dict(row.models or {})
        if row.provider and row.model:                      # remember the model of the provider we leave
            models.setdefault(row.provider, row.model)
        if data.clear_key:
            keys.pop(data.provider, None)
        elif key:
            keys[data.provider] = key
        if data.base_url is not None:
            if base and base.rstrip("/") != PROVIDERS[data.provider]["base"]:
                bases[data.provider] = base.rstrip("/")
            else:
                bases.pop(data.provider, None)
        model = data.model.strip() or models.get(data.provider) or PROVIDERS[data.provider]["default_model"]
        if model:
            models[data.provider] = model
        row.keys, row.bases, row.models = keys, bases, models
        row.api_key = ""                                    # now in keys["openrouter"]
        row.provider, row.model = data.provider, model
        row.updated_at = utcnow()
        s.commit()
        out = _out(row)
    audit(actor, "assistant.update", "", f"provider={data.provider}, model={model}, "
          f"key={'tolta' if data.clear_key else 'nuova' if key else 'invariata'}"[:500])
    return out


def _headers(c: dict) -> dict:
    h = {"Authorization": f"Bearer {c['key']}"} if c["key"] else {}
    if c["provider"] == "openrouter":
        h.update({"X-Title": "Forgia", "HTTP-Referer": f"https://console.{settings.base_domain}"})
    return h


def _http_error(c: dict, r: httpx.Response) -> str:
    try:
        j = r.json()
        err = j[0].get("error", {}) if isinstance(j, list) and j else j.get("error", {})   # Gemini answers with a list
        m = (err.get("message") if isinstance(err, dict) else err) or r.text
    except (ValueError, AttributeError):
        m = r.text
    return f"{c['name']} ha risposto {r.status_code}: {str(m)[:300]}"


@admin.post("/test")
async def test_key(actor: Actor = Depends(require_admin)):
    """Checks the active provider, key and model with a one-word request."""
    c = _config()
    if not c["key"] and not c["key_optional"]:
        raise HTTPException(400, "serve la chiave del fornitore")
    if not c["model"]:
        raise HTTPException(400, "serve il nome del modello")
    try:
        text, _ = await _complete(c, "", [{"role": "user", "content": "Reply with the single word: OK"}], 2000)
    except HTTPException as e:
        audit(actor, "assistant.test", "", f"{c['provider']}: non riuscita: {e.detail}"[:500])
        return {"ok": False, "message": e.detail}
    audit(actor, "assistant.test", "", f"{c['provider']} {c['model']}")
    return {"ok": True, "message": "chiave e modello funzionano", "model": c["model"], "reply": text[:40]}


_models: dict = {}   # (provider, base) -> (time, list)
DEMO_MODELS = [{"id": DEFAULT_MODEL, "name": "Claude Sonnet (latest)", "prompt": None, "completion": None}]


@admin.get("/models")
async def models(provider: str | None = None):
    """The provider's model catalogue (cached for an hour), for the list under the model field.
    OpenRouter's is public; the others are read with the key saved for that provider."""
    with SessionLocal() as s:
        c = _cfg(s.get(AssistantSettings, 1), provider if provider in PROVIDERS else None)
    if FAKE or settings.runtime == "fake":
        return DEMO_MODELS
    ck = (c["provider"], c["base"], c["key"][-6:])
    hit = _models.get(ck)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    if c["provider"] != "openrouter" and not c["key"] and not c["key_optional"]:
        raise HTTPException(400, "serve la chiave del fornitore")
    try:
        if c["kind"] == "anthropic":
            cl = anthropic.AsyncAnthropic(api_key=c["key"], max_retries=1, timeout=20)
            rows = [{"id": m.id, "name": m.display_name, "prompt": None, "completion": None}
                    async for m in cl.models.list()]
        else:
            if not c["base"]:
                raise HTTPException(400, "serve l'indirizzo del servizio (URL base)")
            async with httpx.AsyncClient(timeout=20) as cl:
                r = await cl.get(c["models_url"] or f"{c['base']}/models", headers=_headers(c))
            if r.status_code != 200:
                raise HTTPException(502, _http_error(c, r))
            data = r.json()
            data = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
            rows = []
            for m in data or []:
                mid = m.get("id") or m.get("name") if isinstance(m, dict) else None
                if not mid:
                    continue
                mid = mid.removeprefix("models/")             # Google writes models/gemini-...
                pr = m.get("pricing") or {}
                rows.append({"id": mid, "name": m.get("name") if m.get("name") and m.get("name") != m.get("id") else
                             m.get("display_name", ""), "prompt": pr.get("prompt"), "completion": pr.get("completion")})
    except anthropic.APIStatusError as e:
        raise HTTPException(502, f"{c['name']} ha risposto {e.status_code}: {str(e.message)[:300]}")
    except (anthropic.APIConnectionError, httpx.HTTPError, ValueError) as e:
        raise HTTPException(502, f"elenco dei modelli non disponibile: {str(e)[:200]}")
    rows.sort(key=lambda m: m["id"])
    _models[ck] = (time.time(), rows)
    return rows


# ---------- questions (every signed-in user) ----------
class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=6000)


class AskIn(BaseModel):
    question: str = Field(..., min_length=2, max_length=2000)
    lang: Literal["it", "en", "es", "fr"] = "it"
    history: list[Turn] = Field(default_factory=list, max_length=12)


@router.get("")
def status():
    c = _config()
    return {"enabled": _ready(c) and bool(_load()), "model": c["model"], "provider": c["provider"]}


def _rate(user: str) -> None:
    n, win = RATE
    now = time.time()
    calls = [t for t in _calls.get(user, []) if now - t < win]
    if len(calls) >= n:
        raise HTTPException(429, "troppe domande all'assistente: riprova tra qualche minuto")
    calls.append(now)
    _calls[user] = calls


SYSTEM = """You are the assistant of the Forgia console, a self-hosted platform for Odoo hosting.
Answer ONLY with information from the manual excerpts below. Each excerpt starts with its section
number in square brackets.
Rules:
- Answer in {lang}, whatever language the excerpts or the question are in.
- After each statement, cite the section it comes from, as [8.11] (several: [5.3][7.6]).
- If the excerpts do not contain the answer, say plainly that the manual does not cover it and
  suggest the closest section, if any. Never use outside knowledge, never guess, never invent
  buttons, settings, commands or file names.
- Use the console's labels exactly as the manual writes them. Be brief: short paragraphs or a
  numbered list of steps. Plain text with simple Markdown (bold, lists, `code`), no headings.

Manual excerpts:
{context}"""


async def _complete(c: dict, system: str, messages: list[dict], max_tokens: int = MAX_TOKENS) -> tuple[str, dict]:
    """One answer from the active provider: (text, usage)."""
    if FAKE:
        if FAKE.get("error"):
            raise HTTPException(502, FAKE["error"])
        FAKE.setdefault("calls", []).append({"provider": c["provider"], "model": c["model"], "base": c["base"],
                                             "system": system, "messages": messages})
        return FAKE.get("answer", ""), {"prompt_tokens": 1, "completion_tokens": 1}
    if c["kind"] == "anthropic":
        return await _anthropic(c, system, messages)
    msgs = ([{"role": "system", "content": system}] if system else []) + messages
    body = {"model": c["model"], "messages": msgs}
    # OpenAI's own API wants max_completion_tokens (its reasoning models refuse max_tokens)
    body["max_completion_tokens" if c["provider"] == "openai" else "max_tokens"] = max_tokens
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15)) as cl:
            r = await cl.post(f"{c['base']}/chat/completions", headers=_headers(c), json=body)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"{c['name']} non raggiungibile: {str(e)[:200]}")
    if r.status_code != 200:
        raise HTTPException(502, _http_error(c, r))
    try:
        j = r.json()
        if j.get("error"):
            e = j["error"]
            raise HTTPException(502, f"{c['name']} ha risposto {e.get('code', '?')}: {str(e.get('message'))[:300]}")
        content = j["choices"][0]["message"]["content"] or ""
        if isinstance(content, list):   # some services send parts
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise HTTPException(502, f"risposta di {c['name']} non valida")
    return content.strip(), j.get("usage") or {}


async def _anthropic(c: dict, system: str, messages: list[dict]) -> tuple[str, dict]:
    """Claude through Anthropic's own API (official SDK)."""
    client = anthropic.AsyncAnthropic(api_key=c["key"], max_retries=2, timeout=180)
    kw = {"model": c["model"], "max_tokens": MAX_TOKENS_ANTHROPIC, "messages": messages}
    if system:
        kw["system"] = system
    try:
        if c["model"] in FALLBACK_MODELS:   # a refusal is retried on another Claude model by the API
            resp = await client.beta.messages.create(**kw, betas=["server-side-fallback-2026-07-01"],
                                                     fallbacks="default")
        else:
            resp = await client.messages.create(**kw)
    except anthropic.APIStatusError as e:
        raise HTTPException(502, f"{c['name']} ha risposto {e.status_code}: {str(e.message)[:300]}")
    except anthropic.APIConnectionError as e:
        raise HTTPException(502, f"{c['name']} non raggiungibile: {str(e)[:200]}")
    if resp.stop_reason == "refusal":
        raise HTTPException(502, "il modello ha rifiutato di rispondere")
    text = "".join(b.text for b in resp.content if b.type == "text")
    u = resp.usage
    return text.strip(), {"prompt_tokens": u.input_tokens, "completion_tokens": u.output_tokens}


@router.post("/ask")
async def ask(data: AskIn, actor: Actor = Depends(require_token)):
    cfg = _config()
    model = cfg["model"]
    if not _ready(cfg):
        raise HTTPException(400, "assistente non configurato: un Admin sceglie fornitore, chiave e modello in Sistema")
    idx = _load()
    if not idx:
        raise HTTPException(503, "testo del manuale non trovato in questa installazione")
    _rate(actor.username)
    lang = data.lang if data.lang in idx else "en"
    # a follow-up ("and for staging?") is searched together with the previous question
    prev = next((t.content for t in reversed(data.history) if t.role == "user"), "")
    hits = idx[lang].search(data.question + " " + data.question + " " + prev[:500])
    if not hits:
        return {"answer": "", "found": False, "sources": [], "model": model}
    parts, size, used = [], 0, []
    for _, c in hits:
        piece = f"[{c['s']}] {c['t']}\n{c['x']}"
        if size + len(piece) > CONTEXT_CHARS and parts:
            break
        parts.append(piece)
        size += len(piece)
        used.append(c)
    system = SYSTEM.format(lang=LANG_NAME[data.lang], context="\n\n".join(parts))
    hist = [{"role": t.role, "content": t.content} for t in data.history[-6:]]
    while hist and hist[0]["role"] != "user":   # a conversation starts with the user (Anthropic requires it)
        hist.pop(0)
    answer, usage = await _complete(cfg, system, hist + [{"role": "user", "content": data.question}])
    cited = list(dict.fromkeys(re.findall(r"\[([0-9]+(?:\.[0-9]+)?|[A-E])\]", answer)))
    known = {c["s"]: c["t"] for c in used}
    secs = [s for s in cited if s in known] or ([] if cited else list(dict.fromkeys(c["s"] for c in used))[:3])
    sources = [_source(lang, s, known[s]) for s in secs]
    log.info("assistant: %s, %s %s, %s tokens", actor.username, cfg["provider"], model,
             (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0))
    return {"answer": answer, "found": True, "sources": sources, "model": model}
