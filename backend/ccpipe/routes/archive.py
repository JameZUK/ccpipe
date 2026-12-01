"""Archiving projects to the archive directory and restoring them
(archive.py). The folder comes from the caller, so it is held to the same
jail as the file API; what may be archived at all, and where to, is
decided on the server (``CCPIPE_ARCHIVE_DIR``), never by the request."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import archive, sysstats
from ..auth import AuthDep, CsrfDep, SameOriginDep
from .fs import _enforce_fs_jail

router = APIRouter()


class PathBody(BaseModel):
    path: str = Field(max_length=4096)


def _folder(raw: str) -> str:
    if not raw.startswith("/") or "\0" in raw:
        raise HTTPException(status_code=400, detail="path must be absolute")
    try:
        resolved = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError):
        raise HTTPException(status_code=404, detail="no such folder")
    if not resolved.is_dir():
        raise HTTPException(status_code=400, detail="not a folder")
    _enforce_fs_jail(resolved)
    return str(resolved)


@router.get("/api/archive", dependencies=[AuthDep, SameOriginDep])
async def archive_overview() -> dict[str, Any]:
    """Every project folder with its archive state: the list in Settings,
    and the preview of what the nightly pass would take."""
    sysstats.touch()
    configured = archive.archive_dir() is not None
    return {"available": archive.available(), "configured": configured,
            # Whether there is somewhere to archive to, in words, and what to do if not.
            "destination": archive.destination(), "keep_days": archive.keep_days(),
            "items": await archive.overview() if configured else [],
            "recent": await asyncio.to_thread(archive.recent, 15) if configured else []}


@router.get("/api/archive/details", dependencies=[AuthDep, SameOriginDep])
async def archive_details(path: str) -> dict[str, Any]:
    """One folder in full: what is in it and every reason it can't be
    archived (each with what to do), or, once archived, where its archive
    is, how big, its hash, and what a restore needs."""
    return await archive.details(_folder(path))


@router.post("/api/archive/archive", dependencies=[AuthDep, CsrfDep])
async def archive_folder(body: PathBody) -> dict[str, Any]:
    try:
        job = await archive.start_archive(_folder(body.path))
    except archive.ArchiveError as exc:
        raise HTTPException(status_code=409, detail=exc.full())
    return {"job": job.public()}


@router.post("/api/archive/restore", dependencies=[AuthDep, CsrfDep])
async def restore_folder(body: PathBody) -> dict[str, Any]:
    try:
        job = archive.start_restore(_folder(body.path))
    except archive.ArchiveError as exc:
        raise HTTPException(status_code=409, detail=exc.full())
    return {"job": job.public()}


@router.post("/api/archive/cancel", dependencies=[AuthDep, CsrfDep])
async def cancel_job(body: PathBody) -> dict[str, bool]:
    return {"cancelled": archive.cancel(_folder(body.path))}
