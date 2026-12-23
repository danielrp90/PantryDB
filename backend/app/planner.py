from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Response
from icalendar import Calendar, Event
from pydantic import BaseModel
from sqlalchemy import select

from .auth import CurrentUser
from .db import DB
from .models import MealPlan, Recipe
from .recipes import AddedIngredients, RecipeOut, add_missing, find_recipe, pantry_ids, score_recipe

router = APIRouter(prefix="/meal-plans", tags=["Meal Planner"], responses={401: {"description": "No valid session"}})


class MealIn(BaseModel):
    recipe_id: int
    scheduled_date: date


class MealOut(BaseModel):
    id: int
    scheduled_date: date
    recipe: RecipeOut


def plan_query(user_id: int):
    return (select(MealPlan, Recipe).join(Recipe, MealPlan.recipe_id == Recipe.id)
            .where(MealPlan.user_id == user_id, Recipe.user_id == user_id))


def find_plan(db: DB, user_id: int, plan_id: int):
    row = db.execute(plan_query(user_id).where(MealPlan.id == plan_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "Scheduled meal not found.")
    return row


def plan_data(plan: MealPlan, recipe: Recipe, pantry: set[str]) -> dict:
    return {
        "id": plan.id, "scheduled_date": plan.scheduled_date,
        "recipe": score_recipe(recipe, pantry),
    }


@router.get("", response_model=list[MealOut], summary="List scheduled meals, optionally within a date range")
def list_plans(db: DB, user: CurrentUser, start: date | None = None, end: date | None = None):
    if start and end and end < start:
        raise HTTPException(422, "End date must be on or after the start date.")
    query = plan_query(user.id).order_by(MealPlan.scheduled_date, MealPlan.id)
    if start:
        query = query.where(MealPlan.scheduled_date >= start)
    if end:
        query = query.where(MealPlan.scheduled_date <= end)
    pantry = pantry_ids(db, user.id)
    return [plan_data(plan, recipe, pantry) for plan, recipe in db.execute(query)]


@router.post("", status_code=201, response_model=MealOut, summary="Schedule a saved recipe",
             responses={404: {"description": "Recipe not found"}})
def create_plan(payload: MealIn, db: DB, user: CurrentUser):
    if payload.scheduled_date == date.max:
        raise HTTPException(422, "Choose an earlier date.")
    recipe = find_recipe(db, user.id, payload.recipe_id)
    plan = MealPlan(
        user_id=user.id, recipe_id=recipe.id, scheduled_date=payload.scheduled_date,
        event_id=uuid4().hex,
    )
    db.add(plan)
    db.commit()
    return plan_data(plan, recipe, pantry_ids(db, user.id))


@router.get("/export.ics", response_class=Response, summary="Download all scheduled meals as iCalendar",
            responses={200: {"content": {"text/calendar": {"schema": {"type": "string"}}}}})
def export_plans(db: DB, user: CurrentUser):
    calendar = Calendar()
    calendar.add("prodid", "-//PantryDB//Meal Planner//EN")
    calendar.add("version", "2.0")
    now = datetime.now(timezone.utc)
    for plan, recipe in db.execute(plan_query(user.id).order_by(MealPlan.scheduled_date)):
        event = Event()
        event.add("uid", f"{plan.event_id}@pantrydb.local")
        event.add("dtstamp", now)
        event.add("summary", recipe.name)
        event.add("dtstart", plan.scheduled_date)
        event.add("dtend", plan.scheduled_date + timedelta(days=1))
        if recipe.url:
            event.add("url", recipe.url)
        calendar.add_component(event)
    return Response(calendar.to_ical(), media_type="text/calendar", headers={
        "Content-Disposition": 'attachment; filename="pantrydb-meals.ics"',
    })


@router.delete("/{plan_id}", status_code=204, summary="Remove a scheduled meal",
               responses={404: {"description": "Meal not found"}})
def delete_plan(plan_id: int, db: DB, user: CurrentUser):
    plan, _ = find_plan(db, user.id, plan_id)
    db.delete(plan)
    db.commit()
    return Response(status_code=204)


@router.post("/{plan_id}/add-missing-to-grocery", response_model=AddedIngredients,
             summary="Add a scheduled meal's missing ingredients to the grocery list",
             responses={404: {"description": "Meal not found"}})
def plan_groceries(plan_id: int, db: DB, user: CurrentUser):
    _, recipe = find_plan(db, user.id, plan_id)
    return {"added": add_missing(db, recipe, user.id)}
