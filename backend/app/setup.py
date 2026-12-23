import os
from typing import Annotated, Literal, Protocol, get_args

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from .auth import CurrentUser
from .db import DB, database_available, settings
from .integrations import ProviderName

router = APIRouter(tags=["Setup"])
SetupProviderName = Literal["azure_standard", "kroger", "themealdb", "ollama", "keep"]
PROVIDERS = get_args(SetupProviderName)


class ProviderCheckResult(BaseModel):
    provider: SetupProviderName
    configured: bool
    status: Literal["ok", "not_configured", "error"]
    message: str
    latency_ms: int | None = None


class ProviderHealthChecker(Protocol):
    def status(self, provider: SetupProviderName) -> ProviderCheckResult: ...

    def test(self, provider: SetupProviderName) -> ProviderCheckResult: ...


def configured(*names: str) -> bool:
    return all(os.getenv(name, "").strip() for name in names)


def enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


class DefaultProviderHealthChecker:
    def status(self, provider: SetupProviderName) -> ProviderCheckResult:
        match provider:
            case "azure_standard":
                active = enabled("AZURE_STANDARD_ENABLED")
            case "kroger":
                active = configured("KROGER_CLIENT_ID", "KROGER_CLIENT_SECRET", "KROGER_LOCATION_ID")
            case "themealdb":
                active = enabled("THEMEALDB_ENABLED")
            case "ollama":
                active = os.getenv("LLM_PROVIDER", "").strip().lower() == "ollama"
            case "keep":
                active = configured("KEEP_EMAIL", "KEEP_MASTER_TOKEN")
        return ProviderCheckResult(
            provider=provider,
            configured=active,
            status="ok" if active else "not_configured",
            message="Configured; connectivity was not checked." if active else "Provider is not configured.",
        )

    def test(self, provider: SetupProviderName) -> ProviderCheckResult:
        return self.status(provider)


def get_provider_health_checker() -> ProviderHealthChecker:
    return DefaultProviderHealthChecker()


Checker = Annotated[ProviderHealthChecker, Depends(get_provider_health_checker)]


class RuntimeConfig(BaseModel):
    google_client_id: str
    dev_auth_enabled: bool
    secure_cookies: bool
    allowed_emails_configured: bool
    default_grocery_provider: ProviderName
    features: dict[SetupProviderName, bool]


class SetupAuthStatus(BaseModel):
    google_configured: bool
    dev_auth_enabled: bool
    allowed_emails_configured: bool
    secure_cookies: bool


class SetupStatus(BaseModel):
    ready: bool
    database: Literal["ok", "error"]
    auth: SetupAuthStatus
    providers: dict[SetupProviderName, ProviderCheckResult]


@router.get("/config", response_model=RuntimeConfig, summary="Get public runtime configuration")
def runtime_config(checker: Checker):
    return RuntimeConfig(
        google_client_id=settings.google_client_id,
        dev_auth_enabled=settings.dev_auth_enabled,
        secure_cookies=settings.secure_cookies,
        allowed_emails_configured=bool(settings.allowed_email_set),
        default_grocery_provider=settings.default_grocery_provider,
        features={provider: checker.status(provider).configured for provider in PROVIDERS},
    )


@router.get("/setup/status", response_model=SetupStatus, summary="Get setup readiness")
def setup_status(db: DB, checker: Checker):
    database_ok = database_available(db)
    auth = SetupAuthStatus(
        google_configured=bool(settings.google_client_id),
        dev_auth_enabled=settings.dev_auth_enabled,
        allowed_emails_configured=bool(settings.allowed_email_set),
        secure_cookies=settings.secure_cookies,
    )
    return SetupStatus(
        ready=database_ok and (auth.google_configured or auth.dev_auth_enabled),
        database="ok" if database_ok else "error",
        auth=auth,
        providers={provider: checker.status(provider) for provider in PROVIDERS},
    )


@router.post("/setup/test/{provider}", response_model=ProviderCheckResult,
             summary="Check one integration", responses={401: {"description": "No valid session"}})
def test_provider(provider: SetupProviderName, user: CurrentUser, checker: Checker):
    return checker.test(provider)
