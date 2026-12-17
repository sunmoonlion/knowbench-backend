"""Exercise both sides of the author’s confirmation in isolated trials."""

from app.domain.workbench.formal_method_execution_generated import TrialModelReview


async def approve_models(service, request, choices=None):
    preview = await service.preview_models(
        TrialModelReview(request=request, choices=choices or {}), caller="knowlab"
    )
    assert preview.approval and not preview.issues, preview.issues
    return request.model_copy(
        update={
            "execution": request.execution.model_copy(
                update={"models": preview.approval}
            )
        }
    )
