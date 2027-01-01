from fastapi import APIRouter

from app.interfaces.endpoints.agent_onboarding_routes import (
    owner_router as agent_onboarding_owner_router,
)
from app.interfaces.endpoints.agent_onboarding_routes import (
    public_router as agent_onboarding_public_router,
)
from app.interfaces.endpoints.capability_routes import router as capability_router
from app.interfaces.endpoints.knowbot_runtime_routes import (
    router as knowbot_runtime_router,
)
from app.interfaces.endpoints.knowfeed_status_routes import (
    router as knowfeed_status_router,
)
from app.interfaces.endpoints.mcp_intake import router as personal_intake_router
from app.interfaces.endpoints.workbench_routes import router as workbench_router
from app.interfaces.http.admin.auth import router as admin_auth_router
from app.interfaces.http.admin.diagnostics import router as admin_diagnostics_router
from app.interfaces.http.admin.environment_review import (
    router as environment_review_router,
)
from app.interfaces.http.admin.mcp_intake import router as admin_intake_router
from app.interfaces.http.admin.public_specialties import (
    router as public_specialty_router,
)
from app.interfaces.http.admin.runtime_issues import router as issues_router
from app.interfaces.http.admin.selection import router as staff_router
from app.interfaces.http.admin.special_agents import router as special_router
from app.interfaces.http.internal.center_pending import router as center_pending_router
from app.interfaces.http.internal.delivery_metrics import (
    router as delivery_metrics_router,
)
from app.interfaces.http.internal.followup import router as followup_router
from app.interfaces.http.internal.instruction_control import (
    router as instruction_control_router,
)
from app.interfaces.http.internal.library_organization import (
    router as organization_router,
)
from app.interfaces.http.internal.owner_subscriptions import (
    router as subscriptions_router,
)
from app.interfaces.http.internal.service_answers import router as answer_router
from app.interfaces.http.internal.service_functions import (
    router as service_function_router,
)
from app.interfaces.http.internal.service_handoffs import router as handoff_router
from app.interfaces.http.internal.visit_topics import router as visit_topics_router
from app.interfaces.http.internal.workshop_editor import (
    router as workshop_editor_router,
)
from app.interfaces.http.web.auth import router as web_auth_router
from app.interfaces.http.web.collaboration_rules import router as collaboration_router
from app.interfaces.http.web.cross_app import router as web_cross_app_router
from app.interfaces.http.web.interactions import router as web_interactions_router
from app.interfaces.http.web.personal_agents import router as personal_agents_router
from app.interfaces.http.web.platform_preferences import router as preferences_router
from app.interfaces.http.web.reading_drafts import router as reading_drafts_router
from app.interfaces.http.web.runtime_issues import router as reports_router
from app.interfaces.http.web.visits import router as visits_router
from app.interfaces.http.web.workbench_expert import (
    router as workbench_expert_router,
)
from app.interfaces.http.web.workbench_projects import (
    router as workbench_projects_router,
)
from app.interfaces.mcp.workbench_mcp import router as workbench_mcp_router

router = APIRouter()
router.include_router(admin_auth_router)
router.include_router(staff_router)
router.include_router(web_auth_router)
router.include_router(admin_diagnostics_router)
router.include_router(personal_intake_router)
router.include_router(admin_intake_router)
router.include_router(public_specialty_router)
router.include_router(environment_review_router)
router.include_router(delivery_metrics_router)
router.include_router(center_pending_router)
router.include_router(instruction_control_router)
router.include_router(service_function_router)
router.include_router(web_interactions_router)
router.include_router(web_cross_app_router)
router.include_router(workbench_router)
router.include_router(agent_onboarding_public_router)
router.include_router(agent_onboarding_owner_router)
router.include_router(workbench_projects_router)
router.include_router(workbench_expert_router)
router.include_router(reading_drafts_router)
router.include_router(workbench_mcp_router)
router.include_router(knowbot_runtime_router)
router.include_router(workshop_editor_router)
router.include_router(knowfeed_status_router)


router.include_router(capability_router)
router.include_router(preferences_router)
router.include_router(followup_router)
router.include_router(handoff_router)
router.include_router(answer_router)
router.include_router(organization_router)
router.include_router(visit_topics_router)
router.include_router(visits_router)
router.include_router(issues_router)
router.include_router(special_router)
router.include_router(reports_router)
router.include_router(personal_agents_router)
router.include_router(collaboration_router)
router.include_router(subscriptions_router)
