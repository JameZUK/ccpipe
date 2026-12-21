"""Archiving projects to the archive directory and restoring them
(archive.py). The folder comes from the caller, so it is held to the same
jail as the file API; what may be archived at all, and where to, is
decided on the server (``CCPIPE_ARCHIVE_DIR``), never by the request."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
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


class ArchiveBody(PathBody):
    # The user has seen what archiving this folder costs (the notes) and
    # agreed: to these, by their text. (None: a page from before that.)
    accept: bool = False
    seen: list[str] | None = Field(default=None, max_length=50)


def _refusal(exc: archive.ArchiveError) -> JSONResponse:
    """409 with the reasons in parts, for a screen that lays them out;
    ``detail`` is the short of it for anything that only shows a line."""
    needs_ok = isinstance(exc, archive.NeedsOk)
    return JSONResponse(status_code=409, content={
        "detail": exc.full(), "needs_ok": needs_ok,
        "blockers": [] if needs_ok else [x.public() for x in exc.problems],
        "notes": [x.public() for x in exc.problems] if needs_ok else []})


@router.post("/api/archive/check", dependencies=[AuthDep, CsrfDep])
async def check_folder(body: PathBody) -> dict[str, Any]:
    """What archiving this folder would do, what stands in the way and
    what it would cost: nothing is changed. The dialog asks this first."""
    return await archive.preflight(_folder(body.path))


@router.post("/api/archive/archive", dependencies=[AuthDep, CsrfDep])
async def archive_folder(body: ArchiveBody) -> Any:
    try:
        job = await archive.start_archive(_folder(body.path), accept_notes=body.accept, seen=body.seen)
    except archive.ArchiveError as exc:
        return _refusal(exc)
    return {"job": job.public()}


@router.post("/api/archive/restore", dependencies=[AuthDep, CsrfDep])
async def restore_folder(body: PathBody) -> Any:
    try:
        job = archive.start_restore(_folder(body.path))
    except archive.ArchiveError as exc:
        return _refusal(exc)
    return {"job": job.public()}


@router.post("/api/archive/cancel", dependencies=[AuthDep, CsrfDep])
async def cancel_job(body: PathBody) -> dict[str, bool]:
    return {"cancelled": archive.cancel(_folder(body.path))}
