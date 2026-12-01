import re
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.auth.deps import current_user, require_admin
from healcode.db.models import (
    GUARDRAIL_DEFAULTS,
    ErrorGroup,
    Project,
    ProjectMode,
    User,
)
from healcode.db.session import get_session
from healcode.ingest.service import hash_ingest_key, new_ingest_key

router = APIRouter()

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class PathMapping(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    from_: str = Field(alias="from")
    to: str


def _check_branch(value: str) -> str:
    if not value or re.search(r"\s", value) or value.startswith("-"):
        raise ValueError("invalid branch name")
    return value


def _check_guardrails(value: dict[str, StrictInt]) -> dict[str, int]:
    unknown = set(value) - set(GUARDRAIL_DEFAULTS)
    if unknown:
        raise ValueError(f"unknown guardrails: {sorted(unknown)}")
    if any(v <= 0 for v in value.values()):
        raise ValueError("guardrails must be positive integers")
    return dict(value)


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=255)]
    repo_full_name: Annotated[str, Field(max_length=255)]
    github_installation_id: StrictInt
    base_branch: Annotated[str, Field(max_length=255)]
    mode: ProjectMode = ProjectMode.pr
    path_mappings: list[PathMapping] = Field(default_factory=list)
    guardrails: dict[str, StrictInt] = Field(default_factory=dict)

    @field_validator("repo_full_name")
    @classmethod
    def _repo(cls, v: str) -> str:
        if not REPO_RE.match(v):
            raise ValueError("repo_full_name must look like owner/repo")
        return v

    _branch = field_validator("base_branch")(lambda cls, v: _check_branch(v))
    _guard = field_validator("guardrails")(lambda cls, v: _check_guardrails(v))


class ProjectPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_branch: Annotated[str, Field(max_length=255)] | None = None
    mode: ProjectMode | None = None
    path_mappings: list[PathMapping] | None = None
    guardrails: dict[str, StrictInt] | None = None

    @field_validator("base_branch")
    @classmethod
    def _branch(cls, v: str | None) -> str | None:
        return None if v is None else _check_branch(v)

    @field_validator("guardrails")
    @classmethod
    def _guard(cls, v: dict[str, int] | None) -> dict[str, int] | None:
        return None if v is None else _check_guardrails(v)


def project_json(p: Project) -> dict[str, Any]:
    return {
        "id": str(p.id),
        "name": p.name,
        "repo_full_name": p.repo_full_name,
        "github_installation_id": p.github_installation_id,
        "base_branch": p.base_branch,
        "mode": p.mode.value,
        "path_mappings": p.path_mappings or [],
        "guardrails": p.guardrails or {},
        "created_at": p.created_at.isoformat(),
    }


def group_json(g: ErrorGroup) -> dict[str, Any]:
    return {
        "id": str(g.id),
        "project_id": str(g.project_id),
        "source": g.source,
        "external_id": g.external_id,
        "title": g.title,
        "status": g.status.value,
        "event_count": g.event_count,
        "last_seen": g.last_seen.isoformat(),
    }


def ingest_url(request: Request, project: Project) -> str:
    base = request.app.state.settings.public_base_url.rstrip("/")
    return f"{base}/ingest/generic/{project.id}"


async def get_project_or_404(session: AsyncSession, project_id: UUID) -> Project:
    project = await session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return project


async def create_project_record(session: AsyncSession, data: ProjectCreate) -> tuple[Project, str]:
    """Persist a new project and return it with its plaintext ingest key (shown once)."""
    key = new_ingest_key()
    project = Project(
        name=data.name,
        repo_full_name=data.repo_full_name,
        github_installation_id=data.github_installation_id,
        base_branch=data.base_branch,
        mode=data.mode,
        path_mappings=[m.model_dump(by_alias=True) for m in data.path_mappings],
        guardrails=data.guardrails,
        ingest_key_hash=hash_ingest_key(key),
    )
    session.add(project)
    await session.commit()
    return project, key


async def update_project_settings(
    session: AsyncSession, project: Project, data: ProjectPatch
) -> Project:
    """Apply a validated patch to a project (shared by the JSON API and the web UI)."""
    if data.base_branch is not None:
        project.base_branch = data.base_branch
    if data.mode is not None:
        project.mode = data.mode
    if data.path_mappings is not None:
        project.path_mappings = [m.model_dump(by_alias=True) for m in data.path_mappings]
    if data.guardrails is not None:
        project.guardrails = data.guardrails
    await session.commit()
    return project


async def rotate_project_key(session: AsyncSession, project: Project) -> str:
    """Replace the project's ingest key and return the new plaintext key (shown once)."""
    key = new_ingest_key()
    project.ingest_key_hash = hash_ingest_key(key)
    await session.commit()
    return key


@router.post("/projects", status_code=201)
async def create_project(
    body: ProjectCreate,
    request: Request,
    _: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    project, key = await create_project_record(session, body)
    return {
        **project_json(project),
        "ingest_url": ingest_url(request, project),
        "ingest_key": key,
    }


@router.get("/projects")
async def list_projects(
    _: User = Depends(current_user), session: AsyncSession = Depends(get_session)
):
    rows = (await session.execute(select(Project).order_by(Project.created_at))).scalars()
    return [project_json(p) for p in rows]


@router.get("/projects/{project_id}")
async def get_project(
    project_id: UUID,
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return project_json(await get_project_or_404(session, project_id))


@router.patch("/projects/{project_id}")
async def patch_project(
    project_id: UUID,
    body: ProjectPatch,
    _: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    project = await get_project_or_404(session, project_id)
    return project_json(await update_project_settings(session, project, body))


@router.post("/projects/{project_id}/ingest-key/rotate")
async def rotate_ingest_key(
    project_id: UUID,
    request: Request,
    _: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    project = await get_project_or_404(session, project_id)
    key = await rotate_project_key(session, project)
    return {"ingest_key": key, "ingest_url": ingest_url(request, project)}


@router.get("/projects/{project_id}/errors")
async def list_errors(
    project_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    await get_project_or_404(session, project_id)
    rows = (
        await session.execute(
            select(ErrorGroup)
            .where(ErrorGroup.project_id == project_id)
            .order_by(ErrorGroup.last_seen.desc(), ErrorGroup.id)
            .limit(limit)
            .offset(offset)
        )
    ).scalars()
    return [group_json(g) for g in rows]
