from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .app_settings import get_merged_config
from .auth import CurrentUser
from .db import DB
from .integrations import (
    IntegrationUnavailable, ItemRecommendation, LLMProvider, MealSuggestion, Name, get_llm_provider,
)
from .llm_provider import AI_CONNECTION_MESSAGE, LlmClient, LlmConnectionError, LlmRecommender, LlmSetupError
from .recipes import pantry_ids

router = APIRouter(
    prefix="/suggestions", tags=["Suggestions"],
    responses={401: {"description": "No valid session"}, 503: {"description": "Suggestion provider unavailable"}},
)
SuggestionProvider = Annotated[LLMProvider, Depends(get_llm_provider)]


def configured_llm_provider(db: DB) -> LLMProvider:
    try:
        config = get_merged_config(db)
    finally:
        db.rollback()
    if config.ai_vision_enabled:
        try:
            return LlmRecommender(LlmClient(config.llm_config()))
        except ValueError:
            pass
    return LlmRecommender(configured=False)


def suggestion_pantry(db: DB, user: CurrentUser) -> list[str]:
    try:
        return sorted(pantry_ids(db, user.id))
    finally:
        db.rollback()


def suggestion_error(exc: IntegrationUnavailable, message: str) -> HTTPException:
    if isinstance(exc, LlmSetupError):
        message = str(exc)
    elif isinstance(exc, LlmConnectionError):
        message = AI_CONNECTION_MESSAGE
    return HTTPException(503, message)


class Preferences(BaseModel):
    preferences: str | None = Field(default=None, max_length=1000)


class SearchPreferences(Preferences):
    source: str | None = Field(default=None, max_length=120, examples=["azure_standard", "kroger", "recipes"])


class RecommendationRequest(SearchPreferences):
    candidates: list[Name] = Field(max_length=100)


@router.post("/meals", response_model=list[MealSuggestion], summary="Suggest meals that use pantry ingredients")
def meal_suggestions(payload: Preferences, db: DB, user: CurrentUser, provider: SuggestionProvider):
    try:
        return provider.suggest_meals(suggestion_pantry(db, user), preferences=payload.preferences)
    except IntegrationUnavailable as exc:
        raise suggestion_error(exc, "Meal suggestions are unavailable.") from None


@router.post("/searches", response_model=list[str], summary="Suggest search terms for a grocery or recipe source")
def search_suggestions(payload: SearchPreferences, db: DB, user: CurrentUser, provider: SuggestionProvider):
    try:
        return provider.suggest_searches(
            suggestion_pantry(db, user), source=payload.source, preferences=payload.preferences,
        )
    except IntegrationUnavailable as exc:
        raise suggestion_error(exc, "Search suggestions are unavailable.") from None


@router.post("/items", response_model=list[ItemRecommendation], summary="Recommend products or recipes from supplied candidates")
def recommend_items(payload: RecommendationRequest, db: DB, user: CurrentUser, provider: SuggestionProvider):
    try:
        return provider.recommend_items(
            suggestion_pantry(db, user), payload.candidates, source=payload.source, preferences=payload.preferences,
        )
    except IntegrationUnavailable as exc:
        raise suggestion_error(exc, "Item recommendations are unavailable.") from None
