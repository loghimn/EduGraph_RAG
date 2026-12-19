from fastapi import APIRouter, Header, HTTPException

from app.core.internal_auth import verify_internal_key
from app.services import knowledge_graph as service

router = APIRouter()


@router.get("/courses/{course_id}/knowledge-graph")
async def get_knowledge_graph(
    course_id: str,
    x_internal_key: str = Header(...),
):
    verify_internal_key(x_internal_key)

    return await service.course_graph(course_id)


@router.get("/courses/{course_id}/knowledge-graph/concepts/{concept_id}")
async def get_knowledge_graph_concept_detail(
    course_id: str,
    concept_id: str,
    x_internal_key: str = Header(...),
):
    verify_internal_key(x_internal_key)

    concept = await service.concept_detail(course_id, concept_id)
    if concept is None:
        raise HTTPException(status_code=404, detail="Concept not found in course")
    return concept
