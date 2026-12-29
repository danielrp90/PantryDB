import logging
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import (
    auth, azure_cart, azure_standard, gmail_receipts, google_tasks, items, keep, photo_scan, planner, recipes, setup,
    suggestions, walmart_cart,
)
from .db import DB, database_available, settings
from .grocery_providers import configured_grocery_providers
from .integrations import get_grocery_providers, get_keep_client, get_llm_provider, get_recipe_provider
from .provider_health import configured_provider_health_checker
from .themealdb import configured_recipe_provider

app = FastAPI(
    title="PantryDB API", version="1.0.0",
    description=(
        "Local API for pantry inventory, shopping, and meal planning. "
        "Sign in with a Google ID token (or the local demo endpoint) to receive the "
        "HTTP-only session cookie. Send credentials with subsequent requests."
    ),
)
app.dependency_overrides[get_grocery_providers] = configured_grocery_providers
app.dependency_overrides[get_keep_client] = keep.configured_keep_client
app.dependency_overrides[get_llm_provider] = suggestions.configured_llm_provider
app.dependency_overrides[get_recipe_provider] = configured_recipe_provider
app.dependency_overrides[setup.get_provider_health_checker] = configured_provider_health_checker
app.dependency_overrides[setup.get_azure_account_check] = lambda: azure_standard.check_account
for router in (
    auth.router, items.router, photo_scan.router, keep.router, recipes.router, planner.router, setup.router,
    suggestions.router, google_tasks.router, azure_standard.router, azure_cart.router,
    gmail_receipts.router, walmart_cart.router,
):
    app.include_router(router, prefix="/api")


GMAIL_CALLBACK_PATH = "/api/integrations/gmail/oauth/callback"


class GmailCallbackLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5 and isinstance(record.args[2], str):
            path = record.args[2].partition("?")[0]
            if path.rstrip("/") == GMAIL_CALLBACK_PATH:
                record.args = (*record.args[:2], path, *record.args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(GmailCallbackLogFilter())


@app.middleware("http")
async def reject_cross_origin_writes(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin:
        if origin not in settings.allowed_origins:
            return JSONResponse({"detail": "Cross-origin writes are not allowed."}, status_code=403)
    response = await call_next(request)
    if request.url.path.rstrip("/") == GMAIL_CALLBACK_PATH:
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


app.add_middleware(
    CORSMiddleware, allow_origins=settings.allowed_origins, allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
    allow_headers=["Content-Type"],
)


@app.get("/api/docs", include_in_schema=False)
def proxied_docs():
    return get_swagger_ui_html(openapi_url="/api/openapi.json", title="PantryDB API – Swagger UI")


@app.get("/api/openapi.json", include_in_schema=False)
def proxied_schema():
    return app.openapi()


class HealthOut(BaseModel):
    status: Literal["ok"]


@app.get("/api/health", tags=["Health"], response_model=HealthOut, summary="Check database connectivity")
def health(db: DB):
    if not database_available(db):
        raise HTTPException(503, "Database unavailable.")
    return {"status": "ok"}
