# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All settings can be overridden with FORGIA_<NAME> environment variables."""

    model_config = SettingsConfigDict(env_prefix="FORGIA_", env_file=".env", extra="ignore")

    # "docker" drives real containers, "fake" simulates everything (dev / tests)
    runtime: str = "docker"
    database_url: str = "sqlite:///./forgia.db"
    api_token: str = "change-me"

    # Public domain: production = <project>.<base_domain>, others = <project>-<branch>.<base_domain>
    base_domain: str = "forgia.localhost"
    # Traefik certificate resolver name; empty string = plain HTTP (local use);
    # "self" = HTTPS with Traefik's self-signed certificate (when 80/443 are taken)
    cert_resolver: str = "le"
    # Port shown in instance URLs when Traefik is not on 80/443 (e.g. "8080" on a NAS)
    public_port: str = ""
    # host port of Traefik's HTTP entrypoint ("" = none): Let's Encrypt always calls the public port 80
    http_port: str = "80"

    # Host directory shared by the API, Postgres and the Odoo containers.
    # It MUST be mounted at the same path inside the API container.
    data_dir: str = "/srv/forgia"
    network: str = "forgia"

    pg_container: str = "forgia-postgres"
    pg_user: str = "odoo"
    # Languages loaded in every new database (comma separated): modules and themes that
    # ship data for them fail with "Invalid language code" when they are missing
    languages: str = "it_IT"
    pg_password: str = "odoo"
    # Database tool behind Forgia's login at https://console.<domain>/db/, chosen at install time:
    # "adminer" (light) or "pgadmin" (complete, heavier). It logs in as db_user, a Postgres role that acts
    # as pg_user, with the password chosen at install time (empty: pg_user with pg_password, as before).
    db_tool: str = "adminer"
    db_user: str = "forgia"
    db_password: str = ""
    # Where data_dir/backups is mounted inside the Postgres container
    pg_backup_mount: str = "/backups"

    odoo_image: str = "odoo"          # tag = Odoo version, e.g. odoo:18.0
    helper_image: str = "alpine:3.20"  # for filestore copy / tar
    # Optional: <enterprise_dir>/<version> holds the Odoo Enterprise addons
    enterprise_dir: str = ""
    prod_workers: int = 2
    # Staging and development: a few workers too (the app icons, the menus and the files of the
    # interface arrive in parallel); each worker is capped at worker_memory_mb (soft limit: it is
    # recycled after the request) so that several branches fit on a small server. 0 = one process;
    # -1 = like production, at most 2 (so a NAS with FORGIA_PROD_WORKERS=0 keeps single processes).
    staging_workers: int = -1
    dev_workers: int = -1
    worker_memory_mb: int = 768

    backup_hour: int = 3               # daily automatic backup, local hour
    backup_retention_days: int = 14
    healthcheck_timeout: int = 180     # seconds
    test_timeout_minutes: int = 60     # longest run of a build with tests (0 = no limit)

    # Mail catcher (Mailpit) for staging and development: their Odoo sends mail to it instead of the
    # real recipients, and the console shows it per branch. Empty host = no catcher (Odoo's own setup).
    # Production never uses it.
    mail_catcher: str = "forgia-mailpit"
    mail_catcher_smtp_port: int = 1025
    mail_catcher_api: str = "http://forgia-mailpit:8025/mail"

    # Sign-in with GitHub (optional): an OAuth App on github.com with callback
    # https://console.<domain>/api/auth/github/callback
    # Standby server (app/standby.py): "primary" is a normal Forgia; "standby" is the second VPS that
    # keeps a streaming replica of Postgres and a copy of the files, and only shows its status and the
    # Promote button until it is promoted.
    role: str = "primary"
    standby_dir: str = "/srv/forgia-riserva"   # standby only: its own key, settings and state (never synced)
    pg_local_port: int = 55432                  # Postgres published on 127.0.0.1 of the host, for the tunnel
    # SSH for collaborators (app/sshgate.py): forgia-api listens on ssh_listen inside its container (0 = off);
    # ssh_port is the server's public port mapped to it by the compose files, shown in the console
    ssh_listen: int = 2222
    ssh_port: int = 2222
    standby_wal_keep: str = "8GB"              # WAL kept for a standby that is behind, at most (then it resyncs)

    # Optional registration for news about Forgia (app/register.py): the Formspree form (or any address
    # that takes a JSON POST) where the console sends email, name and company, only after the Admin's
    # explicit consent. Empty (FORGIA_REGISTER_URL=) = the console never asks.
    register_url: str = ""   # FBH fork: no registration with the original author (empty = never asks)

    github_client_id: str = ""
    github_client_secret: str = ""


settings = Settings()
