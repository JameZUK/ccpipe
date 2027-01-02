"""The landing page's host line (host.py)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import host
from ..auth import AuthDep, CsrfDep, SameOriginDep

router = APIRouter()


class IgnoreBody(BaseModel):
    key: str = Field(max_length=300)
    on: bool = True


@router.get("/api/host", dependencies=[AuthDep, SameOriginDep])
async def host_state() -> dict[str, Any]:
    return await host.snapshot()


@router.post("/api/host/check", dependencies=[AuthDep, CsrfDep])
async def host_check() -> dict[str, Any]:
    """Look at everything again now."""
    await host.check()
    return await host.snapshot()


@router.post("/api/host/ignore", dependencies=[AuthDep, CsrfDep])
async def host_ignore(body: IgnoreBody) -> dict[str, Any]:
    try:
        await host.ignore(body.key, body.on)
    except KeyError:
        raise HTTPException(status_code=404, detail="that isn't there any more")
    return await host.snapshot()
