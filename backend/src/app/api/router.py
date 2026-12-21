from fastapi import APIRouter

from app.api.routes.account_center import router as account_center_router
from app.api.routes.auth_dev import router as auth_dev_router
from app.api.routes.auth_email import router as auth_email_router
from app.api.routes.auth_instagram import router as auth_instagram_router
from app.api.routes.auth_sessions import router as auth_sessions_router
from app.api.routes.canonical_reads import router as canonical_reads_router
from app.api.routes.content_briefs import router as content_briefs_router
from app.api.routes.content_intelligence_context import (
    router as content_intelligence_context_router,
)
from app.api.routes.content_media_assets import router as content_media_assets_router
from app.api.routes.content_metrics import router as content_metrics_router
from app.api.routes.content_transcripts import router as content_transcripts_router
from app.api.routes.content_visual_observations import router as content_visual_observations_router
from app.api.routes.creator_accounts import router as creator_accounts_router
from app.api.routes.creator_studio import router as creator_studio_router
from app.api.routes.decisions import router as decisions_router
from app.api.routes.health import router as health_router
from app.api.routes.onboarding import router as onboarding_router
from app.api.routes.outcome_learnings import router as outcome_learnings_router
from app.api.routes.performance_evidence import (
    creator_router as creator_performance_evidence_router,
)
from app.api.routes.performance_evidence import router as performance_evidence_router
from app.api.routes.recent_import import router as recent_import_router
from app.api.routes.recommendations import router as recommendations_router
from app.api.routes.social_account_content import router as social_account_content_router
from app.api.routes.social_connections import router as social_connections_router
from app.api.routes.strategy_proposals import router as strategy_proposals_router
from app.api.routes.trends import router as trends_router
from app.api.routes.workspace import router as workspace_router

api_router = APIRouter()
api_router.include_router(account_center_router)
api_router.include_router(recommendations_router)
api_router.include_router(auth_instagram_router)
api_router.include_router(auth_dev_router)
api_router.include_router(workspace_router)
api_router.include_router(creator_studio_router)
api_router.include_router(trends_router)
api_router.include_router(auth_email_router)
api_router.include_router(onboarding_router)
api_router.include_router(auth_sessions_router)
api_router.include_router(health_router)
api_router.include_router(recent_import_router)
api_router.include_router(social_connections_router)
api_router.include_router(social_account_content_router)
api_router.include_router(content_metrics_router)
api_router.include_router(content_media_assets_router)
api_router.include_router(content_transcripts_router)
api_router.include_router(content_visual_observations_router)
api_router.include_router(content_briefs_router)
api_router.include_router(content_intelligence_context_router)
api_router.include_router(outcome_learnings_router)
api_router.include_router(strategy_proposals_router)
api_router.include_router(canonical_reads_router)
api_router.include_router(performance_evidence_router)
api_router.include_router(creator_performance_evidence_router)
api_router.include_router(decisions_router)
api_router.include_router(creator_accounts_router)
