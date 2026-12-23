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


def current_user(db: DB, token: Annotated[str | None, Depends(session_cookie)]) -> User:
    if token:
        try:
            claims = jwt.decode(
                token, settings.jwt_secret, algorithms=["HS256"],
                options={"require": ["sub", "iat", "exp"]},
            )
            user = db.get(User, int(claims["sub"]))
            if user and (user.subject != "local-demo" or settings.dev_auth_enabled):
                return user
        except (jwt.InvalidTokenError, ValueError):
            pass
    raise HTTPException(401, "Sign in to continue.")


CurrentUser = Annotated[User, Depends(current_user)]


@router.get("/config", response_model=AuthConfig, summary="Get available sign-in methods")
def config():
    return {
        "google_client_id": settings.google_client_id,
        "dev_auth_enabled": settings.dev_auth_enabled,
    }


@router.post("/google", response_model=UserOut, summary="Sign in with a Google ID token",
             responses={401: {"description": "Invalid or unverified Google identity"},
                        503: {"description": "Google Sign-In is not configured"}})
def google_login(payload: GoogleLogin, response: Response, db: DB):
    if not settings.google_client_id:
        raise HTTPException(503, "Google Sign-In is not configured.")
    try:
        claims = id_token.verify_oauth2_token(
            payload.credential, requests.Request(), settings.google_client_id
        )
    except exceptions.TransportError as exc:
        raise HTTPException(502, "Google Sign-In is temporarily unavailable.") from exc
    except (ValueError, exceptions.GoogleAuthError) as exc:
        raise HTTPException(401, "Invalid Google credential.") from exc
    if claims.get("email_verified") is not True or not claims.get("sub") or not claims.get("email"):
        raise HTTPException(401, "Google account email could not be verified.")
    name = claims.get("name") or claims["email"]
    user = put_user(db, f"google:{claims['sub']}", claims["email"], name[:255])
    return set_session(response, user)


@router.post("/dev-login", response_model=UserOut, summary="Sign in as the local demo user",
             responses={404: {"description": "Demo sign-in is disabled"}})
def dev_login(response: Response, db: DB):
    if not settings.dev_auth_enabled:
        raise HTTPException(404, "Local demo authentication is disabled.")
    return set_session(response, put_user(db, "local-demo", "demo@pantrydb.local", "Local Demo User"))


@router.get("/me", response_model=UserOut, summary="Get the signed-in user",
            responses={401: {"description": "No valid session"}})
def me(user: CurrentUser):
    return user


@router.post("/logout", status_code=204, summary="Clear the PantryDB session cookie")
def logout():
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, path="/api", httponly=True, secure=settings.secure_cookies, samesite="lax")
    return response
