# Forgia, FBH fork

A private fork of [Forgia](https://github.com/gm139/Forgia.git), a self-hosted way to run managed Odoo instances
(production, staging and development per branch, backups, monitoring). The upstream project is the original
work of its author; this fork keeps its license, **AGPL-3.0-only** (see `LICENSE`).

## What is different here

- Operator-facing text is in English: build and runtime logs, API messages.
- The console translates API messages into Italian, Spanish and French from the English text.
- Our own changelog is [`CHANGELOG.fbh.md`](../CHANGELOG.fbh.md). Upstream's changelog and README files are untouched
  so upstream updates merge without conflicts.

## Versions

`<upstream version>+fbh.<N>`, for example `1.1.3+fbh.1`.
When we merge a new upstream release (say 1.1.4) the version becomes `1.1.4+fbh.1`, then `+fbh.2`, and so on.
The version lives in `app/version.py`.

## Try it locally (simulated mode, no Docker)

```
py -m pip install -r requirements-dev.txt
$env:FORGIA_RUNTIME="fake"
$env:FORGIA_API_TOKEN="prova"
$env:FORGIA_DATA_DIR="$env:TEMP\forgia-data"
$env:FORGIA_CERT_RESOLVER=""
py -m uvicorn app.main:app --reload
```

Open `http://localhost:8000` and use the emergency token (`prova`). Run the tests with `py -m pytest -q`.

## Updating a server

On the server, in the Forgia folder:

```
git pull --ff-only origin main
sh install-vps.sh YOUR-EMAIL --porta=auto
```

Use the same email and options as the original installation. Back up the platform database first.
The server never merges: it only follows this repository's `main`.

## Taking in a new upstream release

```
git fetch upstream
git checkout -b sync main
git merge upstream/main
```

Resolve conflicts by keeping our English text and taking upstream's other changes. Then set the version in
`app/version.py` to the new upstream number plus `+fbh.1`, add an entry to `CHANGELOG.fbh.md`, run the tests,
and merge `sync` into `main`. Never force-push `main`.

## License

AGPL-3.0-only, as upstream. If you run a modified version for others over a network, the license requires
offering them the corresponding source.
