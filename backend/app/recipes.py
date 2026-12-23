from typing import Annotated

import httpx
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import CurrentUser
from .db import DB
from .items import Name, normalize
from .models import GroceryItem, PantryItem, Recipe

router = APIRouter(prefix="/recipes", tags=["Recipes"], responses={401: {"description": "No valid session"}})


def normalize_ingredients(ingredients: list[str]) -> list[str]:
    return list(dict.fromkeys(normalize(ingredient) for ingredient in ingredients if ingredient.strip()))


class RecipeIn(BaseModel):
    name: Name
    source: str = Field(default="Custom", max_length=120)
    url: Annotated[HttpUrl, Field(max_length=2048)] | None = None
    ingredients: list[Name] = Field(default_factory=list, max_length=100)


class RecipeOut(BaseModel):
    id: int | None = Field(description="Null for a TheMealDB result that has not been saved.")
    name: str
    source: str
    url: str | None
    ingredients: list[str]
    score: float = Field(ge=0, le=1, description="Fraction of distinct ingredients already in the pantry.")
    found_ingredients: list[str]
    missing_ingredients: list[str]


class RecipeSearchOut(BaseModel):
    recipes: list[RecipeOut]
    warning: str | None


class AddedIngredients(BaseModel):
    added: list[str]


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


def external_recipes(query: str) -> list[Recipe]:
    response = httpx.get(
        "https://www.themealdb.com/api/json/v1/1/search.php", params={"s": query}, timeout=6,
    )
    response.raise_for_status()
    return [
        Recipe(
            name=meal["strMeal"], source="TheMealDB",
            url=f"https://www.themealdb.com/meal/{int(meal['idMeal'])}",
            ingredients=normalize_ingredients(
                [meal.get(f"strIngredient{index}") or "" for index in range(1, 21)]
            ),
        )
        for meal in response.json()["meals"] or []
    ]


@router.get("", response_model=list[RecipeOut], summary="List and score saved recipes")
def list_recipes(db: DB, user: CurrentUser):
    pantry = pantry_ids(db, user.id)
    return [score_recipe(recipe, pantry) for recipe in saved_recipes(db, user.id)]


@router.get("/search", response_model=RecipeSearchOut, summary="Find and score local and TheMealDB recipes")
def search_recipes(db: DB, user: CurrentUser, q: Annotated[str, Query(max_length=200)] = ""):
    query = normalize(q)
    saved = saved_recipes(db, user.id)
    candidates = [recipe for recipe in saved if query in normalize(recipe.name)]
    warning = None
    if query:
        try:
            saved_urls = {recipe.url for recipe in saved}
            candidates.extend(recipe for recipe in external_recipes(q.strip()) if recipe.url not in saved_urls)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            warning = "TheMealDB is unavailable. Showing matching saved recipes."
    pantry = pantry_ids(db, user.id)
    results = sorted((score_recipe(recipe, pantry) for recipe in candidates), key=lambda recipe: -recipe["score"])
    return {"recipes": results, "warning": warning}


@router.post("", status_code=201, response_model=RecipeOut, summary="Save a custom or imported recipe")
def create_recipe(payload: RecipeIn, db: DB, user: CurrentUser):
    recipe = Recipe(
        user_id=user.id, name=payload.name, source=payload.source,
        url=str(payload.url) if payload.url else None,
        ingredients=normalize_ingredients(payload.ingredients),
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
