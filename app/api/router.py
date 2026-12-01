from fastapi import APIRouter

from app.api import (
    health,
    incidents,
    investigations,
    simulated_dependencies,
    simulated_deployments,
    simulated_logs,
    simulated_metrics,
)

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(incidents.router)
api_router.include_router(investigations.incident_router)
api_router.include_router(investigations.router)
api_router.include_router(simulated_dependencies.router)
api_router.include_router(simulated_deployments.router)
api_router.include_router(simulated_logs.router)
api_router.include_router(simulated_metrics.router)
