import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hmac import compare_digest
from typing import Annotated

import sentry_sdk
import structlog
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi_swagger_ui_theme import setup_swagger_ui_theme
from prometheus_fastapi_instrumentator import Instrumentator, metrics
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.stdlib import StdlibIntegration
from sqlalchemy.exc import SQLAlchemyError

from src.core.config import settings
from src.core.logging import configure_logging
from src.core.project import PROJECT_NAME, PROJECT_VERSION
from src.reference.api import get_reference_engine
from src.reference.api import router as reference_router
from src.reference.load import fail_interrupted_runs, failure_details

configure_logging(settings.app_env, settings.root_log_level, settings.log_dir)
if settings.sentry_dsn:
    sentry_sdk.init(
        dsn=settings.sentry_dsn.get_secret_value(),
        environment=settings.app_env,
        release=PROJECT_VERSION,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR)],
        # The SDK puts subprocess arguments into both breadcrumbs and span names.
        disabled_integrations=[StdlibIntegration],
        data_collection={
            "stack_frame_variables": False,
            "user_info": False,
            "http_bodies": [],
            "http_headers": {"request": {"mode": "off"}},
            "cookies": {"mode": "off"},
            "url_query_params": {"mode": "off"},
            "database_query_data": False,
        },
    )

log = structlog.get_logger(__name__)


def generate_operation_id(route: APIRoute) -> str:
    """Build a route's OpenAPI operation ID from its first tag and function name.

    Orval names the generated functions and hooks from these IDs, for example
    ``reference-list_states`` becomes ``useReferenceListStates``. Every route in the schema
    needs a tag. Routes left out of the schema, such as the themed ``/docs`` page, have no
    tag and use their function name, which never appears in the schema.

    Args:
        route: The route FastAPI is building an operation ID for.

    Returns:
        The operation ID, as ``<tag>-<function name>``.

    Raises:
        ValueError: if a route in the schema has no tag.
    """
    if not route.include_in_schema:
        return route.name
    if not route.tags:
        methods = ", ".join(sorted(route.methods or ()))
        message = f"Route {methods} {route.path} has no tag. Every route in the schema needs one."
        raise ValueError(message)
    return f"{route.tags[0]}-{route.name}"


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Record loads left running when the API last stopped as failed, then serve.

    A load runs inside the API, so one still ``running`` at startup was stopped partway.
    The reference engine comes from the same dependency the endpoints use, so tests can
    point it at the test database. If the reference database can't be reached, the API
    still starts and the failure is logged.

    Args:
        application: The application being started.

    Yields:
        Nothing; the API serves requests until it stops.
    """
    engine = application.dependency_overrides.get(get_reference_engine, get_reference_engine)()
    try:
        fail_interrupted_runs(engine)
    except SQLAlchemyError as error:
        log.error("interrupted_loads_not_checked", **failure_details(error))
    yield


app = FastAPI(
    title="Project Atlas",
    docs_url=None,
    generate_unique_id_function=generate_operation_id,
    lifespan=lifespan,
)
setup_swagger_ui_theme(app, docs_path="/docs")

api_v1 = APIRouter(prefix="/api/v1")
api_v1.include_router(reference_router)


@app.get("/api/health", tags=["health"])
def health_check() -> dict[str, str]:
    return {
        "status": "OK",
        "name": PROJECT_NAME,
        "version": PROJECT_VERSION,
    }


app.include_router(api_v1)


def require_metrics_token(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
    ],
) -> None:
    """Limit direct scrapes to a collector with the configured bearer token."""
    token = settings.metrics_bearer_token
    if not token:
        raise HTTPException(status_code=404)
    if credentials is None or not compare_digest(
        credentials.credentials.encode(), token.get_secret_value().encode()
    ):
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Bearer"})


instrumentator = Instrumentator(
    should_group_status_codes=False,
    excluded_handlers=[r"^/metrics$", r"^/api/health$"],
)
instrumentator.add(metrics.requests(), metrics.latency())
instrumentator.instrument(app).expose(
    app, include_in_schema=False, dependencies=[Depends(require_metrics_token)]
)
