import re
from time import monotonic
from typing import Annotated, Callable, Literal, Protocol, get_args

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr, StringConstraints, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .app_settings import (
    MergedConfig, SetupProviderName, claim_bootstrap, get_merged_config, is_bootstrap_available,
    is_store_id, lock_credential_writes, mask_secret, save_settings,
)
from .auth import CurrentUser, is_demo_user
from .db import DB, database_available, settings
from .integrations import IntegrationUnavailable, ProviderName
from .keep_worker import run_keep_exchange
from .llm_provider import (
    HOSTED_PROVIDERS, VISION_PRESETS, resolve_llm_addresses, valid_llm_base_url, validate_llm_url,
)
from .models import User

router = APIRouter(tags=["Setup"])
PROVIDERS = get_args(SetupProviderName)
GOOGLE_CLIENT_ID = re.compile(r"[A-Za-z0-9._-]+\.apps\.googleusercontent\.com")
SettingText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=8192)]


class PrivateInputRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validate(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                return JSONResponse(status_code=422, content={"detail": [
                    {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
                    for error in exc.errors()
                ]})

        return validate


credentials_router = APIRouter(tags=["Setup"], route_class=PrivateInputRoute)


class ProviderCheckResult(BaseModel):
    provider: SetupProviderName
    configured: bool
    status: Literal["ok", "not_configured", "error"]
    message: str
    latency_ms: int | None = None


AccountStatus = Literal["signed_in", "session_expired", "not_signed_in", "unverified"]
# The last argument is the monotonic deadline shared with the provider probe.
AccountCheck = Callable[[Session, int, float], tuple[AccountStatus, str]]
CHECK_TIMEOUT = 5.0


class AzureStandardCheckResult(ProviderCheckResult):
    account_status: AccountStatus
    account_message: str


class ProviderHealthChecker(Protocol):
    def status(self, provider: SetupProviderName) -> ProviderCheckResult: ...

    def test(self, provider: SetupProviderName) -> ProviderCheckResult: ...


class DefaultProviderHealthChecker:
    def __init__(self, config: MergedConfig | None = None):
        self._config = config

    @property
    def config(self) -> MergedConfig:
        return self._config if self._config is not None else get_merged_config()

    def status(self, provider: SetupProviderName) -> ProviderCheckResult:
        active = self.config.is_provider_configured(provider)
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


def get_azure_account_check() -> AccountCheck | None:
    return None


AzureAccountCheck = Annotated[AccountCheck | None, Depends(get_azure_account_check)]


class RuntimeConfig(BaseModel):
    google_client_id: str
    bootstrap_available: bool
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


class BootstrapIn(BaseModel):
    google_client_id: SettingText
    allowed_emails: SettingText = ""

    @field_validator("google_client_id")
    @classmethod
    def validate_google_client_id(cls, value: str) -> str:
        if not GOOGLE_CLIENT_ID.fullmatch(value):
            raise ValueError("Use a Google client ID ending in .apps.googleusercontent.com.")
        return value


class BootstrapOut(BaseModel):
    google_client_id: str
    allowed_emails_configured: bool
    bootstrap_available: Literal[True] = True


class CredentialsIn(BaseModel):
    google_client_id: SettingText | None = None
    allowed_emails: SettingText | None = None
    kroger_client_id: SettingText | None = None
    kroger_client_secret: SettingText | None = None
    kroger_location_id: SettingText | None = None
    keep_email: SettingText | None = None
    keep_master_token: SettingText | None = None
    azure_standard_enabled: bool | None = None
    themealdb_enabled: bool | None = None
    kroger_enabled: bool | None = None
    keep_enabled: bool | None = None
    ollama_enabled: bool | None = None
    llm_provider: Literal["", "gemini", "groq", "openrouter", "openai_compatible", "ollama"] | None = None
    llm_base_url: SettingText | None = None
    llm_model: SettingText | None = None
    llm_api_key: SettingText | None = None
    google_client_secret: SettingText | None = None
    google_tasks_enabled: bool | None = None
    whole_foods_store_id: SettingText | None = None
    whole_foods_enabled: bool | None = None

    @field_validator("llm_base_url")
    @classmethod
    def validate_llm_base_url(cls, value: str | None) -> str | None:
        if value and not valid_llm_base_url(value):
            raise ValueError("Enter an HTTP or HTTPS API base URL without credentials, query, or fragment.")
        return value

    @field_validator("whole_foods_store_id")
    @classmethod
    def validate_whole_foods_store_id(cls, value: str | None) -> str | None:
        if value and not is_store_id(value):
            raise ValueError("Use the numeric, nonzero Whole Foods store ID.")
        return value

    @field_validator("google_client_id")
    @classmethod
    def validate_google_client_id(cls, value: str | None) -> str | None:
        return BootstrapIn.validate_google_client_id(value) if value else value


class KeepExchangeIn(BaseModel):
    email: SettingText = Field(min_length=1)
    oauth_token: SecretStr = Field(max_length=8192)

    @field_validator("oauth_token")
    @classmethod
    def validate_oauth_token(cls, value: SecretStr) -> SecretStr:
        token = value.get_secret_value().rstrip()
        if not token.startswith("oauth2_4/") or token == "oauth2_4/":
            raise ValueError("Enter a complete oauth2_4/ sign-in token.")
        return SecretStr(token)


class CredentialStatus(BaseModel):
    configured: bool
    hint: str | None = None


class AiPresetOut(BaseModel):
    id: str
    label: str
    base_url: str
    default_model: str
    requires_api_key: bool
    docs_url: str


class CredentialsOut(BaseModel):
    google_client_id: str
    allowed_emails_configured: bool
    allowed_emails_count: int
    kroger_location_id: str
    whole_foods_store_id: str
    kroger_client_id: CredentialStatus
    kroger_client_secret: CredentialStatus
    keep_email: CredentialStatus
    keep_master_token: CredentialStatus
    google_client_secret: CredentialStatus
    llm_provider: str
    llm_base_url: str
    llm_model: str
    llm_api_key: CredentialStatus
    ai_presets: list[AiPresetOut]
    toggles: dict[SetupProviderName, bool]


def credentials_status(config: MergedConfig) -> CredentialsOut:
    def masked(value: str) -> CredentialStatus:
        return CredentialStatus(configured=bool(value), hint=mask_secret(value))

    allowed = config.allowed_email_set
    return CredentialsOut(
        google_client_id=config.google_client_id,
        allowed_emails_configured=bool(allowed),
        allowed_emails_count=len(allowed),
        kroger_location_id=config.kroger_location_id,
        whole_foods_store_id=config.whole_foods_store_id,
        kroger_client_id=masked(config.kroger_client_id),
        kroger_client_secret=masked(config.kroger_client_secret),
        keep_email=masked(config.keep_email),
        keep_master_token=masked(config.keep_master_token),
        google_client_secret=masked(config.google_client_secret),
        llm_provider=config.llm_provider,
        llm_base_url=config.llm_base_url,
        llm_model=config.llm_model,
        llm_api_key=masked(config.llm_api_key),
        ai_presets=[AiPresetOut.model_validate(preset, from_attributes=True) for preset in VISION_PRESETS.values()],
        toggles={provider: getattr(config, f"{provider}_enabled") for provider in PROVIDERS},
    )


@router.get("/config", response_model=RuntimeConfig, summary="Get public runtime configuration")
def runtime_config(db: DB, checker: Checker):
    config = get_merged_config(db, allow_unavailable=True)
    return RuntimeConfig(
        google_client_id=config.google_client_id,
        bootstrap_available=is_bootstrap_available(db),
        dev_auth_enabled=config.dev_auth_enabled,
        secure_cookies=settings.secure_cookies,
        allowed_emails_configured=bool(config.allowed_email_set),
        default_grocery_provider=settings.default_grocery_provider,
        features={provider: checker.status(provider).configured for provider in PROVIDERS},
    )


@router.get("/setup/status", response_model=SetupStatus, summary="Get setup readiness")
def setup_status(db: DB, checker: Checker):
    database_ok = database_available(db)
    config = get_merged_config(db if database_ok else None, allow_unavailable=True)
    auth = SetupAuthStatus(
        google_configured=bool(config.google_client_id),
        dev_auth_enabled=config.dev_auth_enabled,
        allowed_emails_configured=bool(config.allowed_email_set),
        secure_cookies=settings.secure_cookies,
    )
    return SetupStatus(
        ready=database_ok and (auth.google_configured or auth.dev_auth_enabled),
        database="ok" if database_ok else "error",
        auth=auth,
        providers={provider: checker.status(provider) for provider in PROVIDERS},
    )


@router.post("/setup/test/{provider}", response_model=AzureStandardCheckResult | ProviderCheckResult,
             summary="Check one integration", responses={401: {"description": "No valid session"}})
def test_provider(provider: SetupProviderName, db: DB, user: CurrentUser, checker: Checker,
                  account_check: AzureAccountCheck):
    deadline = monotonic() + CHECK_TIMEOUT
    result = checker.test(provider)
    if provider != "azure_standard" or account_check is None:
        return result
    account_status, account_message = account_check(db, user.id, deadline)
    return AzureStandardCheckResult(
        **result.model_dump(), account_status=account_status, account_message=account_message,
    )


@credentials_router.post("/setup/bootstrap", response_model=BootstrapOut, summary="Configure first-run sign-in")
def bootstrap(payload: BootstrapIn, db: DB):
    if not claim_bootstrap(db, payload.model_dump(exclude_unset=True)):
        raise HTTPException(409, "Initial setup has already been completed.")
    db.commit()
    config = get_merged_config(db)
    return BootstrapOut(
        google_client_id=config.google_client_id,
        allowed_emails_configured=bool(config.allowed_email_set),
    )


@credentials_router.get("/setup/credentials", response_model=CredentialsOut, summary="Get credential status")
def read_credentials(db: DB, user: CurrentUser):
    return credentials_status(get_merged_config(db))


def require_credential_writer(db: Session, user: User, updates: dict[str, str | bool | None]) -> MergedConfig:
    config = get_merged_config(db)
    if is_demo_user(user):
        if not config.dev_auth_enabled or {"google_client_id", "allowed_emails"}.intersection(updates):
            raise HTTPException(403, "Demo accounts cannot manage sign-in settings.")
    else:
        allowed = config.allowed_email_set
        can_write = user.email.strip().lower() in allowed if allowed else user.id == db.scalar(
            select(func.min(User.id)).where(
                User.subject != "local-demo",
                ~User.subject.like("local-demo:%"),
            )
        )
        if not can_write:
            raise HTTPException(403, "This account cannot manage installation credentials.")
    return config


@credentials_router.put("/setup/credentials", response_model=CredentialsOut, summary="Update credentials")
def update_credentials(payload: CredentialsIn, db: DB, user: CurrentUser):
    updates = payload.model_dump(exclude_unset=True)
    lock_credential_writes(db)
    config = require_credential_writer(db, user, updates)
    if "llm_provider" in updates:
        target_provider = updates["llm_provider"] or ""
        if (target_provider in HOSTED_PROVIDERS or not target_provider) and updates.get("ollama_enabled") is not True:
            updates["ollama_enabled"] = False
        if target_provider != config.llm_provider:
            for key in ("llm_base_url", "llm_model", "llm_api_key"):
                updates.setdefault(key, "")
    elif updates.get("ollama_enabled") is True and config.llm_provider not in HOSTED_PROVIDERS:
        target_provider = "ollama"
    else:
        target_provider = config.llm_provider
    if "llm_base_url" in updates:
        base_url = updates["llm_base_url"] or ""
        preset = VISION_PRESETS.get(target_provider)
        default_url = preset.base_url if preset and target_provider == config.llm_provider else ""
        if (base_url or default_url).rstrip("/") != (config.llm_base_url or default_url).rstrip("/"):
            updates.setdefault("llm_api_key", "")
        if base_url:
            try:
                validate_llm_url(target_provider, base_url)
                if target_provider not in VISION_PRESETS:
                    resolve_llm_addresses(target_provider, httpx.URL(base_url))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
    save_settings(db, updates)
    if target_provider == "openai_compatible" and {"llm_provider", "llm_base_url"}.intersection(updates):
        # Validate what would take effect, including the environment fallback for a blank value.
        db.expire_all()
        base_url = get_merged_config(db).llm_base_url
        try:
            validate_llm_url(target_provider, base_url)
        except ValueError:
            raise HTTPException(422, "Custom OpenAI-compatible servers require a public HTTPS base URL.") from None
        if not updates.get("llm_base_url"):
            try:
                resolve_llm_addresses(target_provider, httpx.URL(base_url))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
    db.commit()
    return credentials_status(get_merged_config(db))


@credentials_router.post(
    "/setup/keep/exchange", response_model=CredentialsOut, summary="Exchange a Google Keep OAuth token",
    responses={
        401: {"description": "No valid session"},
        403: {"description": "Cannot manage installation credentials"},
        502: {"description": "Google Keep token exchange failed"},
    },
)
def exchange_keep_token(payload: KeepExchangeIn, db: DB, user: CurrentUser):
    updates: dict[str, str | bool | None] = {"keep_email": payload.email, "keep_enabled": True}
    require_credential_writer(db, user, updates)
    db.rollback()
    try:
        updates["keep_master_token"] = run_keep_exchange(payload.email, payload.oauth_token.get_secret_value())
    except IntegrationUnavailable as exc:
        raise HTTPException(502, str(exc)) from None
    lock_credential_writes(db)
    require_credential_writer(db, user, updates)
    save_settings(db, updates)
    db.commit()
    return credentials_status(get_merged_config(db))


router.include_router(credentials_router)
