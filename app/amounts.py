"""Change the amounts in an ingredient line for another number of servings.

Only what is an amount changes: "2 x 400g tins" becomes "4 x 400g tins", and
"1 cm piece" or "cut into 2 pieces" stays. A line without an amount is returned
as it is, with False, so that nobody is told "salt to taste" was doubled.
"""
import re

FRACTIONS = {"¼": 1 / 4, "½": 1 / 2, "¾": 3 / 4, "⅓": 1 / 3, "⅔": 2 / 3, "⅛": 1 / 8, "⅜": 3 / 8, "⅝": 5 / 8, "⅞": 7 / 8,
             "⅕": 1 / 5, "⅖": 2 / 5, "⅗": 3 / 5, "⅘": 4 / 5, "⅙": 1 / 6, "⅚": 5 / 6}
WORDS = {w: n for n, w in enumerate("one two three four five six seven eight nine ten eleven twelve".split(), 1)}
_F = "".join(FRACTIONS)
_N = rf"(?:\d+\s*[{_F}]|[{_F}]|\d+\s+\d/\d{{1,2}}|\d+\s*/\s*\d{{1,2}}(?!\d)|\d{{1,6}}(?:\.\d{{1,4}})?(?!\d))"
METRIC = r"(?:g|grams?|kg|kilos?|kilograms?|mls?|millilit(?:re|er)s?|cl|l|lit(?:re|er)s?)"
SPELT = r"(?:cups?|tablespoons?|teaspoons?|dessertspoons?|pounds?|ounces?|pints?|quarts?|sticks?)"
UNIT = rf"(?:{METRIC}|{SPELT}|tbsps?|tbs|tsps?|dsp|lbs?|oz|fl\.? ?oz)"
PACK = r"(?:tins?|cans?|packs?|packets?|pouch(?:es)?|jars?|cartons?|bottles?|tubs?|balls?|blocks?|sachets?|bags?|box(?:es)?|bars?|tubes?)"
AMOUNT = re.compile(rf"(?P<a>{_N})(?:(?P<to>\s*[-–—]\s*|\s+to\s+)(?P<b>{_N}))?(?P<gap>\s*-?\s*)(?P<unit>(?i:{UNIT})(?![a-zA-Z]))?")
LENGTH = re.compile(r"\s*-?\s*(?:cm|mm|in|inch(?:es)?|\"|”|%|°|degrees?|k?cals?|calories?|min(?:ute)?s?|hours?|hrs?)(?![a-zA-Z])", re.I)
# Before an amount without a unit that is still one to change.
ALSO = re.compile(r"(?:,|\band|\bplus|\bor|\+|&|\bmade (?:with|from|up with)|\b(?:juice|zest|rind|leaves|seeds|whites?|yolks?)(?: and (?:juice|zest|rind))?(?: (?:of|from))?)\s*(?:about\s*)?$", re.I)


def number(text: str) -> float:
    text = " ".join(text.split())
    if text[-1] in FRACTIONS:
        return float(text[:-1].strip() or 0) + FRACTIONS[text[-1]]
    whole, _, part = text.rpartition(" ") if "/" in text and re.match(r"\d+ \d", text) else ("", "", text)
    if "/" in part:
        top, bottom = part.split("/")
        return float(whole or 0) + (float(top) / float(bottom) if float(bottom) else 0)
    return float(part)


def spoken(value: float, unit: str = "") -> str:
    """Grams to the gram; spoons, cups and things to a fraction a kitchen has."""
    if re.fullmatch(METRIC, unit or "", re.I):
        if re.match(r"(?:k|l)", unit, re.I) or value < 10:
            return f"{round(value, 2):g}"
        return f"{round(value / 5) * 5 if value >= 100 else round(value):d}"
    whole, part = int(value), value - int(value)
    name, near = min([("", 0), *((k, FRACTIONS[k]) for k in "⅛¼⅓½⅔¾"), ("+", 1)], key=lambda f: abs(f[1] - part))
    if whole >= 10:
        return str(round(value))
    if name == "+":
        whole, name = whole + 1, ""
    if not whole and not name:
        return f"{value:.2g}"
    return f"{whole or ''}{name}"


def _unit(unit: str, value: float) -> str:
    if re.fullmatch(SPELT, unit or "", re.I):
        return unit.rstrip("s") + ("s" if value > 1 else "")
    return unit or ""


def scale(line: str, factor: float) -> tuple[str, bool]:
    if factor == 1:
        return line, True
    text = re.sub(r"^half (?:an?|of an?) ", "½ ", line, flags=re.I)
    text = re.sub(rf"^({'|'.join(WORDS)})\b(?! of\b)", lambda m: str(WORDS[m[1].lower()]), text, flags=re.I)
    # One tin of a size: more of it is more tins, not a larger tin.
    if m := re.match(rf"({_N}\s*-?\s*{METRIC}|{_N}\s*-?\s*oz)\s+{PACK}\b", text, re.I):
        return f"{spoken(factor)} x {text}", True
    text = re.sub(r"^½ an? ", "½ ", text)
    # "1 (400g) tin", "1 tin (400g)": the size in the brackets stays, in every unit it is given in.
    size = re.match(rf"\s*{_N}\s*(\([^)]*\))", text) or re.search(rf"\b{PACK}\s*(\([^)]*\))", text, re.I)
    out, at, changed, first, sized = [], 0, False, True, False
    for m in AMOUNT.finditer(text):
        before = text[:m.start()]
        if m.start() and (  # part of a word or code
                text[m.start() - 1].isalnum() or text[m.start() - 1] in "./" and not re.search(r"[a-zA-Z]/$", before)):
            continue
        if size and size.start(1) < m.start() < size.end(1):
            continue
        after = text[m.end():]
        leading = first and not re.search(r"\w", before)
        if leading:
            first = False
        if not m["unit"] and LENGTH.match(text[m.end("b") if m["b"] else m.end("a"):]):
            continue
        if leading and re.match(r"\s*[x×]\s*\d", after, re.I):
            sized = True
        elif sized or re.search(r"(?:\d|[x×])\s*$", before, re.I) or (not leading and re.match(r"[^)]*\beach\b", after)):
            sized = False  # the size of each, which stays
            continue
        elif not leading and not m["unit"] and not ALSO.search(before):
            continue
        a, b = number(m["a"]) * factor, number(m["b"]) * factor if m["b"] else None
        unit = m["unit"] or ""
        out += [text[at:m.start()], spoken(a, unit), (m["to"] + spoken(b, unit)) if m["b"] else "", m["gap"], _unit(unit, b or a)]
        at, changed = m.end(), True
        if leading and not unit and re.match(r"\s*\d", after):
            sized = True  # "2 400g tins"
    return ("".join(out) + text[at:], True) if changed else (line, False)
