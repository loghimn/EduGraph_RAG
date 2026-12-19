from datetime import date
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query

from app.core.internal_auth import verify_internal_key
from app.services import ai_usage as service
from app.services.ai_usage import Grain, Period, UsageFeature

router = APIRouter()


@router.get(
    "/internal/ai-usage",
    responses={422: {"description": "Invalid query parameters or report date range."}},
)
async def ai_usage_report(
    x_internal_key: Annotated[str, Header()],
    start: date | None = None,
    end: date | None = None,
    grain: Grain = "day",
    compare: Period = "month",
    accounts_page: Annotated[int, Query(ge=0, le=100000)] = 0,
    sessions_page: Annotated[int, Query(ge=0, le=100000)] = 0,
    session_user: Annotated[str | None, Query(pattern=r"^[0-9]{1,19}$")] = None,
    feature: UsageFeature | None = None,
    documents_page: Annotated[int, Query(ge=0, le=100000)] = 0,
    document_user: Annotated[str | None, Query(pattern=r"^[0-9]{1,19}$")] = None,
):
    verify_internal_key(x_internal_key)
    try:
        return await service.report(
            start, end, grain, compare, accounts_page, sessions_page, session_user,
            feature, documents_page, document_user,
        )
    except service.InvalidReportRange as error:
        raise HTTPException(422, str(error)) from error
