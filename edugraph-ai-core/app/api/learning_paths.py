"""HTTP validation/authentication adapter; use cases live in app.services."""

from fastapi import APIRouter, Header
from typing import Annotated
from app.core.internal_auth import verify_internal_key
from app.core.ai_usage import usage_actor
from app.schemas.learning_paths import LearningPathPlanRequest
from app.services import learning_paths as service

router = APIRouter()


@router.post('/learning-paths/plan')
async def create_learning_path_plan(req: LearningPathPlanRequest, x_internal_key: Annotated[str, Header()]):
    verify_internal_key(x_internal_key)
    with usage_actor("learning_path", req.user_id, req.course_id):
        return await service.create_learning_path_plan(req=req)
