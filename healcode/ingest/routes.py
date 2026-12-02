import hmac
import json
import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.db.models import Project
from healcode.db.session import get_session
from healcode.domain.error_event import ErrorEvent
from healcode.ingest.service import EnqueueError, hash_ingest_key, ingest_event

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 262144

router = APIRouter()


def _too_large() -> HTTPException:
    return HTTPException(status_code=413, detail="payload too large")


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_BODY_BYTES:
                raise _too_large()
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid content-length")
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > MAX_BODY_BYTES:
            raise _too_large()
    return bytes(buf)


@router.post("/ingest/generic/{project_id}")
async def ingest_generic(
    project_id: UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    project = await session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")

    header = request.headers.get("authorization", "")
    scheme, _, key = header.partition(" ")
    if scheme.lower() != "bearer" or not key or not hmac.compare_digest(
        hash_ingest_key(key.strip()), project.ingest_key_hash
    ):
        raise HTTPException(status_code=401, detail="invalid ingest key")

    body = await _read_body(request)
    try:
        event = ErrorEvent.model_validate(json.loads(body))
    except (ValueError, ValidationError, RecursionError) as exc:
        logger.info("rejected ingest payload for project %s: %s", project_id, type(exc).__name__)
        raise HTTPException(status_code=422, detail="invalid payload")

    try:
        result = await ingest_event(
            session, project, event, request.app.state.enqueue, datetime.now(timezone.utc)
        )
    except EnqueueError:
        return JSONResponse(
            status_code=503, content={"status": "error", "reason": "enqueue_failed"}
        )
    if result.status == "queued":
        return JSONResponse(
            status_code=202, content={"status": "queued", "job_id": str(result.job_id)}
        )
    return JSONResponse(status_code=200, content={"status": "skipped", "reason": result.reason})
