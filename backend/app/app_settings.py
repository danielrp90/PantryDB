from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
import os
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .db import settings
from .llm_provider import HOSTED_PROVIDERS, LlmConfig, hosted_provider_configured
from .models import AppSetting, User

SetupProviderName = Literal[
    "azure_standard", "kroger", "whole_foods", "themealdb", "ollama", "keep", "google_tasks", "ai_vision",
]
SECRET_KEYS = frozenset({
    "kroger_client_id", "kroger_client_secret", "keep_email", "keep_master_token", "google_client_secret",
    "llm_api_key",
})
BOOTSTRAP_LOCK = "bootstrap_completed"


def is_store_id(value: str) -> bool:
    # Whole Foods answers store 0 with its fallback store's results.
    return value.isascii() and value.isdigit() and len(value) <= 10 and int(value) > 0


def _fernet() -> Fernet:
    source = os.getenv("CONFIG_ENCRYPTION_KEY", "").strip() or settings.jwt_secret
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"PantryDB app_settings v1",
    ).derive(source.encode())
    return Fernet(urlsafe_b64encode(key))


def encrypt_value(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt_value(ciphertext: str) -> str:
    return _fernet().decrypt(ciphertext.encode()).decode()


@dataclass(frozen=True)
class MergedConfig:
    google_client_id: str
    allowed_emails: str = field(repr=False)
    dev_auth_enabled: bool
    kroger_client_id: str = field(repr=False)
    kroger_client_secret: str = field(repr=False)
    kroger_location_id: str
    kroger_fulfillment: str
    keep_email: str = field(repr=False)
    keep_master_token: str = field(repr=False)
    azure_standard_enabled: bool
    themealdb_enabled: bool
    kroger_enabled: bool
    keep_enabled: bool
    ollama_enabled: bool
    llm_provider: str
    llm_base_url: str
    llm_model: str
    llm_api_key: str = field(repr=False)
    google_client_secret: str = field(repr=False)
    google_tasks_enabled: bool
    whole_foods_store_id: str
    whole_foods_enabled: bool

    @property
    def allowed_email_set(self) -> set[str]:
        return {email.strip().lower() for email in self.allowed_emails.split(",") if email.strip()}

    @property
    def kroger_config(self) -> tuple[str, str, str, str]:
        return self.kroger_client_id, self.kroger_client_secret, self.kroger_location_id, self.kroger_fulfillment

    @property
    def ai_vision_enabled(self) -> bool:
        if self.llm_provider == "ollama":
            return self.ollama_enabled
        return hosted_provider_configured(self.llm_provider, self.llm_base_url, self.llm_api_key)

    def llm_config(self) -> LlmConfig:
        return LlmConfig(
            provider=self.llm_provider, base_url=self.llm_base_url, model=self.llm_model,
            api_key=self.llm_api_key, timeout=float(os.getenv("LLM_TIMEOUT", str(LlmConfig.timeout))),
            web_policy=True,
        )

    def is_provider_configured(self, provider: SetupProviderName) -> bool:
        match provider:
            case "azure_standard":
                return self.azure_standard_enabled
            case "themealdb":
                return self.themealdb_enabled
            case "kroger":
                return self.kroger_enabled and all(self.kroger_config[:3])
            case "whole_foods":
                return self.whole_foods_enabled and is_store_id(self.whole_foods_store_id)
            case "keep":
                return self.keep_enabled and bool(self.keep_email and self.keep_master_token)
            case "ollama":
                return self.ollama_enabled
            case "google_tasks":
                return self.google_tasks_enabled and bool(self.google_client_id and self.google_client_secret)
            case "ai_vision":
                return self.ai_vision_enabled


def _stored_values(db: Session, allow_unavailable: bool) -> dict[str, str]:
    try:
        rows = db.execute(select(AppSetting)).scalars().all()
    except SQLAlchemyError:
        if not allow_unavailable:
            raise HTTPException(503, "Application settings are unavailable.") from None
        if isinstance(db, Session):
            db.rollback()
        return {}

    values = {}
    for row in rows:
        if row.key in SECRET_KEYS:
            try:
                values[row.key] = decrypt_value(row.value) if row.value else ""
            except (InvalidToken, UnicodeError):
                values[row.key] = ""
        else:
            values[row.key] = row.value
    return values


def google_client_id_default() -> str:
    return os.getenv("GOOGLE_CLIENT_ID", settings.google_client_id).strip()


def get_merged_config(db: Session | None = None, *, allow_unavailable: bool = False) -> MergedConfig:
    rows = _stored_values(db, allow_unavailable) if db is not None else {}

    def value(key: str, default: str = "") -> str:
        return rows.get(key, os.getenv(key.upper(), default)).strip()

    def flag(key: str, default: bool = False) -> bool:
        raw = rows.get(key, os.getenv(key.upper(), "")).strip().lower()
        return raw in {"1", "true", "yes", "on"} if raw or key in rows else default

    google_client_id = rows.get("google_client_id", google_client_id_default())
    kroger_id, kroger_secret, location = (value(f"kroger_{key}") for key in ("client_id", "client_secret", "location_id"))
    keep_email, keep_token = value("keep_email"), value("keep_master_token")
    google_client_secret = value("google_client_secret")
    env_provider = os.getenv("LLM_PROVIDER", "").strip().lower()
    llm_provider = rows.get("llm_provider", env_provider).strip().lower()
    whole_foods_store_id = value("whole_foods_store_id")
    ollama_enabled = flag("ollama_enabled", llm_provider == "ollama")
    legacy_ollama = "ollama_enabled" in rows and "llm_provider" not in rows
    if llm_provider not in HOSTED_PROVIDERS:
        llm_provider = "ollama" if ollama_enabled else ("" if llm_provider == "ollama" else llm_provider)
    use_stored_llm_values = not (legacy_ollama and llm_provider == "ollama" and env_provider != "ollama")

    def llm_value(key: str) -> str:
        stored = rows.get(f"llm_{key}") if use_stored_llm_values else None
        if stored or (key == "api_key" and stored is not None):
            return stored.strip()
        if llm_provider == "ollama" and key != "api_key":
            override = os.getenv(f"OLLAMA_{key.upper()}", "").strip()
            if override:
                return override
        if not llm_provider or env_provider != llm_provider:
            return ""
        return os.getenv(f"LLM_{key.upper()}", "").strip()

    return MergedConfig(
        google_client_id=google_client_id,
        allowed_emails=value("allowed_emails", settings.allowed_emails),
        dev_auth_enabled=settings.dev_auth_enabled and not google_client_id,
        kroger_client_id=kroger_id,
        kroger_client_secret=kroger_secret,
        kroger_location_id=location,
        kroger_fulfillment=value("kroger_fulfillment"),
        keep_email=keep_email,
        keep_master_token=keep_token,
        azure_standard_enabled=flag("azure_standard_enabled"),
        themealdb_enabled=flag("themealdb_enabled"),
        kroger_enabled=flag("kroger_enabled", bool(kroger_id and kroger_secret and location)),
        keep_enabled=flag("keep_enabled", bool(keep_email and keep_token)),
        ollama_enabled=ollama_enabled,
        llm_provider=llm_provider,
        llm_base_url=llm_value("base_url"),
        llm_model=llm_value("model"),
        llm_api_key=llm_value("api_key"),
        google_client_secret=google_client_secret,
        google_tasks_enabled=flag("google_tasks_enabled", bool(google_client_id and google_client_secret)),
        whole_foods_store_id=whole_foods_store_id,
        whole_foods_enabled=flag("whole_foods_enabled", bool(whole_foods_store_id)),
    )


def is_bootstrap_available(db: Session) -> bool:
    if settings.dev_auth_enabled or google_client_id_default():
        return False
    try:
        lock = db.execute(select(AppSetting.key).where(AppSetting.key == BOOTSTRAP_LOCK)).first()
        return lock is None and db.execute(select(User.id).limit(1)).first() is None
    except SQLAlchemyError:
        if isinstance(db, Session):
            db.rollback()
        return False


def _insert(db: Session):
    return postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert


def close_bootstrap(db: Session) -> None:
    statement = _insert(db)(AppSetting).values(key=BOOTSTRAP_LOCK, value="true", is_secret=False)
    db.execute(statement.on_conflict_do_nothing(index_elements=[AppSetting.key]))


def lock_bootstrap(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        # Serialize sign-in settings claims with each other and with user creation until the transaction commits.
        db.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))


def claim_bootstrap(db: Session, updates: dict[str, str]) -> bool:
    if settings.dev_auth_enabled or google_client_id_default():
        return False
    lock_bootstrap(db)
    if not is_bootstrap_available(db):
        return False
    save_settings(db, updates)
    return True


def lock_credential_writes(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("LOCK TABLE app_settings IN SHARE ROW EXCLUSIVE MODE"))


def save_settings(db: Session, updates: dict[str, str | bool | None]) -> None:
    for key, raw in sorted(updates.items()):
        value = str(raw).lower() if isinstance(raw, bool) else (raw or "").strip()
        secret = key in SECRET_KEYS
        statement = _insert(db)(AppSetting).values(
            key=key, value=encrypt_value(value) if secret and value else value, is_secret=secret,
        )
        db.execute(statement.on_conflict_do_update(
            index_elements=[AppSetting.key],
            set_={"value": statement.excluded.value, "updated_at": func.now(), "is_secret": secret},
        ))


def mask_secret(value: str) -> str | None:
    if not value:
        return None
    return "••••" + value[-4:] if len(value) > 6 else "••••"
