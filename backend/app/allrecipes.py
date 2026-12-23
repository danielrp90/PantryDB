import json
import re
import unicodedata
from contextlib import nullcontext
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import requests
from pydantic import ValidationError

from .integrations import ExternalRecipe, IntegrationUnavailable, RecipeProvider

_ALLRECIPES = "https://www.allrecipes.com"
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_RECIPE_PATH = re.compile(r"/recipe/([0-9]+)(?:/[^/]+)?/?")
_RECIPE_SLUG = re.compile(r"/[^/]+-recipe-([0-9]+)/?")
_PARENTHETICAL = re.compile(r"\([^()]*\)")
_NUMBER = r"(?:\d+(?:[./⁄]\d+)*|\.\d+)"
_AMOUNT = re.compile(rf"^(?:{_NUMBER}(?:\s*[-–—]\s*{_NUMBER})?(?:\s+|-?(?=[^\W\d_])|$))+")
_MEASURE_UNITS = (
    r"fluid\s+ounces?|fl\.?\s*oz|cups?|tablespoons?|tbsp|tbs|teaspoons?|tsp|"
    r"ounces?|oz|pounds?|lbs?|grams?|g|kilograms?|kg|milliliters?|ml|liters?|l|"
    r"pints?|quarts?|gallons?"
)
_CONTAINER_UNITS = r"packages?|cans?|jars?|bags?|box(?:es)?|packets?|cartons?|bottles?|sticks?|tubs?"
_UNITS = re.compile(
    rf"^(?:(?P<measurement>{_MEASURE_UNITS})|{_CONTAINER_UNITS}|"
    r"pinch(?:es)?|dash(?:es)?|bunch(?:es)?|cloves?|heads?|sprigs?|slices?)\b\.?\s*(?:of\s+)?"
)
_TRAILING_CONTAINER = re.compile(rf"^(?:{_CONTAINER_UNITS})\b\.?\s*(?:of\b\s*)?")
_PREP_WORDS = {
    "chopped", "coarsely", "crushed", "cubed", "diced", "divided", "drained", "finely",
    "grated", "halved", "minced", "optional", "peeled", "quartered", "rinsed",
    "seeded", "shredded", "sifted", "sliced", "softened", "trimmed",
}
_PREP_NOTE = re.compile(r"\b(?:to taste|as needed|for garnish|for serving)\s*[,.;]?\s*$")
_SALT_AND_PEPPER = re.compile(r"salt and (?:freshly )?(?:ground |cracked )?((?:black |white )?pepper)")
_RECIPE_TYPES = {"Recipe", "https://schema.org/Recipe", "http://schema.org/Recipe"}
_INGREDIENT_CLASSES = {"mntl-structured-ingredients__list-item", "ingredients-item-name"}


def normalize_ingredients(ingredients: list[str]) -> list[str]:
    normalized = {}
    for line in ingredients:
        line = unicodedata.normalize("NFKC", unescape(line)).lower()
        while _PARENTHETICAL.search(line):
            line = _PARENTHETICAL.sub(" ", line)
        line = " ".join(line.split())
        line = _PREP_NOTE.sub("", line)
        amount = _AMOUNT.match(line)
        if amount:
            line = line[amount.end():]
            if unit := _UNITS.match(line):
                line = line[unit.end():]
                if unit["measurement"] and (container := _TRAILING_CONTAINER.match(line)):
                    ingredient = line[container.end():]
                    if re.search(r"[^\W_]", ingredient):
                        line = ingredient
        words = re.sub(r"[^\w\s]|_", " ", line).split()
        simple_id = " ".join(word for word in words if word not in _PREP_WORDS)
        if pair := _SALT_AND_PEPPER.fullmatch(simple_id):
            normalized.update(dict.fromkeys(("salt", pair[1])))
        elif simple_id and simple_id != "and":
            normalized[simple_id] = None
    return list(normalized)


class _Page(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.links: list[str] = []
        self.scripts: list[str] = []
        self.titles: list[str] = []
        self.ingredients: list[str] = []
        self._capture: tuple[str, list[str], list[str]] | None = None
        self._depth = 0
        try:
            self.feed(html)
            self.close()
        except AssertionError:
            # HTMLParser rejects unknown marked sections in otherwise usable HTML.
            pass

    def handle_starttag(self, tag, attrs):
        if self._capture:
            if tag == self._capture[0]:
                self._depth += 1
            return
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "script" and attrs.get("type") == "application/ld+json":
            target = self.scripts
        elif tag == "h1":
            target = self.titles
        elif (
            "data-ingredient-name" in attrs
            or attrs.get("itemprop") == "recipeIngredient"
            or _INGREDIENT_CLASSES.intersection((attrs.get("class") or "").split())
        ):
            if attrs.get("content"):
                self.ingredients.append(attrs["content"])
                return
            target = self.ingredients
        else:
            return
        self._capture = (tag, [], target)
        self._depth = 1

    def handle_data(self, data):
        if self._capture:
            self._capture[1].append(data)

    def handle_endtag(self, tag):
        if self._capture and self._capture[0] == tag:
            self._depth -= 1
            if not self._depth:
                _, chunks, target = self._capture
                target.append(("" if tag == "script" else " ").join(chunks))
                self._capture = None


def _recipe_urls(links: list[str], limit: int) -> list[str]:
    urls = {}
    for link in links:
        try:
            url = urlsplit(urljoin(_ALLRECIPES, link))
        except ValueError:
            continue
        if url.scheme not in {"http", "https"} or url.netloc.lower() not in {"www.allrecipes.com", "allrecipes.com"}:
            continue
        path = url.path.rstrip("/")
        if match := _RECIPE_PATH.fullmatch(path):
            path += "/"
        elif not (match := _RECIPE_SLUG.fullmatch(path)):
            continue
        urls.setdefault(match[1], f"{_ALLRECIPES}{path}")
        if len(urls) == limit:
            break
    return list(urls.values())


def _recipe_nodes(data):
    if isinstance(data, list):
        for item in data:
            yield from _recipe_nodes(item)
    elif isinstance(data, dict):
        types = data.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(isinstance(kind, str) and kind in _RECIPE_TYPES for kind in types):
            yield data
        yield from _recipe_nodes(data.get("@graph"))


def _title(value) -> str:
    return " ".join(unescape(value).split()) if isinstance(value, str) else ""


def _parse_recipe(html: str, url: str) -> ExternalRecipe | None:
    page = _Page(html)
    fallback_title = next((title for value in page.titles if (title := _title(value))), "")
    for script in page.scripts:
        try:
            data = json.loads(script)
        except (ValueError, RecursionError):
            continue
        for recipe in _recipe_nodes(data):
            name = _title(recipe.get("name")) or fallback_title
            ingredients = recipe.get("recipeIngredient")
            if name and isinstance(ingredients, list):
                lines = [line for line in ingredients if isinstance(line, str)]
                if lines or not ingredients:
                    return ExternalRecipe(name=name, source="AllRecipes", url=url, ingredients=normalize_ingredients(lines))
            if name and page.ingredients:
                return ExternalRecipe(name=name, source="AllRecipes", url=url, ingredients=normalize_ingredients(page.ingredients))
    if fallback_title and page.ingredients:
        return ExternalRecipe(name=fallback_title, source="AllRecipes", url=url, ingredients=normalize_ingredients(page.ingredients))
    return None


class AllRecipesProvider(RecipeProvider):
    def __init__(self, max_results: int = 5, *, session: requests.Session | None = None):
        self.max_results = max_results
        self._session = session

    def search(self, query: str) -> list[ExternalRecipe]:
        query = query.strip()
        if not query or self.max_results <= 0:
            return []

        results = []
        with (nullcontext(self._session) if self._session is not None else requests.Session()) as session:
            html = self._fetch(session, f"{_ALLRECIPES}/search", params={"q": query})
            for url in _recipe_urls(_Page(html).links, self.max_results):
                try:
                    recipe = _parse_recipe(self._fetch(session, url), url)
                except (IntegrationUnavailable, ValidationError):
                    continue
                if recipe is not None:
                    results.append(recipe)
        return results

    @staticmethod
    def _fetch(session: requests.Session, url: str, *, params: dict[str, str] | None = None) -> str:
        try:
            response = session.get(url, params=params, headers={"User-Agent": _USER_AGENT}, timeout=6)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise IntegrationUnavailable("AllRecipes is unavailable.") from exc
        return response.text
