from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.api.projects import get_project_or_404, group_json
from healcode.auth.deps import current_user
from healcode.db.models import ACTIVE_JOB_STATES, ErrorGroup, FixJob, GroupStatus, User
from healcode.db.session import get_session

router = APIRouter()

Action = Literal["ignore", "reopen"]

# action -> (new status, statuses it may start from)
_TRANSITIONS: dict[str, tuple[GroupStatus, set[GroupStatus]]] = {
    "ignore": (GroupStatus.ignored, {GroupStatus.open}),
    "reopen": (
        GroupStatus.open,
        {GroupStatus.ignored, GroupStatus.pr_open, GroupStatus.branch_pushed},
    ),
}


class GroupNotFound(Exception):
    pass


class GroupActionConflict(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def set_group_status(
    session: AsyncSession, project_id: UUID, group_id: UUID, action: Action
) -> ErrorGroup:
    """Ignore or reopen a group. Raises GroupNotFound / GroupActionConflict."""
    new_status, allowed = _TRANSITIONS[action]
    # The status check and the "no active job" check are one atomic UPDATE (NOT EXISTS
    # in SQL), so a job cannot slip in between a separate check and the write.
    result = await session.execute(
        update(ErrorGroup)
        .where(
            ErrorGroup.id == group_id,
            ErrorGroup.project_id == project_id,
            ErrorGroup.status.in_(allowed),
            ~exists().where(
                FixJob.group_id == ErrorGroup.id, FixJob.state.in_(ACTIVE_JOB_STATES)
            ),
        )
        .values(status=new_status)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount == 0:
        await session.rollback()
        group = (
            await session.execute(
                select(ErrorGroup).where(
                    ErrorGroup.id == group_id, ErrorGroup.project_id == project_id
                )
            )
        ).scalar_one_or_none()
        if group is None:
            raise GroupNotFound(str(group_id))
        if group.status not in allowed:
            raise GroupActionConflict(f"cannot {action} a group that is {group.status.value}")
        raise GroupActionConflict("a job is active for this group")
    await session.commit()
    group = (
        await session.execute(
            select(ErrorGroup)
            .where(ErrorGroup.id == group_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return group


async def _run(
    session: AsyncSession, project_id: UUID, group_id: UUID, action: Action
) -> dict[str, Any]:
    await get_project_or_404(session, project_id)
    try:
        group = await set_group_status(session, project_id, group_id, action)
    except GroupNotFound:
        raise HTTPException(status_code=404, detail="error group not found")
    except GroupActionConflict as exc:
        raise HTTPException(status_code=409, detail=exc.reason)
    return group_json(group)


@router.post("/projects/{project_id}/errors/{group_id}/ignore")
async def ignore_group(
    project_id: UUID,
    group_id: UUID,
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return await _run(session, project_id, group_id, "ignore")


@router.post("/projects/{project_id}/errors/{group_id}/reopen")
async def reopen_group(
    project_id: UUID,
    group_id: UUID,
    _: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    return await _run(session, project_id, group_id, "reopen")
