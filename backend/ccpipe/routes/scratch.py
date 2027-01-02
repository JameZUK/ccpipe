"""Scratch space: sizes, and cleaning it up (scratch.py, scratch_clean.py)."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import scratch, scratch_clean, sysstats, tmux
from ..auth import AuthDep, CsrfDep, SameOriginDep
from ..paths import claude_project_dir

router = APIRouter()


class CleanBody(BaseModel):
    project: str = Field(max_length=4096)
    paths: list[str] = Field(min_length=1, max_length=2000)
    delete: bool = False


class LooseBody(BaseModel):
    tmp: str = Field(max_length=4096)
    groups: list[str] = Field(min_length=1, max_length=2000)
    delete: bool = False


def _refuse(exc: scratch_clean.CleanError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(exc))


@router.get("/api/scratch", dependencies=[AuthDep, SameOriginDep])
async def overview() -> dict[str, Any]:
    """How much disk Claude's temporary files take, per project; for each,
    the running session whose Claude can be asked; and the trash."""
    sysstats.touch()
    out = await asyncio.to_thread(scratch.overview)
    running = await scratch_clean._running()
    for p in out["projects"]:
        p["ask"] = running.get(p["project"])
    return {**out, "trash": await asyncio.to_thread(scratch_clean.trash)}


@router.get("/api/scratch/project", dependencies=[AuthDep, SameOriginDep])
async def project(project: str | None = None, cwd: str | None = None) -> dict[str, Any]:
    """One project's folders, and which can go. By its folder name under
    ~/.claude/projects, or by its directory."""
    if project is None:
        if not cwd or not cwd.startswith("/"):
            raise HTTPException(status_code=400, detail="which project?")
        project = claude_project_dir(cwd).name
    try:
        return await scratch_clean.project(project)
    except scratch_clean.CleanError as exc:
        raise _refuse(exc)


@router.get("/api/scratch/loose", dependencies=[AuthDep, SameOriginDep])
async def loose(tmp: str) -> dict[str, Any]:
    try:
        return await scratch_clean.loose(tmp)
    except scratch_clean.CleanError as exc:
        raise _refuse(exc)


@router.post("/api/scratch/clean", dependencies=[AuthDep, CsrfDep])
async def clean(body: CleanBody) -> dict[str, Any]:
    try:
        return await scratch_clean.clean(body.project, body.paths, body.delete)
    except scratch_clean.CleanError as exc:
        raise _refuse(exc)


@router.post("/api/scratch/clean-loose", dependencies=[AuthDep, CsrfDep])
async def clean_loose(body: LooseBody) -> dict[str, Any]:
    try:
        return await scratch_clean.clean_loose(body.tmp, body.groups, body.delete)
    except scratch_clean.CleanError as exc:
        raise _refuse(exc)


@router.post("/api/scratch/trash/{entry}/restore", dependencies=[AuthDep, CsrfDep])
async def restore(entry: str) -> dict[str, Any]:
    try:
        return await scratch_clean.restore(entry)
    except scratch_clean.CleanError as exc:
        raise _refuse(exc)


@router.post("/api/scratch/trash/{entry}/delete", dependencies=[AuthDep, CsrfDep])
async def delete(entry: str) -> dict[str, Any]:
    try:
        await scratch_clean.delete(entry)
    except scratch_clean.CleanError as exc:
        raise _refuse(exc)
    return {"deleting": True}


@router.post("/api/sessions/{name}/scratch-ask", dependencies=[AuthDep, CsrfDep])
async def ask(name: str) -> dict[str, Any]:
    """Put a clean-up request in the session's prompt box (not sent)."""
    try:
        return await scratch_clean.ask(tmux.safe_name(name))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except scratch_clean.CleanError as exc:
        raise _refuse(exc)
