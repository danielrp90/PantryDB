from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import APIKeyCookie
from google.auth import exceptions
from google.auth.transport import requests
from google.oauth2 import id_token
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .app_settings import MergedConfig, close_bootstrap, get_merged_config, lock_bootstrap
from .db import DB, settings
from .models import User

router = APIRouter(prefix="/auth", tags=["Authentication"])
COOKIE = "pantrydb_session"
SESSION_AGE = timedelta(days=7)
session_cookie = APIKeyCookie(name=COOKIE, auto_error=False, description="Set by either PantryDB sign-in endpoint.")


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: str
    name: str


class GoogleLogin(BaseModel):
    credential: str = Field(min_length=1, max_length=10000)


class DevLogin(BaseModel):
    account: str = Field(
        default="default",
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9._-]+$",
        description="Local demo account identifier; pass different values to test per-user isolation.",
    )
    email: str | None = Field(default=None, min_length=3, max_length=255)
    name: str | None = Field(default=None, min_length=1, max_length=255)


class AuthConfig(BaseModel):
    google_client_id: str
    dev_auth_enabled: bool


def put_user(db: DB, subject: str, email: str, name: str) -> User:
    values = dict(subject=subject, email=email, name=name)
    if db.get_bind().dialect.name == "postgresql":
        statement = insert(User).values(**values).on_conflict_do_update(
            index_elements=[User.subject], set_={"email": email, "name": name}
        ).returning(User)
        user = db.scalars(statement).one()
    else:
        user = db.scalar(select(User).where(User.subject == subject))
        if user is None:
            user = User(**values)
            db.add(user)
        else:
            user.email, user.name = email, name
    close_bootstrap(db)
    db.commit()
    return user


def set_session(response: Response, user: User) -> User:
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {"sub": str(user.id), "iat": now, "exp": now + SESSION_AGE},
        settings.jwt_secret,
        algorithm="HS256",
    )
    response.set_cookie(
        COOKIE, token, max_age=int(SESSION_AGE.total_seconds()),
        path="/api", httponly=True, secure=settings.secure_cookies, samesite="lax",
    )
    return user


def is_demo_user(user: User) -> bool:
    return user.subject == "local-demo" or user.subject.startswith("local-demo:")


def current_user(db: DB, token: Annotated[str | None, Depends(session_cookie)]) -> User:
    if token:
        try:
            claims = jwt.decode(
                token, settings.jwt_secret, algorithms=["HS256"],
                options={"require": ["sub", "iat", "exp"]},
            )
            user = db.get(User, int(claims["sub"]))
            if user:
                config = get_merged_config(db)
                if is_demo_user(user):
                    if config.dev_auth_enabled:
                        return user
                elif email_allowed(user.email, config):
                    return user
        except (jwt.InvalidTokenError, ValueError):
            pass
    raise HTTPException(401, "Sign in to continue.")


CurrentUser = Annotated[User, Depends(current_user)]


def email_allowed(email: str, config: MergedConfig) -> bool:
    allowed = config.allowed_email_set
    return not allowed or email.strip().lower() in allowed


@router.get("/config", response_model=AuthConfig, summary="Get available sign-in methods")
def config(db: DB):
    config = get_merged_config(db, allow_unavailable=True)
    return {
        "google_client_id": config.google_client_id,
        "dev_auth_enabled": config.dev_auth_enabled,
    }


@router.post("/google", response_model=UserOut, summary="Sign in with a Google ID token",
             responses={401: {"description": "Invalid or unverified Google identity"},
                        403: {"description": "Google account is not permitted"},
                        503: {"description": "Google Sign-In is not configured"}})
def google_login(payload: GoogleLogin, response: Response, db: DB):
    config = get_merged_config(db)
    if not config.google_client_id:
        raise HTTPException(503, "Google Sign-In is not configured.")
    try:
        claims = id_token.verify_oauth2_token(
            payload.credential, requests.Request(), config.google_client_id
        )
    except exceptions.TransportError as exc:
        raise HTTPException(502, "Google Sign-In is temporarily unavailable.") from exc
    except (ValueError, exceptions.GoogleAuthError) as exc:
        raise HTTPException(401, "Invalid Google credential.") from exc
    if claims.get("email_verified") is not True or not claims.get("sub") or not claims.get("email"):
        raise HTTPException(401, "Google account email could not be verified.")
    # Bootstrap may have replaced the settings while Google was verifying the token.
    db.rollback()
    lock_bootstrap(db)
    audience, config = config.google_client_id, get_merged_config(db)
    if config.google_client_id != audience:
        raise HTTPException(401, "Sign-in settings changed. Reload and try again.")
    if not email_allowed(claims["email"], config):
        raise HTTPException(403, "This Google account is not allowed to sign in.")
    name = claims.get("name") or claims["email"]
    user = put_user(db, f"google:{claims['sub']}", claims["email"], name[:255])
    return set_session(response, user)


@router.post("/dev-login", response_model=UserOut, summary="Sign in as a local demo user",
             responses={404: {"description": "Demo sign-in is disabled"}})
def dev_login(response: Response, db: DB, payload: DevLogin | None = None):
    if not settings.dev_auth_enabled:
        raise HTTPException(404, "Local demo authentication is disabled.")
    lock_bootstrap(db)
    if not get_merged_config(db).dev_auth_enabled:
        raise HTTPException(404, "Local demo authentication is disabled.")
    account = payload.account.lower() if payload else "default"
    if account == "default":
        subject = "local-demo"
        default_email = "demo@pantrydb.local"
        default_name = "Local Demo User"
    else:
        subject = f"local-demo:{account}"
        default_email = f"{account}@pantrydb.local"
        default_name = f"Local Demo ({account})"
    email = payload.email if payload and payload.email else default_email
    name = payload.name if payload and payload.name else default_name
    return set_session(response, put_user(db, subject, email, name))


@router.get("/me", response_model=UserOut, summary="Get the signed-in user",
            responses={401: {"description": "No valid session"}})
def me(user: CurrentUser):
    return user


@router.post("/logout", status_code=204, summary="Clear the PantryDB session cookie")
def logout():
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, path="/api", httponly=True, secure=settings.secure_cookies, samesite="lax")
    return response
