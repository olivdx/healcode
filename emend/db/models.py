import enum
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

GUARDRAIL_DEFAULTS: dict[str, int] = {
    "max_jobs_per_day": 10,
    "cooldown_hours": 24,
    "max_attempts": 3,
    "max_files": 10,
    "max_diff_lines": 200,
}


class Role(str, enum.Enum):
    admin = "admin"
    member = "member"


class ProjectMode(str, enum.Enum):
    pr = "pr"
    branch_only = "branch_only"


class GroupStatus(str, enum.Enum):
    open = "open"
    fixing = "fixing"
    pr_open = "pr_open"
    branch_pushed = "branch_pushed"
    ignored = "ignored"


class JobState(str, enum.Enum):
    QUEUED = "QUEUED"
    PREPARING = "PREPARING"
    ANALYZING = "ANALYZING"
    PATCHING = "PATCHING"
    PUSHING = "PUSHING"
    PR_OPENED = "PR_OPENED"
    BRANCH_PUSHED = "BRANCH_PUSHED"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


ACTIVE_JOB_STATES = {
    JobState.QUEUED,
    JobState.PREPARING,
    JobState.ANALYZING,
    JobState.PATCHING,
    JobState.PUSHING,
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _enum(enum_cls: type[enum.Enum]) -> Enum:
    return Enum(
        enum_cls,
        native_enum=False,
        length=32,
        values_callable=lambda e: [m.value for m in e],
    )


class UtcDateTime(TypeDecorator):
    """Timezone-aware UTC datetime that behaves the same on SQLite and Postgres."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime not allowed; use timezone-aware values")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    github_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    login: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(_enum(Role), default=Role.member)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255))
    github_installation_id: Mapped[int] = mapped_column(BigInteger)
    repo_full_name: Mapped[str] = mapped_column(String(255))
    base_branch: Mapped[str] = mapped_column(String(255))
    mode: Mapped[ProjectMode] = mapped_column(_enum(ProjectMode), default=ProjectMode.pr)
    path_mappings: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    guardrails: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    ingest_key_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)

    def guardrail(self, name: str) -> int:
        default = GUARDRAIL_DEFAULTS[name]  # KeyError for unknown names
        return int((self.guardrails or {}).get(name, default))


class ErrorGroup(Base):
    __tablename__ = "error_groups"
    __table_args__ = (UniqueConstraint("project_id", "source", "external_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    source: Mapped[str] = mapped_column(String(64))
    external_id: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(Text)
    status: Mapped[GroupStatus] = mapped_column(_enum(GroupStatus), default=GroupStatus.open)
    event_count: Mapped[int] = mapped_column(Integer, default=0)
    last_seen: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)


class ErrorEvent(Base):
    __tablename__ = "error_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("error_groups.id"), index=True)
    release: Mapped[str | None] = mapped_column(String(255), nullable=True)
    normalized: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)


_ACTIVE_WHERE = text(
    "state IN ("
    + ", ".join(f"'{m.value}'" for m in sorted(ACTIVE_JOB_STATES, key=lambda m: m.value))
    + ")"
)


class FixJob(Base):
    __tablename__ = "fix_jobs"
    __table_args__ = (
        Index(
            "uq_fix_jobs_one_active_per_group",
            "group_id",
            unique=True,
            sqlite_where=_ACTIVE_WHERE,
            postgresql_where=_ACTIVE_WHERE,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("error_groups.id"), index=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id"), index=True)
    state: Mapped[JobState] = mapped_column(_enum(JobState), default=JobState.QUEUED)
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    base_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pr_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class JobAttempt(Base):
    __tablename__ = "job_attempts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("fix_jobs.id"), index=True)
    n: Mapped[int] = mapped_column(Integer)
    proposal: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    patch_diff: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class GitHubAppRecord(Base):
    __tablename__ = "github_app"
    __table_args__ = (CheckConstraint("id = 1", name="ck_github_app_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    app_id: Mapped[int] = mapped_column(BigInteger)
    slug: Mapped[str] = mapped_column(String(255))
    owner_login: Mapped[str] = mapped_column(String(255))
    client_id: Mapped[str] = mapped_column(String(255))
    client_secret_enc: Mapped[bytes] = mapped_column(LargeBinary)
    private_key_enc: Mapped[bytes] = mapped_column(LargeBinary)
    webhook_secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)


_AI_ACTIVE_WHERE = text("is_active")


class AIStatus(str, enum.Enum):
    """Health of a saved AI model, from its last real call or connection test."""

    untested = "untested"
    ok = "ok"
    unavailable = "unavailable"  # transient: rate limit, overload, timeout
    error = "error"  # auth, bad model, bad base URL...


class AIConfigRecord(Base):
    """A saved AI model. At most one row is active; with none, the env model is used."""

    __tablename__ = "ai_models"
    __table_args__ = (
        Index(
            "uq_ai_models_one_active",
            "is_active",
            unique=True,
            sqlite_where=_AI_ACTIVE_WHERE,
            postgresql_where=_AI_ACTIVE_WHERE,
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model: Mapped[str] = mapped_column(String(255))
    api_key_enc: Mapped[bytes] = mapped_column(LargeBinary)
    base_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[AIStatus] = mapped_column(_enum(AIStatus), default=AIStatus.untested)
    status_detail: Mapped[str | None] = mapped_column(String(300), nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now, onupdate=_now)


class GitHubInstallation(Base):
    __tablename__ = "github_installations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    account_login: Mapped[str] = mapped_column(String(255))
    account_type: Mapped[str] = mapped_column(String(32))
    suspended: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=_now, onupdate=_now)
