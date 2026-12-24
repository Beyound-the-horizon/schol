"""AI scholarship guidance routes mounted onto the primary FastAPI app.

Wraps the non-colliding endpoints from ``ai.router`` (omitting ``/scholarships``
and ``/scholarships/{scholarship_id}``, which are owned by ``api.routers.scholarships``).
Service imports are deferred so the main API stays importable when optional AI
dependencies or database/LLM credentials are not configured.
"""

from fastapi import APIRouter, HTTPException, Query, status

from ai.schemas import GuidancePreviewRequest, ScholarshipGuidance

router = APIRouter(prefix="", tags=["Scholarship AI Intelligence"])


@router.get(
    "/scholarships/{scholarship_id}/guidance",
    response_model=ScholarshipGuidance,
    summary="Get AI application guidance & nested apply URL",
    description=(
        "Returns actionable AI-powered application intelligence for a scholarship, "
        "including nested apply URLs, application pattern, phased roadmap, timeline "
        "estimates, and essay requirements."
    ),
)
def get_guidance(
    scholarship_id: int,
    refresh: bool = Query(
        default=False,
        description="Force re-running Gemini AI analysis and updating the database cache",
    ),
) -> ScholarshipGuidance:
    try:
        from ai.services.guidance_service import get_or_create_guidance
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"AI guidance service dependencies are unavailable: {exc}",
        ) from exc

    guidance = get_or_create_guidance(scholarship_id=scholarship_id, force_refresh=refresh)
    if not guidance:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scholarship with ID {scholarship_id} not found.",
        )
    return guidance


@router.post(
    "/guidance/preview",
    response_model=ScholarshipGuidance,
    summary="Preview AI guidance on custom scholarship data",
    description="Analyze arbitrary scholarship information on the fly without saving to the permanent database.",
)
def preview_guidance(request: GuidancePreviewRequest) -> ScholarshipGuidance:
    try:
        from ai.services.analyzer import generate_scholarship_guidance
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"AI guidance service dependencies are unavailable: {exc}",
        ) from exc

    try:
        raw_dict = request.model_dump()
        raw_dict["id"] = 0
        raw_dict["name"] = request.scholarship_name
        return generate_scholarship_guidance(raw_dict)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate preview guidance: {exc}",
        ) from exc
