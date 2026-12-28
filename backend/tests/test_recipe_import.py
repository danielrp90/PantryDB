import asyncio
import gzip
import json
import socket
import threading
import time

import httpx
import pytest

from app import recipe_import, recipes
from app.ingredients import ingredient_name
from app.main import app
from app.recipe_import import get_import_transport

PUBLIC = "93.184.216.34"
PREVIEW = "/api/recipes/import/preview"
UNSAFE = "Enter the address of a public http or https web page."
DOWNLOAD = "The recipe page could not be downloaded."
NO_RECIPE = "No recipe was found on that page."


@pytest.fixture
def dns(monkeypatch):
    hosts = {"recipes.example": [PUBLIC], "www.other.example": ["2606:4700::1111"]}

    real = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, bytes):
            host = host.decode()
        if host in hosts:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in hosts[host]]
        # IP literals (including forms like 127.1) resolve offline; any other name is unknown.
        return real(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return hosts


@pytest.fixture
def web(dns, monkeypatch):
    """Serve every outbound import request from `web.handler`; no test touches the network."""
    class Web:
        requests = []
        handler = staticmethod(lambda request: page(recipe_html()))

    def handle(request):
        Web.requests.append(request)
        return Web.handler(request)

    monkeypatch.setitem(app.dependency_overrides, get_import_transport, lambda: httpx.MockTransport(handle))
    return Web


def recipe_html(**overrides):
    recipe = {
        "@context": "https://schema.org", "@type": "Recipe", "name": "Garlic &amp; Chicken",
        "recipeIngredient": [
            "1 lb boneless, skinless Chicken   Breast", "3 cloves garlic, minced",
            "2 tbsp olive oil", "Salt, to taste",
        ],
        "recipeYield": "4",
        "recipeInstructions": [
            {"@type": "HowToStep", "text": "Brown the chicken."},
            {"@type": "HowToSection", "name": "Sauce", "itemListElement": [
                {"@type": "HowToStep", "text": "Add the garlic."},
            ]},
        ],
        **overrides,
    }
    return f'<html><head><script type="application/ld+json">{json.dumps(recipe)}</script></head></html>'


def page(body, status=200, headers=None):
    async def stream():
        yield body.encode() if isinstance(body, str) else body

    return httpx.Response(status, headers={"content-type": "text/html; charset=utf-8", **(headers or {})},
                          content=stream())


def preview(client, url="https://recipes.example/dinner"):
    return client.post(PREVIEW, json={"url": url})


def test_preview_then_save_matches_the_pantry(signed_in, web):
    signed_in.post("/api/pantry", json={"name": "Chicken Breast"}).raise_for_status()
    signed_in.post("/api/pantry", json={"name": "Garlic"}).raise_for_status()

    result = preview(signed_in, " https://recipes.example/dinner?id=1#comments ").raise_for_status().json()
    assert result == {
        "name": "Garlic & Chicken", "source": "recipes.example", "url": "https://recipes.example/dinner?id=1",
        "ingredients": [
            {"original": "1 lb boneless, skinless Chicken Breast", "name": "chicken breast"},
            {"original": "3 cloves garlic, minced", "name": "garlic"},
            {"original": "2 tbsp olive oil", "name": "olive oil"},
            {"original": "Salt, to taste", "name": "salt"},
        ],
        "servings": "4 servings",
        "instructions": ["Brown the chicken.", "Sauce", "Add the garlic."],
    }
    assert signed_in.get("/api/recipes").json() == []

    saved = signed_in.post("/api/recipes", json={
        **result, "ingredients": [item["name"] for item in result["ingredients"][:3]],
    }).raise_for_status().json()
    assert saved["url"] == result["url"]
    assert saved["found_ingredients"] == ["chicken breast", "garlic"]
    assert saved["missing_ingredients"] == ["olive oil"]
    assert (saved["servings"], saved["instructions"]) == (result["servings"], result["instructions"])
    assert signed_in.get("/api/recipes").json() == [saved]
    meal = signed_in.post("/api/meal-plans", json={"recipe_id": saved["id"], "scheduled_date": "2030-01-01"})
    assert meal.raise_for_status().json()["recipe"] == saved


@pytest.mark.parametrize(("servings", "instructions"), [(None, None), ("", []), ("  ", None)])
def test_missing_servings_and_instructions_save_as_null(signed_in, servings, instructions):
    saved = signed_in.post("/api/recipes", json={
        "name": "Toast", "servings": servings, "instructions": instructions,
    }).raise_for_status().json()
    assert (saved["servings"], saved["instructions"]) == (None, None)


@pytest.mark.parametrize("field", [
    {"servings": "x" * 101}, {"instructions": ["x"] * 101}, {"instructions": ["x" * 2001]},
    {"instructions": [" "]}, {"instructions": "Toast it."},
])
def test_save_rejects_invalid_servings_and_instructions(signed_in, field):
    assert signed_in.post("/api/recipes", json={"name": "Toast", **field}).status_code == 422


def test_preview_without_servings_or_instructions(signed_in, web):
    web.handler = lambda _: page(recipe_html(recipeYield=None, recipeInstructions=[]))
    result = preview(signed_in).raise_for_status().json()
    assert (result["servings"], result["instructions"]) == (None, None)


def test_long_servings_and_instructions_are_truncated_to_saveable_limits(signed_in, web):
    web.handler = lambda _: page(recipe_html(
        recipeYield="serves " + "many " * 50, recipeInstructions=[{"@type": "HowToStep", "text": "y" * 3000}] * 120,
    ))
    result = preview(signed_in).raise_for_status().json()
    assert len(result["servings"] or "") <= 100
    assert len(result["instructions"]) == 100 and result["instructions"][0] == "y" * 2000
    signed_in.post("/api/recipes", json={
        **result, "ingredients": [item["name"] for item in result["ingredients"]],
    }).raise_for_status()


def test_connects_to_the_validated_address_with_the_original_host(signed_in, web):
    preview(signed_in).raise_for_status()
    request = web.requests[0]
    assert request.url.host == PUBLIC
    assert request.headers["host"] == "recipes.example"
    assert request.extensions["sni_hostname"] == "recipes.example"


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://recipes.example/x", "recipes.example/x", "https://", "http://[bad",
    "https://user:password@recipes.example/", "http://recipes.example:8000/", "https://recipes.example:22/",
    "http://127.0.0.1/", "http://127.1/", "http://2130706433/", "http://0.0.0.0/", "http://10.0.0.5/",
    "http://172.16.0.1/", "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data/",
    "http://100.100.100.100/", "http://224.0.0.1/", "http://[::1]/", "http://[::]/", "http://[fe80::1]/",
    "http://[fd00::1]/", "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::a9fe:a9fe]/", "http://[2002:7f00:1::]/",
])
def test_rejects_unsafe_urls_without_connecting(signed_in, web, url):
    response = preview(signed_in, url)
    assert (response.status_code, response.json()) == (422, {"detail": UNSAFE})
    assert web.requests == []


@pytest.mark.parametrize("addresses", [["10.1.2.3"], [PUBLIC, "127.0.0.1"]])
def test_rejects_names_resolving_to_any_private_address(signed_in, web, dns, addresses):
    dns["internal.example"] = addresses
    assert preview(signed_in, "http://internal.example/").status_code == 422
    assert web.requests == []


def test_follows_redirects_and_revalidates_each_hop(signed_in, web):
    web.handler = lambda request: (
        page("", 302, {"location": "https://www.other.example/final"}) if request.url.path == "/dinner"
        else page(recipe_html())
    )
    result = preview(signed_in).raise_for_status().json()
    assert (result["url"], result["source"]) == ("https://www.other.example/final", "other.example")
    assert web.requests[1].headers["host"] == "www.other.example"


@pytest.mark.parametrize("location", ["http://127.0.0.1/admin", "//169.254.169.254/", "file:///etc/passwd"])
def test_rejects_redirects_to_unsafe_targets(signed_in, web, location):
    web.handler = lambda request: page("", 301, {"location": location})
    assert preview(signed_in).status_code == 422
    assert len(web.requests) == 1


def test_redirect_loops_are_bounded(signed_in, web):
    web.handler = lambda request: page("", 302, {"location": "/again"})
    assert preview(signed_in).status_code == 502
    assert len(web.requests) == recipe_import.MAX_REDIRECTS + 1


def test_tries_the_next_address_when_one_cannot_connect(signed_in, web, dns):
    dns["recipes.example"] = ["2606:4700::1111", PUBLIC]

    def handler(request):
        if request.url.host != PUBLIC:
            raise httpx.ConnectError("unreachable", request=request)
        return page(recipe_html())

    web.handler = handler
    assert preview(signed_in).status_code == 200


def raise_timeout(request):
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize("handler", [
    raise_timeout,
    lambda _: page("", 404),
    lambda _: page("", 302),
    lambda _: page("%PDF", headers={"content-type": "application/pdf"}),
    lambda _: page("x", headers={"content-encoding": "br"}),
    lambda _: page("not gzip", headers={"content-encoding": "gzip"}),
])
def test_download_failures(signed_in, web, handler):
    web.handler = handler
    response = preview(signed_in)
    assert (response.status_code, response.json()) == (502, {"detail": DOWNLOAD})


def test_unknown_host_is_a_download_failure(signed_in, web):
    assert preview(signed_in, "https://missing.example/").status_code == 502


def test_whole_request_has_a_deadline(signed_in, web, monkeypatch):
    async def stall(url):
        await asyncio.sleep(5)

    monkeypatch.setattr(recipe_import, "_resolve", stall)
    monkeypatch.setattr(recipe_import, "TOTAL_TIMEOUT", 0.05)
    assert preview(signed_in).status_code == 502


@pytest.mark.parametrize("compressed", [False, True])
def test_page_size_is_limited(signed_in, web, monkeypatch, compressed):
    monkeypatch.setattr(recipe_import, "MAX_PAGE_BYTES", 1000)
    body = recipe_html() + " " * 100_000
    headers = {"content-encoding": "gzip"} if compressed else {}
    web.handler = lambda _: page(gzip.compress(body.encode()) if compressed else body, headers=headers)
    assert preview(signed_in).status_code == 502


def test_reads_gzip_pages(signed_in, web):
    web.handler = lambda _: page(gzip.compress(recipe_html().encode()), headers={"content-encoding": "gzip"})
    assert preview(signed_in).raise_for_status().json()["name"] == "Garlic & Chicken"


@pytest.mark.parametrize("html", [
    "", "<html><title>Hello</title></html>", '<script type="application/ld+json">{broken</script>',
    recipe_html(recipeIngredient=[]), recipe_html(**{"@type": "Article"}),
])
def test_pages_without_a_recipe(signed_in, web, html):
    web.handler = lambda _: page(html)
    response = preview(signed_in)
    assert (response.status_code, response.json()) == (422, {"detail": NO_RECIPE})


def test_graph_data_and_preview_limits_are_saveable(signed_in, web):
    recipe = {"@type": "Recipe", "recipeIngredient": ["For the sauce:", "x" * 300, *[f"item {n}" for n in range(120)]]}
    html = json.dumps({"@context": "https://schema.org", "@graph": [recipe]})
    web.handler = lambda _: page(f'<script type="application/ld+json">{html}</script>')
    result = preview(signed_in).raise_for_status().json()
    assert result["name"] == "recipes.example"
    names = [item["name"] for item in result["ingredients"]]
    assert len(names) == 100 and names[0] == "x" * 200
    signed_in.post("/api/recipes", json={**result, "ingredients": names}).raise_for_status()


def test_preview_caps_original_ingredient_text(signed_in, web):
    line = "1 cup " + "a" * 600
    web.handler = lambda _: page(recipe_html(recipeIngredient=[line]))
    result = preview(signed_in).raise_for_status().json()
    assert result["ingredients"] == [{"original": line[:500], "name": "a" * 200}]


def test_preview_requires_a_session_and_a_url(client, web):
    assert preview(client).status_code == 401
    client.post("/api/auth/dev-login").raise_for_status()
    assert client.post(PREVIEW, json={}).status_code == 422
    assert preview(client, "https://recipes.example/" + "a" * 2048).status_code == 422
    assert client.post(PREVIEW, json={"url": "https://recipes.example/"},
                       headers={"origin": "https://evil.example"}).status_code == 403
    assert web.requests == []


@pytest.mark.parametrize(("line", "name"), [
    ("2 cups all-purpose flour, sifted", "all-purpose flour"),
    ("1 (15 ounce) can black beans, rinsed and drained", "black beans"),
    ("1/2 cup (1 stick) unsalted butter, softened", "unsalted butter"),
    ("1 14-ounce can coconut milk", "coconut milk"),
    ("1½ lbs. ground beef", "ground beef"),
    ("200g/7oz plain flour", "plain flour"),
    ("2 x 400g tins chopped tomatoes", "tomatoes"),
    ("1 cup plus 2 tbsp sugar", "sugar"),
    ("1 cup 2% milk", "2% milk"),
    ("a pinch of salt", "salt"),
    ("3-4 ripe bananas, mashed", "bananas"),
    ("freshly ground black pepper", "black pepper"),
    ("2 garlic cloves", "garlic"),
    ("1 cup half-and-half", "half-and-half"),
    ("7up", "7up"),
    ("Cloves", "cloves"),
    ("  Olive   Oil ", "olive oil"),
    ("2 cups", "2 cups"),
    ("caster sugar to serve (optional)", "caster sugar"),
    ("1 tbsp oil plus a little extra for frying", "oil"),
    ("1 cup 00 flour", "00 flour"),
    ("1 package 8 to 10 oz egg noodles", "egg noodles"),
    ("1 package 8 1/2 to 10 1/2 oz egg noodles", "egg noodles"),
    ("1 package 8-10 oz egg noodles", "egg noodles"),
    ("1 bag 1 1/2 to 2 lbs potatoes", "potatoes"),
    ("500g 00 flour", "00 flour"),
    ("00 flour, for dusting", "00 flour"),
    ("1 lb 2 1/2 oz beef", "beef"),
    ("1 cup plus 2 tablespoons sugar", "sugar"),
    ("½-inch piece ginger", "ginger"),
    ("1½-inch piece ginger", "ginger"),
    ("¼-pound butter", "butter"),
    ("¾-ounce yeast", "yeast"),
])
def test_ingredient_names(line, name):
    assert ingredient_name(line) == name


@pytest.mark.parametrize(("content_type", "meta"), [
    ("text/html", '<meta charset="windows-1252">'),
    ("text/html", '<meta http-equiv="Content-Type" content="text/html; charset=windows-1252">'),
    ("text/html; charset=windows-1252", '<meta charset="utf-8">'),
])
def test_decodes_the_declared_charset(signed_in, web, content_type, meta):
    recipe = {"@context": "https://schema.org", "@type": "Recipe", "name": "Crème brûlée",
              "recipeIngredient": ["2 jalapeños"]}
    body = f'{meta}<script type="application/ld+json">{json.dumps(recipe, ensure_ascii=False)}</script>'
    web.handler = lambda _: page(body.encode("windows-1252"), headers={"content-type": content_type})
    result = preview(signed_in).raise_for_status().json()
    assert (result["name"], result["ingredients"][0]["name"]) == ("Crème brûlée", "jalapeños")


@pytest.mark.parametrize("charset", ["utf-16", "no-such-charset", "rot13"])
def test_unusable_meta_charset_falls_back_to_utf8(signed_in, web, charset):
    body = f'<meta charset="{charset}">' + recipe_html()
    web.handler = lambda _: page(body, headers={"content-type": "text/html"})
    assert preview(signed_in).raise_for_status().json()["name"] == "Garlic & Chicken"


@pytest.mark.parametrize("context", [
    {"@vocab": "https://schema.org/"},
    {"@vocab": "http://www.schema.org/"},
    [{"@language": "en"}, {"@vocab": "https://schema.org/"}],
])
def test_accepts_a_schema_org_vocabulary_context(signed_in, web, context):
    html = recipe_html(**{"@context": context, "recipeInstructions": "Say SLASH twice."})
    web.handler = lambda _: page(html.replace("SLASH", r"<\/script>"))
    result = preview(signed_in).raise_for_status().json()
    assert result["name"] == "Garlic & Chicken" and result["ingredients"]
    # recipe-scrapers drops the tag itself; the words after it show the script was not cut short.
    assert [" ".join(step.split()) for step in result["instructions"]] == ["Say twice."]


def test_rejects_a_foreign_vocabulary_context(signed_in, web):
    web.handler = lambda _: page(recipe_html(**{"@context": {"@vocab": "https://schema.org.example/"}}))
    assert preview(signed_in).status_code == 422


def test_each_script_is_serialized_once(monkeypatch):
    calls = []
    dumps = json.dumps
    node = {"@context": {"@vocab": "https://schema.org/"}, "@type": "Thing"}
    html = f'<script type="application/ld+json">{dumps([node] * 50)}</script>'
    monkeypatch.setattr(recipe_import.json, "dumps", lambda data: calls.append(data) or dumps(data))
    assert "@vocab" not in recipe_import._expand_vocabulary(html)
    assert len(calls) == 1


@pytest.mark.parametrize("vocabulary", ["http://[bad", ["x"], None])
def test_malformed_vocabulary_does_not_block_other_scripts(signed_in, web, vocabulary):
    broken = json.dumps({"@context": {"@vocab": vocabulary}, "@type": "Thing"})
    recipe = recipe_html(**{"@context": {"@vocab": "https://schema.org/"}})
    web.handler = lambda _: page(f'<script type="application/ld+json">{broken}</script>{recipe}')
    assert preview(signed_in).raise_for_status().json()["name"] == "Garlic & Chicken"


@pytest.mark.parametrize("comment", [
    '<!-- <meta charset="utf-8"> -->',
    '<!--\n<meta charset="utf-8">\n-->',
    "<!-->",
    f'<!-- {"x" * 5000} <meta charset="utf-8"> -->',
])
def test_ignores_commented_out_charsets(signed_in, web, comment):
    recipe = {"@context": "https://schema.org", "@type": "Recipe", "name": "Crème", "recipeIngredient": ["salt"]}
    body = (f'{comment}<meta charset="windows-1252">'
            f'<script type="application/ld+json">{json.dumps(recipe, ensure_ascii=False)}</script>')
    web.handler = lambda _: page(body.encode("windows-1252"), headers={"content-type": "text/html"})
    assert preview(signed_in).raise_for_status().json()["name"] == "Crème"


@pytest.mark.parametrize("line", [
    "1 cup " + "1 to " * 100_000, "1 cup " + "2 " * 100_000, "1 cup " + "9" * 100_000, "(" * 100_000,
])
def test_adversarial_ingredient_lines_are_handled_quickly(line):
    started = time.monotonic()
    ingredient_name(line)
    assert time.monotonic() - started < 1


def test_ingredient_names_are_normalized_off_the_event_loop(signed_in, web, monkeypatch):
    on_loop = []

    def record(line):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return line

    monkeypatch.setattr(recipes, "ingredient_name", record)
    preview(signed_in).raise_for_status()
    assert on_loop and not any(on_loop)


@pytest.mark.parametrize("head", [
    "<style>" + "a" * 10_000 + '</style><meta charset="windows-1252">',
    "<style>" + "a" * 60_000 + '</style><META http-equiv="Content-Type" content="text/html; charset=windows-1252">',
    '<?xml version="1.0" encoding="windows-1252"?>',
])
def test_finds_charsets_declared_deep_in_the_prefix(signed_in, web, head):
    recipe = {"@context": "https://schema.org", "@type": "Recipe", "name": "Soup", "recipeIngredient": ["2 jalapeños"]}
    body = f'{head}<script type="application/ld+json">{json.dumps(recipe, ensure_ascii=False)}</script>'
    web.handler = lambda _: page(body.encode("windows-1252"), headers={"content-type": "text/html"})
    result = preview(signed_in).raise_for_status().json()
    assert result["ingredients"][0]["name"] == "jalapeños"


def test_charset_sniffing_stays_fast_on_unclosed_tags():
    body = b"<meta " * 11_000
    started = time.monotonic()
    response = page(body, headers={"content-type": "text/html"})
    asyncio.run(recipe_import._read_page(response))
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("declared_in", ["header", "meta"])
@pytest.mark.parametrize("charset", ["punycode", "idna", "unicode_escape", "raw_unicode_escape", "utf-7", "rot13"])
def test_only_web_encodings_are_decoded(declared_in, charset):
    text = "caf\u00e9 \\u0041 +AEE-"
    meta = f'<meta charset="{charset}">' if declared_in == "meta" else ""
    content_type = "text/html" if meta else f"text/html; charset={charset}"
    response = page(meta + text, headers={"content-type": content_type})
    assert asyncio.run(recipe_import._read_page(response)) == meta + text


@pytest.mark.parametrize("charset", ["latin-1", "windows-1251", "koi8-r", "shift_jis", "gb18030", "utf-16"])
def test_web_encodings_are_still_decoded(charset):
    text = {"latin-1": "caf\u00e9", "windows-1251": "\u0441\u0443\u043f", "koi8-r": "\u0441\u0443\u043f"}.get(charset, "plain")
    response = page(text.encode(charset), headers={"content-type": f"text/html; charset={charset}"})
    assert asyncio.run(recipe_import._read_page(response)) == text


def test_decoding_runs_off_the_event_loop(signed_in, web, monkeypatch):
    threads = {}
    decode = recipe_import._decode

    def record(*args):
        try:
            asyncio.get_running_loop()
            threads["on_loop"] = True
        except RuntimeError:
            threads["on_loop"] = False
        return decode(*args)

    monkeypatch.setattr(recipe_import, "_decode", record)
    preview(signed_in).raise_for_status()
    assert threads == {"on_loop": False}


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_wire_bytes_are_capped(monkeypatch, encoding):
    monkeypatch.setattr(recipe_import, "MAX_PAGE_BYTES", 1000)
    sent = []

    async def endless():
        if encoding == "gzip":
            yield gzip.compress(b"small page")
        while len(sent) < 100:
            sent.append(None)
            yield b"x" * 65536

    response = httpx.Response(200, headers={"content-type": "text/html", "content-encoding": encoding},
                              content=endless())
    with pytest.raises(recipe_import.FetchFailed):
        asyncio.run(recipe_import._read_page(response))
    assert len(sent) <= 1


def wait_for_free_slots():
    taken = [recipe_import._parse_slots.acquire(timeout=5) for _ in range(recipe_import.PARSE_WORKERS)]
    for acquired in taken:
        if acquired:
            recipe_import._parse_slots.release()
    assert all(taken)


def test_slow_parsing_times_out_and_concurrency_stays_bounded(signed_in, web, monkeypatch):
    release = threading.Event()
    running = []

    def stuck(html, url):
        running.append(threading.current_thread().name)
        release.wait(10)
        raise recipe_import.NoRecipe

    monkeypatch.setattr(recipes, "parse_recipe", stuck)
    monkeypatch.setattr(recipe_import, "PARSE_TIMEOUT", 0.05)
    try:
        for _ in range(recipe_import.PARSE_WORKERS):
            response = preview(signed_in)
            assert (response.status_code, response.json()["detail"]) == (422, "That page took too long to read.")
        # The abandoned threads still hold their slots.
        response = preview(signed_in)
        assert (response.status_code, response.json()["detail"]) == (503, "Recipe import is busy. Try again in a moment.")
        assert len(running) == recipe_import.PARSE_WORKERS
        assert all(name.startswith("recipe-parse") for name in running)
    finally:
        release.set()
    wait_for_free_slots()


def test_parsing_slots_are_released_after_success_and_failure(signed_in, web):
    for _ in range(recipe_import.PARSE_WORKERS + 1):
        preview(signed_in).raise_for_status()
    web.handler = lambda _: page("<html></html>")
    for _ in range(recipe_import.PARSE_WORKERS + 1):
        assert preview(signed_in).status_code == 422
    wait_for_free_slots()
