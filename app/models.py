# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
from datetime import datetime, timezone

from sqlalchemy import JSON, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


STAGES = ("prod", "staging", "dev")
BUILD_STATUSES = ("queued", "running", "success", "warning", "failed")


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True)
    repo: Mapped[str | None] = mapped_column(String(200))           # "owner/name" on GitHub
    git_token: Mapped[str | None] = mapped_column(String(200))      # for private repos
    webhook_secret: Mapped[str] = mapped_column(String(80))
    odoo_version: Mapped[str] = mapped_column(String(10), default="18.0")
    edition: Mapped[str] = mapped_column(String(20), default="community")
    addons_subdir: Mapped[str] = mapped_column(String(200), default="")
    auto_branches: Mapped[bool] = mapped_column(default=True)      # new pushed branch -> dev branch
    run_tests: Mapped[bool] = mapped_column(default=True)          # tests on dev builds
    # backup schedule: off | 6h | 12h | daily | weekly
    backup_frequency: Mapped[str] = mapped_column(String(10), default="daily")
    backup_hour: Mapped[int] = mapped_column(default=3)            # local hour for daily/weekly
    backup_keep_days: Mapped[int] = mapped_column(default=14)      # automatic backups kept this long
    backup_staging: Mapped[bool] = mapped_column(default=False)    # also back up staging branches
    # off-site copies: [{"id", "name", "enabled", "type": "sftp"|"s3", ...}, ...], as many as wanted;
    # older versions stored one dict (backups.destinations() reads both). Secrets never leave the API
    offsite: Mapped[list | dict] = mapped_column(JSON, default=list)
    # like Odoo.sh: the result of every build written on its GitHub commit (app/github.py)
    commit_status: Mapped[bool] = mapped_column(default=True)
    # last event received from the GitHub webhook (any branch), for the webhook check
    webhook_last_at: Mapped[datetime | None]
    webhook_last_event: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    branches: Mapped[list["Branch"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Branch.id")
    backups: Mapped[list["Backup"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Backup.created_at.desc()")


class Branch(Base):
    __tablename__ = "branches"
    __table_args__ = (UniqueConstraint("project_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(120))
    stage: Mapped[str] = mapped_column(String(10), default="dev")
    # staging: next build refreshes the database from production
    refresh_from_prod: Mapped[bool] = mapped_column(default=True)
    # a GitHub push builds this branch; off = the webhook is received and ignored here
    auto_build: Mapped[bool] = mapped_column(default=True)
    # development builds (like Odoo.sh branch settings): which modules, which tests
    install_mode: Mapped[str] = mapped_column(String(10), default="repo")   # repo | list
    install_modules: Mapped[str] = mapped_column(String(1000), default="")  # list mode: a,b,c
    test_mode: Mapped[str] = mapped_column(String(10), default="project")   # project | on | off
    test_tags: Mapped[str] = mapped_column(String(500), default="")        # empty: /module of each one
    # custom domains (like Odoo.sh "Custom domains"), comma separated: served besides the Forgia address,
    # with their own Let's Encrypt certificate when the installation has one
    domains: Mapped[str] = mapped_column(String(1000), default="")
    # development branches (like Odoo.sh): another Odoo version, e.g. to prepare a migration ("" = the
    # project's), and the Odoo revision pinned for a while (image tagged locally + Enterprise release)
    odoo_version: Mapped[str] = mapped_column(String(10), default="")
    pin_image: Mapped[str] = mapped_column(String(200), default="")
    pin_enterprise: Mapped[str] = mapped_column(String(200), default="")
    pinned_at: Mapped[datetime | None]
    # the database came from Odoo's upgrade service (like Odoo.sh's Upgrade tab): the next builds of
    # this development branch keep it and update the modules instead of starting from demo data
    upgraded_db: Mapped[bool] = mapped_column(default=False)
    # slow queries (like pg_slow_queries.log on Odoo.sh): statements at or above this many ms are
    # logged by Postgres and shown in the console; 0 = off
    slow_ms: Mapped[int] = mapped_column(default=0)
    # auto-restart watchdog (like CICDoo's per-instance "Auto-restart")
    auto_restart: Mapped[bool] = mapped_column(default=False)
    restart_count: Mapped[int] = mapped_column(default=0)
    last_auto_restart: Mapped[datetime | None]
    # development branches: "new" = a new database with demo data at every build (as on Odoo.sh),
    # "keep" = keep the database and update the modules, "prod" = start from a neutralized copy of
    # production (again when refresh_from_prod is set), then keep it
    dev_db: Mapped[str] = mapped_column(String(10), default="new")
    # public demo link for clients (development and staging only): whoever has the link enters Odoo as
    # public_login ("" = the administrator) until public_until (None = no expiry); "" token = off
    public_token: Mapped[str] = mapped_column(String(64), default="")
    public_login: Mapped[str] = mapped_column(String(200), default="")
    public_until: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    project: Mapped[Project] = relationship(back_populates="branches")
    builds: Mapped[list["Build"]] = relationship(
        back_populates="branch", cascade="all, delete-orphan", order_by="Build.id.desc()")


class Build(Base):
    __tablename__ = "builds"

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="CASCADE"))
    commit: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(String(300), default="")
    author: Mapped[str] = mapped_column(String(120), default="")
    trigger: Mapped[str] = mapped_column(String(20), default="manual")  # manual|push|create|restore
    status: Mapped[str] = mapped_column(String(10), default="queued")
    # up to some MB each: read only when asked for, not with every list of builds
    log: Mapped[str] = mapped_column(Text, default="", deferred=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]

    branch: Mapped[Branch] = relationship(back_populates="builds")


class Backup(Base):
    __tablename__ = "backups"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    branch_name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(20), default="manual")  # manual|scheduled|daily|pre-deploy
    status: Mapped[str] = mapped_column(String(10), default="running")  # running|done|failed
    rel_path: Mapped[str] = mapped_column(String(300))  # under data_dir/backups, without extension
    size_bytes: Mapped[int] = mapped_column(default=0)
    offsite_status: Mapped[str] = mapped_column(String(10), default="")  # "" | ok | partial | failed
    offsite_message: Mapped[str] = mapped_column(String(300), default="")
    offsite_results: Mapped[list | dict] = mapped_column(JSON, default=list)  # [{id, name, status, message}]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    project: Mapped[Project] = relationship(back_populates="backups")


class MetricSample(Base):
    """CPU and memory, one row per minute and target ("host" = the whole server, "b:<id>" = a branch)."""
    __tablename__ = "metric_samples"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(index=True)
    target: Mapped[str] = mapped_column(String(120), index=True)  # host | b:<branch id> | c:<container>
    grp: Mapped[str] = mapped_column(String(80), default="")      # compose project of a container
    cpu: Mapped[float] = mapped_column(default=0.0)        # percent of the whole server
    mem: Mapped[float] = mapped_column(default=0.0)        # MB
    mem_limit: Mapped[float] = mapped_column(default=0.0)  # MB


class MetricHourly(Base):
    """Hourly averages and peaks, kept much longer than the per-minute samples."""
    __tablename__ = "metric_hourly"
    __table_args__ = (UniqueConstraint("target", "hour"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    hour: Mapped[datetime] = mapped_column(index=True)
    target: Mapped[str] = mapped_column(String(120), index=True)
    grp: Mapped[str] = mapped_column(String(80), default="")
    cpu_avg: Mapped[float] = mapped_column(default=0.0)
    cpu_max: Mapped[float] = mapped_column(default=0.0)
    mem_avg: Mapped[float] = mapped_column(default=0.0)
    mem_max: Mapped[float] = mapped_column(default=0.0)
    mem_limit: Mapped[float] = mapped_column(default=0.0)
    n: Mapped[int] = mapped_column(default=0)


ROLES = ("admin", "tester", "developer")   # role in a project, as on Odoo.sh
USER_KINDS = ("admin", "user")             # admin = every project and the server; user = assigned projects


class User(Base):
    """A person who signs in to the console. An admin sees every project and the System page; a
    user sees only the projects they collaborate on, each with its own role (ProjectMember)."""
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(40), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(10), default="user")   # admin | user
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_login: Mapped[datetime | None]
    github_login: Mapped[str | None] = mapped_column(String(40))   # signs in with this GitHub account
    totp_secret: Mapped[str | None] = mapped_column(String(64))    # two-step verification (base32)
    totp_enabled: Mapped[bool] = mapped_column(default=False)
    totp_last: Mapped[int] = mapped_column(default=0)              # last 30 s step used: no replay


class ProjectMember(Base):
    """A collaborator of a project and their role there (admin, tester, developer)."""
    __tablename__ = "project_members"
    __table_args__ = (UniqueConstraint("project_id", "user_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(10), default="developer")


class SshKey(Base):
    """A public SSH key of a console user (app/sshgate.py): who connects with it is that user, with the
    roles they have in the console. A key belongs to one user only (unique fingerprint)."""
    __tablename__ = "ssh_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    key_type: Mapped[str] = mapped_column(String(60))
    key_data: Mapped[str] = mapped_column(String(4000))               # base64 of the public key blob
    fingerprint: Mapped[str] = mapped_column(String(80), unique=True)   # SHA256:... as ssh-keygen -l shows it
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_used: Mapped[datetime | None]


class UserSession(Base):
    """A signed-in browser: only the SHA-256 of its token is stored, so a copy of the database
    does not let anyone in. Deleting the row signs that browser out."""
    __tablename__ = "user_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]


class AuditEvent(Base):
    """Who did what: one row per action that changes something (and per sign-in)."""
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    username: Mapped[str] = mapped_column(String(40), default="")
    role: Mapped[str] = mapped_column(String(10), default="")
    action: Mapped[str] = mapped_column(String(40))          # e.g. branch.rebuild, user.create
    target: Mapped[str] = mapped_column(String(200), default="")   # e.g. bardini/main
    detail: Mapped[str] = mapped_column(String(500), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")


class UpdatePlan(Base):
    """Automatic update of one Odoo version: Enterprise modules and/or the Community image."""
    __tablename__ = "update_plans"

    version: Mapped[str] = mapped_column(String(10), primary_key=True)
    frequency: Mapped[str] = mapped_column(String(10), default="off")   # off | daily | weekly
    weekday: Mapped[int] = mapped_column(default=6)                     # weekly: 0 = Monday ... 6 = Sunday
    hour: Mapped[int] = mapped_column(default=4)                        # server hour
    enterprise: Mapped[bool] = mapped_column(default=True)              # Enterprise modules from GitHub
    community: Mapped[bool] = mapped_column(default=False)              # docker pull odoo:<version>
    rebuild: Mapped[str] = mapped_column(String(10), default="none")    # none | dev | staging (+dev); never prod
    changelog: Mapped[bool] = mapped_column(default=True)               # list what changed in each update
    armed_at: Mapped[datetime] = mapped_column(default=utcnow)          # schedule saved: first run after it
    last_scheduled_at: Mapped[datetime | None]
    last_run_at: Mapped[datetime | None]
    last_trigger: Mapped[str] = mapped_column(String(10), default="")   # scheduled | manual
    last_status: Mapped[str] = mapped_column(String(10), default="")    # updated | unchanged | failed
    last_enterprise: Mapped[str] = mapped_column(String(10), default="")  # updated | unchanged | failed | ""
    last_community: Mapped[str] = mapped_column(String(10), default="")
    last_rebuilt: Mapped[int] = mapped_column(default=0)                # branches queued for a rebuild
    last_message: Mapped[str] = mapped_column(String(300), default="")
    last_log: Mapped[str] = mapped_column(Text, default="")
    last_changes: Mapped[dict] = mapped_column(JSON, default=dict)      # {"enterprise": report, "community": report}


class NotifySettings(Base):
    """Email alerts to the people who run Forgia (one row): failed builds, backups, off-site copies
    and Odoo updates. Forgia sends them through an SMTP server of your choice."""
    __tablename__ = "notify_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False)
    host: Mapped[str] = mapped_column(String(200), default="")
    port: Mapped[int] = mapped_column(default=587)
    security: Mapped[str] = mapped_column(String(10), default="starttls")  # starttls | ssl | none
    username: Mapped[str] = mapped_column(String(200), default="")
    password: Mapped[str] = mapped_column(String(300), default="")
    sender: Mapped[str] = mapped_column(String(200), default="")
    recipients: Mapped[str] = mapped_column(String(1000), default="")      # comma separated
    lang: Mapped[str] = mapped_column(String(2), default="it")             # it | en | es | fr
    on_build: Mapped[str] = mapped_column(String(12), default="prod")      # off | prod | prod_staging | all
    on_backup: Mapped[bool] = mapped_column(default=True)
    on_offsite: Mapped[bool] = mapped_column(default=True)
    on_update: Mapped[bool] = mapped_column(default=True)
    updated_at: Mapped[datetime | None]


class AssistantSettings(Base):
    """Manual assistant (one row): the active provider and model, and one key per provider. No key: off."""
    __tablename__ = "assistant_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    api_key: Mapped[str] = mapped_column(String(300), default="")   # before several providers: OpenRouter's
    model: Mapped[str] = mapped_column(String(160), default="~anthropic/claude-sonnet-latest")  # active model
    provider: Mapped[str] = mapped_column(String(20), default="openrouter")   # active provider
    keys: Mapped[dict] = mapped_column(JSON, default=dict)     # provider -> key
    bases: Mapped[dict] = mapped_column(JSON, default=dict)    # provider -> base URL, when not the default one
    models: Mapped[dict] = mapped_column(JSON, default=dict)   # provider -> last model chosen
    updated_at: Mapped[datetime | None]


class Registration(Base):
    """Optional sign-up for news about Forgia (one row), asked to an Admin once per installation.
    Nothing leaves the server unless the Admin fills the form, ticks the consent and presses Register."""
    __tablename__ = "registration"

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(String(12), default="")   # "" ask | later | never | done | withdrawn
    ask_after: Mapped[datetime | None]                           # "later": not before this time
    email: Mapped[str] = mapped_column(String(200), default="")
    name: Mapped[str] = mapped_column(String(120), default="")
    company: Mapped[str] = mapped_column(String(120), default="")
    lang: Mapped[str] = mapped_column(String(2), default="it")
    consent_at: Mapped[datetime | None]
    sent_at: Mapped[datetime | None]
    username: Mapped[str] = mapped_column(String(80), default="")  # who answered, for the activity log
