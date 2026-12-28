"""Reduce a recipe's ingredient line to the name PantryDB matches against the pantry."""

import re

from .normalization import normalize

_UNITS = (
    r"(?:fl\.? ?oz|fluid ounces?|teaspoons?|tsps?|tablespoons?|tbsps?|tbs|cups?|c|pints?|pt|quarts?|qt|"
    r"gallons?|gal|ounces?|oz|pounds?|lbs?|grams?|g|kilograms?|kg|milligrams?|mg|millilit(?:er|re)s?|ml|"
    r"lit(?:er|re)s?|l|t|pinch(?:es)?|dash(?:es)?|drops?|handfuls?|cloves?|cans?|tins?|jars?|bottles?|"
    r"bags?|box(?:es)?|packs?|packets?|packages?|pkgs?|containers?|envelopes?|cartons?|sticks?|slices?|"
    r"pieces?|sprigs?|stalks?|ribs?|heads?|bunch(?:es)?|inch(?:es)?|cm)"
)
MAX_INGREDIENT_LINE_LENGTH = 500
_NUMBER = rf"(?!00\b)(?:\d+(?:[.,/⁄]\d+)?|[¼-¾⅐-⅞])(?!\d|%|(?!x\b|x\d|{_UNITS}\b)[a-z])"
_AMOUNT = re.compile(
    rf"(?:(?:about|approximately|approx\.?|heaping|scant|generous|level|rounded) )*"
    rf"(?:{_NUMBER}|(?:a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|half|dozen)(?= ))"
    rf" ?"
)
_UNIT = re.compile(rf"{_UNITS}(?![\w-])\.? ?")
_FRACTION = r"(?:\d+/\d+|[¼-¾⅐-⅞])"
# The rest of "8 1/2 to 10 oz" after its first number. No repetition, so matching cannot blow up.
_REST_OF_MEASUREMENT = re.compile(
    rf"(?:{_FRACTION} ?)?(?:(?:-|–|—|to |or |and |\+|&) ?{_NUMBER} ?(?:{_FRACTION} ?)?)?{_UNIT.pattern}"
)
_UNMEASURED_UNIT = re.compile(r"(?:pinch(?:es)?|dash(?:es)?|handfuls?|cloves?|cans?|sprigs?|bunch(?:es)?) of ")
_JOINER = re.compile(rf"(?:-|–|—|to |or |and |plus |x |\+|&|/) ?(?={_NUMBER}|a |an |half )")
_DESCRIPTOR = re.compile(
    r"(?:(?:extra[- ])?(?:small|medium|large)(?:[- ]sized?)?|ripe|fresh|boneless|skinless|"
    r"(?:(?:finely|roughly|coarsely|thinly|freshly|firmly|lightly) )+"
    r"(?:chopped|minced|diced|sliced|grated|shredded|crushed|ground|packed|beaten)|"
    r"chopped|minced|sliced|grated|melted|softened|beaten|peeled|packed)(?:,? and |, ?| )"
)
_SUFFIX = re.compile(
    r",? (?:to taste|as needed|as required|if desired|optional|divided|for (?:serving|garnish|frying|greasing|"
    r"dusting|drizzling|the \w+)|to (?:serve|garnish|decorate)|plus (?:more|extra|a little)|or (?:more )?to taste)\b.*$"
)


def ingredient_name(line: str) -> str:
    """Strip quantities, units and preparation notes; keep the normalized line if nothing is left."""
    line = line[:MAX_INGREDIENT_LINE_LENGTH]
    text = normalize(line).lstrip("-–—•*▢□ ")
    previous = None
    while text != previous:
        previous, text = text, re.sub(r"\([^()]*\)|\[[^\[\]]*\]", " ", text)
    text = normalize(re.sub(rf"(?<=[\d¼-¾⅐-⅞])-(?={_UNITS}\b)", " ", text))

    measured = after_unit = False
    previous = None
    while text != previous:
        previous = text
        # After a unit, a bare number belongs to the name ("1 cup 00 flour").
        if (amount := _AMOUNT.match(text)) and (not after_unit or _REST_OF_MEASUREMENT.match(text, amount.end())):
            text, measured, after_unit = text[amount.end():], True, False
        elif measured and (unit := _UNIT.match(text)):
            text, after_unit = text[unit.end():], True
        elif measured and (joiner := _JOINER.match(text)):
            text, after_unit = text[joiner.end():], False
        elif match := _UNMEASURED_UNIT.match(text) or _DESCRIPTOR.match(text):
            text = text[match.end():]
        text = text.removeprefix("of ")

    text = _SUFFIX.sub("", re.split(r"[,;*]| [-–—] ", text, maxsplit=1)[0])
    text = normalize(text).strip(" .:-")
    text = re.sub(r"\bgarlic cloves?$", "garlic", text)
    text = re.sub(r"\bcelery (?:stalks?|ribs?)$", "celery", text)
    text = re.sub(r" sprigs?$", "", text)
    return text or normalize(line)
