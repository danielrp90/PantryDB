from collections.abc import Iterator
from typing import Annotated, Literal

from fastapi import Depends
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)
    database_url: str = "postgresql+psycopg://pantrydb:pantrydb@localhost:5432/pantrydb"
    jwt_secret: str = Field(min_length=32)
    secure_cookies: bool = False
    google_client_id: str = ""
    dev_auth_enabled: bool = False
    cors_origins: str = "http://localhost:3000,http://localhost:5173,http://localhost:8000"
    default_grocery_provider: Literal["azure_standard", "kroger"] = "azure_standard"

    @model_validator(mode="after")
    def avoid_demo_secret_for_google(self):
        if self.google_client_id and self.jwt_secret == "pantrydb-local-demo-only-change-before-google-sign-in":
            raise ValueError("Set a new JWT_SECRET before enabling Google Sign-In.")
        return self

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip().rstrip("/") for origin in self.cors_origins.split(",")
                if origin.strip() and origin.strip() != "*"]


settings = Settings()
engine = create_engine(settings.database_url, pool_pre_ping=True)


def get_db() -> Iterator[Session]:
    with Session(engine) as db:
        yield db


DB = Annotated[Session, Depends(get_db)]
