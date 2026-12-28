from typing import Annotated
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, HttpUrl, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import CurrentUser
from .db import DB
from .ingredients import ingredient_name
from .integrations import IntegrationUnavailable, Name, RecipeProvider, get_recipe_provider
from .items import normalize
from .models import GroceryItem, PantryItem, Recipe
from .recipe_import import (
    MAX_URL_LENGTH, FetchFailed, NoRecipe, UnsafeURL, fetch_page, get_import_transport, parse_recipe,
)

router = APIRouter(prefix="/recipes", tags=["Recipes"], responses={401: {"description": "No valid session"}})
RecipeSearch = Annotated[RecipeProvider, Depends(get_recipe_provider)]
ImportTransport = Annotated[httpx.AsyncBaseTransport | None, Depends(get_import_transport)]


def normalize_ingredients(ingredients: list[str]) -> list[str]:
    return list(dict.fromkeys(normalize(ingredient) for ingredient in ingredients if ingredient.strip()))


Servings = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
Step = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class RecipeIn(BaseModel):
    name: Name
    source: str = Field(default="Custom", max_length=120)
    url: Annotated[HttpUrl, Field(max_length=2048)] | None = None
    ingredients: list[Name] = Field(default_factory=list, max_length=100)
    servings: Servings | None = None
    instructions: list[Step] | None = Field(default=None, max_length=100)


class RecipeOut(BaseModel):
    id: int | None = Field(description="Null for a TheMealDB result that has not been saved.")
    name: str
    source: str
    url: str | None
    ingredients: list[str]
    score: float = Field(ge=0, le=1, description="Fraction of distinct ingredients already in the pantry.")
    found_ingredients: list[str]
    missing_ingredients: list[str]
    servings: str | None
    instructions: list[str] | None


class RecipeSearchOut(BaseModel):
    recipes: list[RecipeOut]
    warning: str | None


class AddedIngredients(BaseModel):
    added: list[str]


class ImportIn(BaseModel):
    url: str = Field(min_length=1, max_length=MAX_URL_LENGTH)


class PreviewIngredient(BaseModel):
    original: str = Field(description="The ingredient line as published.")
    name: str = Field(description="Normalized name used for pantry matching.")


class RecipePreview(BaseModel):
    name: str
    source: str
    url: str
    ingredients: list[PreviewIngredient]
    servings: str | None
    instructions: list[str] | None


def pantry_ids(db: Session, user_id: int) -> set[str]:
    return set(db.scalars(select(PantryItem.simple_id).where(PantryItem.user_id == user_id)))


def score_recipe(recipe: Recipe, pantry: set[str]) -> dict:
    found = [ingredient for ingredient in recipe.ingredients if ingredient in pantry]
    missing = [ingredient for ingredient in recipe.ingredients if ingredient not in pantry]
    return {
        "id": recipe.id, "name": recipe.name, "source": recipe.source,
        "url": recipe.url, "ingredients": recipe.ingredients,
        "score": len(found) / len(recipe.ingredients) if recipe.ingredients else 0,
        "found_ingredients": found, "missing_ingredients": missing,
        "servings": recipe.servings, "instructions": recipe.instructions,
    }


def add_missing(db: Session, recipe: Recipe, user_id: int) -> list[str]:
    already_listed = pantry_ids(db, user_id) | set(db.scalars(
        select(GroceryItem.simple_id).where(GroceryItem.user_id == user_id)
    ))
    missing = [ingredient for ingredient in recipe.ingredients if ingredient not in already_listed]
    for ingredient in missing:
        db.add(GroceryItem(user_id=user_id, name=ingredient, simple_id=ingredient))
    db.commit()
    return missing


def find_recipe(db: Session, user_id: int, recipe_id: int) -> Recipe:
    recipe = db.scalar(select(Recipe).where(Recipe.user_id == user_id, Recipe.id == recipe_id))
    if recipe is None:
        raise HTTPException(404, "Recipe not found.")
    return recipe


def saved_recipes(db: Session, user_id: int):
    return db.scalars(select(Recipe).where(Recipe.user_id == user_id).order_by(Recipe.name)).all()


@router.get("", response_model=list[RecipeOut], summary="List and score saved recipes")
def list_recipes(db: DB, user: CurrentUser):
    pantry = pantry_ids(db, user.id)
    return [score_recipe(recipe, pantry) for recipe in saved_recipes(db, user.id)]


@router.get("/search", response_model=RecipeSearchOut, summary="Find and score saved and external recipes")
def search_recipes(db: DB, user: CurrentUser, provider: RecipeSearch, q: Annotated[str, Query(max_length=200)] = ""):
    query = normalize(q)
    saved = saved_recipes(db, user.id)
    candidates = [recipe for recipe in saved if query in normalize(recipe.name)]
    warning = None
    if query:
        try:
            saved_urls = {recipe.url for recipe in saved}
            for match in provider.search(q.strip()):
                url = str(match.url) if match.url else None
                if url and url in saved_urls:
                    continue
                candidates.append(Recipe(
                    name=match.name, source=match.source, url=url, ingredients=normalize_ingredients(match.ingredients),
                ))
                if url:
                    saved_urls.add(url)
        except IntegrationUnavailable:
            warning = "External recipe search is unavailable. Showing matching saved recipes."
    pantry = pantry_ids(db, user.id)
    results = sorted((score_recipe(recipe, pantry) for recipe in candidates), key=lambda recipe: -recipe["score"])
    return {"recipes": results, "warning": warning}


def _parse_preview(html: str, url: str) -> tuple[str, list[dict], str | None, list[str] | None]:
    title, lines, servings, steps = parse_recipe(html, url)
    lines = [line for line in lines if not line.endswith(":")][:100]
    ingredients = [{"original": line, "name": ingredient_name(line)[:200].strip()} for line in lines]
    return title, ingredients, servings, steps


@router.post("/import/preview", response_model=RecipePreview, summary="Preview a recipe from a web page",
             description="Nothing is saved. Edit the preview, then save it with `POST /recipes`.",
             responses={422: {"description": "URL not allowed, or no recipe found on the page"},
                        502: {"description": "The page could not be downloaded"}})
async def preview_import(payload: ImportIn, db: DB, user: CurrentUser, transport: ImportTransport):
    db.close()  # Do not hold a database connection while waiting on the remote site.
    try:
        url, html = await fetch_page(payload.url.strip(), transport)
        if len(url) > MAX_URL_LENGTH:
            raise FetchFailed
        title, ingredients, servings, steps = await run_in_threadpool(_parse_preview, html, url)
    except UnsafeURL:
        raise HTTPException(422, "Enter the address of a public http or https web page.") from None
    except FetchFailed:
        raise HTTPException(502, "The recipe page could not be downloaded.") from None
    except NoRecipe:
        raise HTTPException(422, "No recipe was found on that page.") from None
    source = urlsplit(url).hostname.removeprefix("www.")[:120]
    return {
        "name": title[:200].strip() or source, "source": source, "url": url,
        "ingredients": ingredients,
        "servings": (servings or "")[:100].strip() or None,
        "instructions": [step[:2000].strip() for step in steps[:100]] if steps else None,
    }


@router.post("", status_code=201, response_model=RecipeOut, summary="Save a custom or imported recipe")
def create_recipe(payload: RecipeIn, db: DB, user: CurrentUser):
    recipe = Recipe(
        user_id=user.id, name=payload.name, source=payload.source,
        url=str(payload.url) if payload.url else None,
        ingredients=normalize_ingredients(payload.ingredients),
        servings=payload.servings or None, instructions=payload.instructions or None,
    )
    db.add(recipe)
    db.commit()
    return score_recipe(recipe, pantry_ids(db, user.id))


@router.delete("/{recipe_id}", status_code=204, summary="Delete a saved recipe and its scheduled meals",
               responses={404: {"description": "Recipe not found"}})
def delete_recipe(recipe_id: int, db: DB, user: CurrentUser):
    db.delete(find_recipe(db, user.id, recipe_id))
    db.commit()
    return Response(status_code=204)


@router.post("/{recipe_id}/add-missing-to-grocery", response_model=AddedIngredients,
             summary="Add a saved recipe's missing ingredients to the grocery list",
             responses={404: {"description": "Recipe not found"}})
def recipe_groceries(recipe_id: int, db: DB, user: CurrentUser):
    return {"added": add_missing(db, find_recipe(db, user.id, recipe_id), user.id)}
