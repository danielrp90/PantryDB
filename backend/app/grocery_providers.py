import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from threading import Lock
from time import monotonic

import httpx
from pydantic import ValidationError

from .app_settings import get_merged_config, is_store_id
from .db import DB
from .integrations import (
    GroceryProvider, IntegrationUnavailable, ProductMatch, ProviderName, azure_product_url, get_grocery_providers,
    is_asin,
)

LIMIT = 20
_AZURE_CATEGORY_WORKERS = 8
_AZURE_CATEGORY_TTL = 3600
_AZURE_CATEGORY_DEPTH = 8
_AZURE_NON_FOOD_DEPARTMENTS = {"Health & Beauty", "Household & Family", "Nutritional Supplements", "Outdoor & Garden"}
# Azure shelves cooking ingredients in these branches of otherwise non-food departments.
_AZURE_CULINARY_CATEGORIES = {"Gelatin", "Yogurt, Kefir, & Cheese-making Supplies"}
_AZURE_HERBS_CATEGORY = "Single Herbs"
_AZURE_DOSE_FORM = re.compile(r"\b(?:(?:veg ?)?caps|capsules?|tablets|softgels|gummy|gummies|tincture|extract)\b", re.IGNORECASE)
# The search endpoint answers HTTP 500 above this.
_WHOLE_FOODS_MAX_LIMIT = 60
_PACK_OF = re.compile(r"\bpack of (\d+)\b", re.IGNORECASE)
_PACK = re.compile(
    r"(?<![\d.])\b(\d+)\s*-?\s*(?:pk|packs?|count|ct|cans|bottles|bars|pouches|cups)\b", re.IGNORECASE,
)
_UNKNOWN_PACK = re.compile(r"\b(?:multi|twin|two)[ -]?packs?\b", re.IGNORECASE)
_CUPS = re.compile(r"(?<![\d.])\b(\d+(?:\.\d+)?)\s*-?\s*cups?\b", re.IGNORECASE)
# On these, a volume is how much the product holds, not how much is sold.
_CAPACITY = re.compile(
    r"\b(?:trash|garbage|liners?|containers?|(?:paper|plastic|party|compostable) cups?|"
    r"(?:kitchen|storage|freezer|sandwich|snack|gallon|quart|zipper|zip|slider|drawstring|"
    r"compost|compostable|lawn|leaf|wastebasket) bags?)\b",
    re.IGNORECASE,
)
_MULTIPLIED = re.compile(r"\d+(?:\s*[x×]|\s+/\s)", re.IGNORECASE)
_DAIRY = re.compile(r"\b(?:milk|yogurt)\b", re.IGNORECASE)
_NUTRIENT = re.compile(r"\b(?:protein|sugar|fiber|carbs?|caffeine|fat)\b", re.IGNORECASE)
_TRAILING_SIZE = re.compile(
    r"(?<![\w./])(?:\d+\s*[x×]\s*)?(?:\d+(?:\.\d+)?|\.\d+)\s*"
    r"(?:fl\.? ?oz|fz|oz|ounce|lbs?|kg|g|ml|lt?|gal|gl|qt|pt|pint|ct)\.?$",
    re.IGNORECASE,
)


_UNITS = {
    "oz": ("oz", "1"), "ounce": ("oz", "1"),
    "lb": ("oz", "16"), "lbs": ("oz", "16"), "pound": ("oz", "16"),
    "g": ("oz", "0.03527396195"), "gram": ("oz", "0.03527396195"),
    "kg": ("oz", "35.27396195"), "kilogram": ("oz", "35.27396195"),
    "fl oz": ("fl oz", "1"), "fluid ounce": ("fl oz", "1"),
    "gal": ("fl oz", "128"), "gallon": ("fl oz", "128"), "gl": ("fl oz", "128"),
    "fz": ("fl oz", "1"), "qt": ("fl oz", "32"), "quart": ("fl oz", "32"),
    "pt": ("fl oz", "16"), "pint": ("fl oz", "16"), "lt": ("fl oz", "33.8140227"),
    "ml": ("fl oz", "0.0338140227"), "milliliter": ("fl oz", "0.0338140227"),
    "l": ("fl oz", "33.8140227"), "liter": ("fl oz", "33.8140227"),
    "ct": ("ct", "1"), "count": ("ct", "1"), "each": ("ct", "1"), "ea": ("ct", "1"),
    "dozen": ("ct", "12"), "xdozen": ("ct", "12"),
}
_SIZE = re.compile(
    r"(?:(\d+)(?:\s*[x×]\s*|\s+/\s+))?(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?|\.\d+)\s*([a-z ]+)"
)
_PRICE_PRECISION = Decimal("0.000001")
_UNAVAILABLE = {
    "LOW", "LOW_STOCK", "OUT_OF_STOCK", "OUT", "UNAVAILABLE", "NONE",
    "TEMPORARILY_OUT_OF_STOCK",
}


def _unit(unit):
    return _UNITS.get(unit) or _UNITS.get(unit.removesuffix("s"))


def _size_amount(size):
    if not isinstance(size, str):
        return None, None
    size = " ".join(size.lower().split())
    if size.rstrip(".") in {"each", "ea"}:
        return Decimal(1), "ct"
    match = _SIZE.fullmatch(re.sub(r"(?<=[a-z])\.", "", size))
    if not match or not (words := match[3].split()):
        return None, None
    unit = _unit(" ".join(words[:2])) or _unit(words[0])
    if not unit:
        return None, None
    amount = Decimal(0)
    for part in match[2].split():
        numerator, separator, denominator = part.partition("/")
        amount += Decimal(numerator) / Decimal(denominator) if separator else Decimal(numerator)
    return Decimal(match[1] or 1) * amount * Decimal(unit[1]), unit[0]


def price_per_size(price, size):
    try:
        amount, _ = _size_amount(size)
        if price is not None and amount and amount > 0:
            return (Decimal(str(price)) / amount).quantize(_PRICE_PRECISION)
    except ArithmeticError:
        return None
    return None


def _size_unit(size):
    try:
        return _size_amount(size)[1]
    except ArithmeticError:
        return None


def _match_order(match: ProductMatch, *, prefer_confirmed: bool = False):
    stock = match.stock_status.strip().upper().replace("-", "_").replace(" ", "_")
    tier = 2 if stock in _UNAVAILABLE else 1 if prefer_confirmed and stock == "UNKNOWN" else 0
    return tier, not bool(match.unit_price), match.unit_price or Decimal(0)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _records(value):
    if isinstance(value, list):
        return [record for record in value if isinstance(record, dict)]
    return []


def _match(provider, product_id, description, **fields):
    if not isinstance(product_id, (str, int)) or not product_id or not description:
        return None
    try:
        return ProductMatch(
            provider=provider, provider_product_id=str(product_id), description=description, **fields
        )
    except ValidationError:
        return None


def _trim_order(match: ProductMatch):
    tier, *price = _match_order(match)
    return tier, match.non_food, *price


def _azure_category(client: httpx.Client, category_id: int) -> tuple[str, int | None] | None:
    response = client.get(f"/category/{category_id}")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    category = _mapping(response.json())
    name = category.get("name")
    if category.get("id") != category_id or not isinstance(name, str) or not 0 < len(name.strip()) <= 120:
        raise ValueError("Invalid Azure Standard category")
    parent = category.get("parent")
    return name.strip(), parent if isinstance(parent, int) else None


def _azure_non_food(path: list[str], size: str | None) -> bool:
    """`path` runs from the product's own category up to its department."""
    if not path or path[-1] not in _AZURE_NON_FOOD_DEPARTMENTS:
        return False
    if _AZURE_CULINARY_CATEGORIES.intersection(path):
        return False
    if _AZURE_HERBS_CATEGORY in path:
        return bool(_AZURE_DOSE_FORM.search(f"{path[0]} {size or ''}"))
    return True


class AzureStandardProvider:
    name = "azure_standard"

    def __init__(self):
        self._category_lock = Lock()
        self._categories: dict[int, tuple[str, int | None] | None] = {}
        self._category_expires_at = 0.0

    def _category_records(self, client: httpx.Client, needed: set[int]) -> dict[int, tuple[str, int | None]]:
        if not needed:
            return {}
        with self._category_lock:
            now = monotonic()
            if now >= self._category_expires_at:
                self._categories.clear()
                self._category_expires_at = now + _AZURE_CATEGORY_TTL

            missing = needed - self._categories.keys()
            if missing:
                with ThreadPoolExecutor(max_workers=_AZURE_CATEGORY_WORKERS) as pool:
                    pending = {category: pool.submit(_azure_category, client, category) for category in missing}
                    for category, lookup in pending.items():
                        try:
                            self._categories[category] = lookup.result()
                        except (httpx.HTTPError, ValueError):
                            continue
            return {category: record for category in needed if (record := self._categories.get(category)) is not None}

    def _category_paths(self, client: httpx.Client, needed: set[int]) -> dict[int, tuple[str, list[str]]]:
        """Map each category to its name and its names up to the department ([] if the chain can't be resolved)."""
        records = {}
        pending = needed
        for _ in range(_AZURE_CATEGORY_DEPTH):
            found = self._category_records(client, pending)
            records.update(found)
            pending = {parent for _, parent in found.values() if parent is not None} - records.keys()
            if not pending:
                break

        def path(category):
            names = []
            for _ in range(_AZURE_CATEGORY_DEPTH):
                if category not in records:
                    break
                name, parent = records[category]
                names.append(name)
                if parent is None:
                    return names
                category = parent
            return []

        return {category: (records[category][0], path(category)) for category in needed if category in records}

    def search(self, term: str, *, limit: int = LIMIT, food_first: bool = False) -> list[ProductMatch]:
        term = term.strip()
        if not term or limit <= 0:
            return []
        with httpx.Client(base_url="https://api.azurestandard.com", timeout=6) as client:
            try:
                response = client.get("/products", params={"search": term, "limit": min(limit, 250)})
                response.raise_for_status()
                products = response.json()
                if not isinstance(products, list):
                    raise ValueError("Expected an Azure Standard product list")
            except (httpx.HTTPError, ValueError) as exc:
                raise IntegrationUnavailable("Azure Standard catalog lookup is unavailable.") from exc
            matches = []
            for product in _records(products):
                for pack in _records(product.get("packaging")):
                    stock = pack.get("stock")
                    status = "UNKNOWN"
                    if isinstance(stock, (int, float)):
                        status = "OUT_OF_STOCK" if stock <= 0 else "LOW" if stock <= 2 else "IN_STOCK"
                    size = pack.get("size")
                    retail = _mapping(_mapping(pack.get("price")).get("retail"))
                    price = retail.get("dollars")
                    if retail.get("per-pound") is True:
                        price = _azure_weight_price(price, _mapping(pack.get("weight")).get("net"))
                    unit_price, size_unit = _azure_unit_price(retail, price, size)
                    match = _match(
                        self.name, pack.get("code"), product.get("name"), size=size, price=price,
                        unit_price=unit_price, size_unit=size_unit, stock_status=status,
                        product_url=azure_product_url(product.get("id"), product.get("slug"), pack.get("code")),
                    )
                    if match is not None:
                        matches.append((match, pack.get("primary-category")))
            categories = self._category_paths(client, {category for _, category in matches if isinstance(category, int)})
            for match, category in matches:
                if isinstance(category, int) and category in categories:
                    match.category, path = categories[category]
                    match.non_food = _azure_non_food(path, match.size)
        results = [match for match, _ in matches]
        if len(results) > limit:
            results.sort(key=_trim_order if food_first else _match_order)
        return results[:limit]


def _azure_weight_price(rate, net_weight):
    try:
        rate = Decimal(str(rate))
        pounds = Decimal(str(net_weight))
        if rate.is_finite() and rate >= 0 and pounds.is_finite() and pounds > 0:
            return (rate * pounds).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except ArithmeticError:
        pass
    return None


def _azure_unit_price(retail, price, size):
    per_pound = retail.get("per-pound") is True
    rates = [(retail.get("unit"), retail.get("dollars-per-unit"))]
    if per_pound:
        rates.append(("pound", retail.get("dollars")))
    for unit, rate in rates:
        if isinstance(unit, str) and unit and rate is not None:
            try:
                rate = Decimal(str(rate))
                if rate.is_finite() and rate >= 0:
                    size_unit, factor = _unit(unit.lower()) or (unit, "1")
                    return (rate / Decimal(factor)).quantize(_PRICE_PRECISION), size_unit
            except ArithmeticError:
                pass
    if per_pound:
        return None, "oz"
    return price_per_size(price, size), _size_unit(size)


class KrogerProvider:
    name = "kroger"

    def __init__(self, config: tuple[str, str, str, str] | None = None):
        self._config = config
        self._token_lock = Lock()
        self._access_token = None
        self._expires_at = 0.0
        self._credentials = None

    def _token(self, client, credentials):
        with self._token_lock:
            now = monotonic()
            if self._credentials == credentials and self._access_token and now < self._expires_at:
                return self._access_token
            response = client.post(
                "/v1/connect/oauth2/token", auth=credentials,
                data={"grant_type": "client_credentials", "scope": "product.compact"},
            )
            response.raise_for_status()
            data = _mapping(response.json())
            token = data.get("access_token")
            if not isinstance(token, str) or not token.strip():
                raise ValueError("Kroger did not return an access token")
            try:
                expires_in = max(float(data.get("expires_in", 0)), 0)
            except (TypeError, ValueError, OverflowError):
                expires_in = 0
            self._access_token = token
            self._credentials = credentials
            self._expires_at = now + expires_in - min(expires_in / 2, 30)
            return token

    def search(self, term: str, *, limit: int = LIMIT) -> list[ProductMatch]:
        term = " ".join(term.split()[:8])
        if not term or limit <= 0:
            return []
        config = self._config if self._config is not None else get_merged_config().kroger_config
        client_id, client_secret, location_id, fulfillment = config
        if not (client_id and client_secret and location_id):
            raise IntegrationUnavailable(
                "Set KROGER_CLIENT_ID, KROGER_CLIENT_SECRET and KROGER_LOCATION_ID to use Kroger."
            )
        params = {"filter.term": term, "filter.limit": min(limit, 50), "filter.locationId": location_id}
        if fulfillment:
            params["filter.fulfillment"] = fulfillment
        try:
            with httpx.Client(base_url="https://api.kroger.com", timeout=6) as client:
                token = self._token(client, (client_id, client_secret))
                response = client.get(
                    "/v1/products", headers={"Authorization": f"Bearer {token}"}, params=params,
                )
                response.raise_for_status()
                data = _mapping(response.json()).get("data")
            if not isinstance(data, list):
                raise ValueError("Expected a Kroger product list")
        except (httpx.HTTPError, ValueError) as exc:
            raise IntegrationUnavailable("Kroger catalog lookup is unavailable.") from exc
        matches = []
        for product in _records(data):
            categories = product.get("categories")
            category = "Uncategorized"
            if isinstance(categories, list):
                category = next((c for c in categories if isinstance(c, str) and c), category)
            variants = []
            for item in _records(product.get("items")):
                size = item.get("size")
                price = _mapping(item.get("price")).get("regular")
                status = _mapping(item.get("inventory")).get("stockLevel") or "UNKNOWN"
                match = _match(
                    self.name, product.get("productId"), product.get("description"),
                    category=category, size=size, price=price,
                    unit_price=price_per_size(price, size), size_unit=_size_unit(size), stock_status=status,
                )
                if match is not None:
                    variants.append(match)
            if variants:
                matches.append(min(variants, key=lambda match: _match_order(match, prefer_confirmed=True)))
        return matches[:limit]


def _money(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and amount >= 0:
            return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except ArithmeticError:
        pass
    return None


def _offer(price, quantity):
    price = _money(price)
    if price is None:
        return None, None
    return price, quantity if type(quantity) is int and quantity > 1 else 1


def _whole_foods_size(product, name):
    uom = product.get("uom")
    if isinstance(uom, str) and uom.strip():
        return f"1 {uom.strip()}"[:80]
    head = re.sub(r"(?i)(\d)-(?=(?:ounce|oz)\b)", r"\1 ", name.split("|")[0])
    sizes = []
    for part in map(str.strip, re.split(r"(?i)[,()]| - |/(?=\s*[\d.]+\s*cups?\b)", head)):
        if _NUTRIENT.search(part):
            continue
        if not _size_unit(part):
            trailing = _TRAILING_SIZE.search(part)
            part = trailing[0] if trailing else ""
        unit = _size_unit(part)
        if unit and not (unit == "fl oz" and _CAPACITY.search(head)):
            sizes.append(part)
    if not sizes:
        return None
    # A weight or volume says more than a trailing "1 Count".
    size = next((part for part in reversed(sizes) if _size_unit(part) != "ct"), sizes[-1])
    if not _MULTIPLIED.match(size):
        count = _whole_foods_pack(head, size)
        if count is None:
            return None
        if count > 1:
            size = f"{count} x {size}"
    return size if len(size) <= 80 and _size_unit(size) else None


def _whole_foods_pack(head, size):
    """Return how many of `size` are sold, or None when the title does not say."""
    quoted = re.escape(size)
    total = rf"\btotal(?: of| volume)?:?\s*{quoted}|(?<![\d.]){quoted}\s*\(?(?:in )?total\b"
    if re.search(total, head, re.IGNORECASE) or re.search(r"\btotal\b", size, re.IGNORECASE):
        return 1
    if pack_of := _PACK_OF.search(head):
        return int(pack_of[1])
    amount, unit = _size_amount(size)
    if unit == "fl oz":
        # "16 FZ, 2 Cups" measures the volume in 8 fl oz cups.
        head = _CUPS.sub(lambda cups: "" if Decimal(cups[1]) * 8 == amount else cups[0], head)
    counts = {int(match[1]) for match in _PACK.finditer(head) if int(match[1]) >= 2}
    if unit == "ct":
        counts.discard(amount)
    # Drinks list one container's volume. Weights, counts and dairy volumes are
    # listed per item on some products and as the pack total on others.
    if unit == "fl oz" and len(counts) == 1 and not _DAIRY.search(head):
        return counts.pop()
    return None if counts or _UNKNOWN_PACK.search(head) else 1


def _whole_foods_match(product):
    slug, name = product.get("slug"), product.get("name")
    if not isinstance(slug, str) or not isinstance(name, str):
        return None
    asin = slug.rsplit("-", 1)[-1].upper()
    if not is_asin(asin):
        return None
    regular = _money(product.get("regularPrice"))
    sale, sale_quantity = _offer(product.get("salePrice"), product.get("saleMultiple"))
    prime, prime_quantity = _offer(product.get("incrementalSalePrice"), product.get("primeMultiple"))
    # Multi-buy and Prime offers are conditional, so they never set the item price.
    price = sale if sale_quantity == 1 else regular
    size = _whole_foods_size(product, name)
    brand = product.get("brand")
    return _match(
        "whole_foods", asin, name.strip()[:400],
        brand=brand.strip()[:200] or None if isinstance(brand, str) else None,
        size=size, price=price, unit_price=price_per_size(price, size), size_unit=_size_unit(size),
        stock_status="UNKNOWN", regular_price=regular, sale_price=sale, sale_quantity=sale_quantity,
        prime_price=prime, prime_quantity=prime_quantity,
    )


class WholeFoodsProvider:
    name = "whole_foods"

    def __init__(self, store_id: str):
        self._store_id = store_id

    def search(self, term: str, *, limit: int = LIMIT) -> list[ProductMatch]:
        term = term.strip()
        if not term or limit <= 0:
            return []
        if not is_store_id(self._store_id):
            raise IntegrationUnavailable("Set WHOLE_FOODS_STORE_ID to use Whole Foods.")
        try:
            with httpx.Client(base_url="https://www.wholefoodsmarket.com", timeout=6) as client:
                response = client.get("/api/search", params={
                    "text": term, "store": self._store_id, "limit": min(limit, _WHOLE_FOODS_MAX_LIMIT),
                })
                response.raise_for_status()
                results = _mapping(response.json()).get("results")
            if not isinstance(results, list):
                raise ValueError("Expected a Whole Foods result list")
        except (httpx.HTTPError, ValueError) as exc:
            raise IntegrationUnavailable("Whole Foods catalog lookup is unavailable.") from exc
        matches = [match for product in _records(results) if (match := _whole_foods_match(product))]
        return matches[:limit]


_AZURE = AzureStandardProvider()


@lru_cache(maxsize=1)
def _kroger_provider(config: tuple[str, str, str, str]) -> KrogerProvider:
    return KrogerProvider(config)


def configured_grocery_providers(db: DB = None) -> dict[ProviderName, GroceryProvider]:
    config = get_merged_config(db)
    adapters = get_grocery_providers()
    if config.azure_standard_enabled:
        adapters["azure_standard"] = _AZURE
    if config.is_provider_configured("kroger"):
        adapters["kroger"] = _kroger_provider(config.kroger_config)
    if config.is_provider_configured("whole_foods"):
        adapters["whole_foods"] = WholeFoodsProvider(config.whole_foods_store_id)
    return adapters
