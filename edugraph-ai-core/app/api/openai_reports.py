from datetime import date
import asyncio
from typing import Annotated
from fastapi import APIRouter, Header, HTTPException
from app.core.internal_auth import verify_internal_key
from app.services import openai_reports

router = APIRouter()


@router.get("/internal/openai-reports")
async def report(x_internal_key: Annotated[str, Header()], start: date | None = None,
                 end: date | None = None, refresh: bool = False):
    verify_internal_key(x_internal_key)
    try:
        async with asyncio.timeout(27):
            return await openai_reports.report(start, end, refresh)
    except TimeoutError:
        raise HTTPException(503, "OpenAI reports are temporarily unavailable. Try again shortly.") from None
