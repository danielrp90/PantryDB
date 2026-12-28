from base64 import b64decode
from binascii import Error as Base64Error
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from email.utils import parseaddr
from html.parser import HTMLParser
import re
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from .normalization import normalize

Provider = Literal["walmart", "whole_foods", "publix"]
MAX_MIME_PARTS = 100
MAX_ENCODED_BODY = 1_400_000
MAX_RECEIPT_ITEMS = 200
MAX_QUANTITY = Decimal("999999999.999")
WALMART_ITEM_ID = r"[0-9]{1,20}"
DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
WALMART_LINK = re.compile(
    rf"(?<![^\s([{{<|])(?:(?:https?:)?//)?(?:{DOMAIN_LABEL}\.)*walmart\.com/[^\s<>|\[\]]+", re.I,
)
URL = re.compile(r"(?:https?://|//)[^\s<>|\[\]]+", re.I)
ITEM_PARAM = re.compile(r"(?<![\w?&.:/=%-])(?:usItemId|itemId)\s*=\s*(" + WALMART_ITEM_ID + r")\b", re.I)
ORDER_VALUE = (
    r"[\s|]*(?:number\b|no\b\.?|id\b|(?=[#:]))"
    r"[\s|:#]*(?:is\b[\s|:#]*)?"
    r"(?=[A-Z0-9-]{0,119}[0-9])([A-Z0-9][A-Z0-9-]{3,119})(?![A-Z0-9-]|[\s|]+items?\b)"
)
ORDER = re.compile(r"\border\b" + ORDER_VALUE, re.I)
PUBLIX_ORDER = re.compile(r"\b(?:receipt|transaction|order)\b" + ORDER_VALUE, re.I)
AUTH_RESULT = re.compile(r"^\s*(dkim|dmarc|spf)\s*=\s*pass(?=\s|$)", re.I)
AUTH_PROPERTY = re.compile(r'(?<!\S)([\w.]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^"\s]+))')
AMAZON_ORDER = re.compile(r"\b[0-9]{3}-[0-9]{7}-[0-9]{7}\b")
WHOLE_FOODS = re.compile(r"\bwhole\s+foods\b", re.I)
QUANTITY_VALUE = r"[0-9]{1,9}(?:\.[0-9]{1,3})?"
QUANTITY = re.compile(
    rf"\b(?:qty|quantity)\s*[:=]?\s*({QUANTITY_VALUE})(?![0-9.])|"
    rf"^\s*({QUANTITY_VALUE})\s*[x×]\s+|\s+[x×]\s*({QUANTITY_VALUE})(?=\s|[|$]|$)", re.I,
)
PRICE = re.compile(r"\$\s*((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,10})\.[0-9]{2})(?![0-9])")
REGISTER_PRICE = re.compile(r"(?:\s|\|)([0-9]{1,10}\.[0-9]{2})(?:\s+[A-Z])?\s*\|?\s*$")
PAYMENT_ROW = (
    r"payment\s+method\b|paid\s+with\b|ending\s+in\s+[0-9]|"
    r"(?:visa|master\s*card|amex|american\s+express|discover|(?:credit|debit)(?:\s+card)?|card|payment)\b"
    r"(?=\s*(?:ending\b|[*x×•#-]+\s*[0-9]|[0-9]{2,}\b|(?:\|\s*)*(?:\$|$)))"
)
NON_ITEM = re.compile(
    r"^(?:order\b|receipt\b|transaction\b|subtotal\b|sub\s+total\b|total\b|sales\s+tax\b|tax\b|"
    rf"amount\s+(?:paid|due)\b|{PAYMENT_ROW}|"
    r"leave\s+at\s+(?:the\s+)?door\b|delivery\s+instructions?\b|driver\s+tip\b|drop[-\s]+off\b|"
    r"savings\b|discount\b|(?:delivery|service)\s+fee\b|"
    r"tip\b|shipping\b|balance\b|price\b|view\s+(?:order|item)\b|"
    r"thank\s+you\b|welcome\b|club\s+publix\b|whole\s+foods\s+market\b|"
    r"walmart\s+(?:receipt|order)\b|items?\s*[:|]|product\s*[|:]\s*(?:qty|quantity))", re.I,
)
ITEM_HEADING = re.compile(r"^(?:(?:purchased |ordered )?items|items (?:purchased|ordered)|order items):?\s*$", re.I)


@dataclass(frozen=True)
class ReceiptItem:
    name: str
    quantity: Decimal
    price: Decimal | None
    us_item_id: str | None


@dataclass(frozen=True)
class Receipt:
    message_id: str
    provider: Provider
    order_id: str | None
    items: tuple[ReceiptItem, ...]

    @property
    def dedupe_key(self) -> str:
        if self.order_id:
            return f"{self.provider}:order:{self.order_id}"
        return f"{self.provider}:msg:{self.message_id}"


class ReceiptHTML(HTMLParser):
    blocks = {"br", "div", "li", "p", "tr", "h1", "h2", "h3", "section"}
    hidden = {"head", "script", "style"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.ignored: list[str] = []
        self.links: list[str] = []
        self.row_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag == "tr":
            self.row_depth += 1
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self.links.append(href if walmart_id(href) else "")
        if tag in self.blocks:
            self.text.append(" " if self.row_depth and tag != "tr" else "\n")

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if tag == "a" and self.links:
            href = self.links.pop()
            if href:
                self.text.append(f" {href} ")
        if tag in {"td", "th"}:
            self.text.append(" | ")
        elif tag in self.blocks:
            self.text.append(" " if self.row_depth and tag != "tr" else "\n")
        if tag == "tr" and self.row_depth:
            self.row_depth -= 1

    def handle_data(self, data):
        if not self.ignored:
            self.text.append((" " + " ".join(data.split())) if data.strip() else " ")


def walmart_id(text: str) -> str | None:
    for match in WALMART_LINK.finditer(text):
        raw = match[0].rstrip(".,;)>]}")
        if raw.startswith("//"):
            raw = "https:" + raw
        if not raw.lower().startswith(("https://", "http://")):
            raw = "https://" + raw
        try:
            url = urlsplit(raw)
            if not url.hostname or (url.hostname != "walmart.com" and not url.hostname.endswith(".walmart.com")):
                continue
            if re.match(r"^/ip/", url.path, re.I):
                item_id = url.path.rstrip("/").rsplit("/", 1)[-1]
                if re.fullmatch(WALMART_ITEM_ID, item_id):
                    return item_id
            for key, values in parse_qs(url.query).items():
                if key.lower() in {"usitemid", "itemid"} and re.fullmatch(WALMART_ITEM_ID, values[0]):
                    return values[0]
        except ValueError:
            continue
    bare = ITEM_PARAM.search(URL.sub("", text))
    return bare[1] if bare else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _headers(payload: dict, name: str) -> Iterator[str]:
    headers = payload.get("headers")
    if isinstance(headers, list):
        for header in headers:
            key, value = _dict(header).get("name"), _dict(header).get("value")
            if isinstance(key, str) and key.lower() == name and isinstance(value, str):
                yield value


def _header(payload: dict, name: str) -> str:
    return next(_headers(payload, name), "")


def _auth_clauses(header: str) -> list[str]:
    clauses = []
    part = []
    depth = 0
    quoted = escaped = False
    for char in header:
        if escaped:
            escaped = False
        elif char == "\\" and (quoted or depth):
            escaped = True
        elif char == '"' and not depth:
            quoted = not quoted
        elif char == "(" and not quoted:
            if depth == 0:
                part.append(" ")
            depth += 1
            continue
        elif char == ")" and depth:
            depth -= 1
            continue
        elif char == ";" and not (quoted or depth):
            clauses.append("".join(part))
            part = []
            continue
        if not depth:
            part.append(char)
    return [] if depth or quoted else [*clauses, "".join(part)]


def _acceptable_authentication(payload: dict, domain: str) -> bool:
    header = next((value for value in _headers(payload, "authentication-results")
                   if value.split(";", 1)[0].strip().lower() == "mx.google.com"), "")
    for clause in _auth_clauses(header)[1:]:
        result = AUTH_RESULT.match(clause)
        if result is None:
            continue
        method = result[1].lower()
        fields = {
            key.lower(): (quoted or bare).lower()
            for key, quoted, bare in AUTH_PROPERTY.findall(clause[result.end():])
        }
        if method == "dkim":
            value = fields.get("header.d", fields.get("header.i", "").rsplit("@", 1)[-1])
        elif method == "dmarc":
            value = fields.get("header.from", "")
        else:
            value = fields.get("smtp.mailfrom", "").rsplit("@", 1)[-1]
        signed_domain = value.rstrip(".")
        if re.fullmatch(rf"(?:{DOMAIN_LABEL}\.)*{re.escape(domain)}", signed_domain):
            return True
    return False


def _bodies(payload: dict) -> list[str]:
    plain, html = [], []
    stack = [payload]
    remaining = MAX_ENCODED_BODY
    for _ in range(MAX_MIME_PARTS):
        if not stack:
            break
        part = _dict(stack.pop())
        if "attachment" in _header(part, "content-disposition").lower() or part.get("filename"):
            continue
        kind = part.get("mimeType")
        children = part.get("parts")
        if isinstance(children, list):
            stack.extend(reversed(children[:MAX_MIME_PARTS]))
        data = _dict(part.get("body")).get("data")
        if kind not in ("text/plain", "text/html") or not isinstance(data, str) or len(data) > remaining:
            continue
        remaining -= len(data)
        try:
            decoded = b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True).decode("utf-8-sig")
            if kind == "text/plain":
                plain.append(decoded)
            else:
                parser = ReceiptHTML()
                parser.feed(decoded)
                parser.close()
                html.append("".join(parser.text))
        except (Base64Error, UnicodeError, ValueError):
            continue
    return ["\n".join(parts) for parts in (plain, html) if parts]


def _fields(
    line: str, capture_id: bool, register_prices: bool,
) -> tuple[str, Decimal | None, Decimal | None, str | None]:
    item_id = walmart_id(line) if capture_id else None
    line = URL.sub("", WALMART_LINK.sub("", line))
    if capture_id:
        line = ITEM_PARAM.sub("", line)
    qty = QUANTITY.search(line)
    quantity = Decimal(next(group for group in qty.groups() if group is not None)) if qty else None
    if qty:
        line = line[:qty.start()] + line[qty.end():]
    amount = PRICE.search(line) or (REGISTER_PRICE.search(line) if register_prices else None)
    price = Decimal(amount[1].replace(",", "")) if amount else None
    if price is not None and price > Decimal("9999999999.99"):
        price = None
    if amount:
        line = line[:amount.start()] + line[amount.end():]
    cols = [col.strip() for col in line.split("|") if col.strip()]
    if quantity is None and len(cols) > 1 and re.fullmatch(QUANTITY_VALUE, cols[-1]):
        quantity = Decimal(cols.pop())
    name = " ".join(cols).strip(" \t:–—-•*")
    name = re.sub(r"\b(?:price|each)\s*:?\s*$", "", name, flags=re.I).strip(" :–—-")
    return name, quantity, price, item_id


def _parse_items(
    body: str, *, capture_id: bool = False, register_prices: bool = False,
) -> list[tuple[str, Decimal | None, Decimal | None, str | None]]:
    items = []
    pending: tuple[str, Decimal | None, Decimal | None, str | None] | None = None
    in_items = False

    def flush():
        if pending is None:
            return
        name, quantity, price, item_id = pending
        if (in_items or quantity is not None or price is not None or item_id) and (
            quantity is None or 0 < quantity <= MAX_QUANTITY
        ):
            items.append(pending)

    for raw in body.splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        if ITEM_HEADING.fullmatch(line) or NON_ITEM.match(line.lstrip("•*- ")):
            flush()
            pending = None
            in_items = bool(ITEM_HEADING.fullmatch(line))
            continue
        if re.search(r"(?:-\s*\$|\$\s*-|\b(?:qty|quantity)\s*[:=]?\s*-\d)", line, re.I):
            flush()
            pending = None
            continue
        name, quantity, price, item_id = _fields(line, capture_id, register_prices)
        if name and re.search(r"[^\W\d_]", name) and len(name) <= 200 and name.isprintable():
            flush()
            pending = name, quantity, price, item_id
        elif not name and pending:
            old_name, old_qty, old_price, old_id = pending
            pending = (
                old_name,
                old_qty if quantity is None else quantity,
                old_price if price is None else price,
                old_id if item_id is None else item_id,
            )
        if len(items) > MAX_RECEIPT_ITEMS:
            return []
    flush()
    return items if len(items) <= MAX_RECEIPT_ITEMS else []


def _best_items(
    bodies: list[str], *, capture_id: bool = False, register_prices: bool = False,
) -> tuple[ReceiptItem, ...]:
    variants = [_parse_items(body, capture_id=capture_id, register_prices=register_prices) for body in bodies]
    best = max(variants, key=lambda lines: (len(lines), sum(bool(item_id) for _, _, _, item_id in lines)), default=[])
    quantities: dict[str, Decimal] = {}
    ids: dict[str, set[str]] = {}
    if capture_id:
        if variants and best is not variants[0]:
            text_names = Counter(normalize(name) for name, _, _, _ in variants[0])
            best_names = Counter(normalize(name) for name, _, _, _ in best)
            quantities = {
                key: quantity for name, quantity, _, _ in variants[0]
                if quantity is not None and text_names[key := normalize(name)] == best_names[key] == 1
            }
        for variant in variants:
            for name, _, _, item_id in variant:
                if item_id:
                    ids.setdefault(normalize(name), set()).add(item_id)
    items = []
    for name, quantity, price, item_id in best:
        key = normalize(name)
        quantity = quantities.get(key, quantity)
        if not item_id and len(matches := ids.get(key, set())) == 1:
            item_id = next(iter(matches))
        items.append(ReceiptItem(name, quantity if quantity is not None else Decimal(1), price, item_id))
    return tuple(items)


def parse_walmart(subject: str, bodies: list[str]) -> tuple[str | None, tuple[ReceiptItem, ...]]:
    match = ORDER.search("\n".join([subject, *bodies]))
    return match[1] if match else None, _best_items(bodies, capture_id=True)


def parse_whole_foods(subject: str, bodies: list[str]) -> tuple[str | None, tuple[ReceiptItem, ...]]:
    text = "\n".join([subject, *bodies])
    if not WHOLE_FOODS.search(text):
        return None, ()
    amazon_order = AMAZON_ORDER.search(text)
    order = ORDER.search(text) if not amazon_order else None
    order_id = amazon_order[0] if amazon_order else order[1] if order else None
    return order_id, _best_items(bodies)


def parse_publix(subject: str, bodies: list[str]) -> tuple[str | None, tuple[ReceiptItem, ...]]:
    text = "\n".join([subject, *bodies])
    match = PUBLIX_ORDER.search(text)
    if not match and not re.search(r"\b(?:e[- ]?receipt|receipt)\b", text, re.I):
        return None, ()
    return match[1] if match else None, _best_items(bodies, register_prices=True)


def parse_message(message_id: str, message: dict) -> Receipt | None:
    payload = _dict(message.get("payload"))
    sender = parseaddr(_header(payload, "from"))[1].lower()
    subject = _header(payload, "subject")
    if re.search(r"\b(?:cancell?ed|cancellation|refund(?:ed)?|return confirmation)\b", subject, re.I):
        return None
    if sender == "receipts@walmart.com":
        provider, parse = "walmart", parse_walmart
    elif sender == "auto-confirm@amazon.com":
        provider, parse = "whole_foods", parse_whole_foods
    elif sender.endswith("@publix.com") and sender.count("@") == 1:
        provider, parse = "publix", parse_publix
    else:
        return None
    if not _acceptable_authentication(payload, sender.rsplit("@", 1)[1]):
        return None
    order_id, items = parse(subject, _bodies(payload))
    if not items:
        return None
    return Receipt(message_id, provider, order_id.upper() if order_id else None, items)
