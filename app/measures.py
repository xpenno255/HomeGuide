"""Recipes in the measures of a British kitchen: grams, millilitres, centimetres, °C.

The saved recipe keeps the website's words; this is how it is shown and read out.
A measure the recipe gives in metric itself is used before one that is worked
out. Spoons stay spoons. Also here: the oven and hob settings a step mentions.
"""
import re

from .amounts import _N, number

CUP, FL_OZ, QUART, GALLON, PINT, US_PINT = 240, 30, 950, 3800, 568, 475
POUND, OUNCE, STICK, INCH = 453.6, 28.35, 113.4, 2.54
_TO = r"\s*(?:[-–—]|\bto\b|\bor\b)\s*"
_R = rf"(?:{_N})(?:{_TO}(?:{_N}))?"
_VOLUME = r"(?:cups?|quarts?|qts?|pints?|gallons?|fl(?:uid|\.)?\s?(?:oz|ounces?)\.?)"
_WEIGHT = r"(?:pounds?|lbs?\.?|ounces?|ozs?\.?)"
_MET = rf"(?:about |approx\.? |around |~)?{_N}\s*(?:kg|g|grams?|kilos?|mls?|millilit(?:re|er)s?|cl|l|lit(?:re|er)s?)?(?:{_TO}{_N})?\s*(?:kg|g|grams?|kilos?|kilograms?|mls?|millilit(?:re|er)s?|cl|l|lit(?:re|er)s?)(?![a-zA-Z])"
_CM = rf"{_N}(?:\s*[x×]\s*{_N})*\s*-?\s*(?:cm|mm)(?![a-zA-Z])"
_IMP = rf"{_R}\s*-?\s*(?:{_VOLUME}|{_WEIGHT}|sticks?)(?![a-zA-Z])(?:\s*{_N}\s*(?:ounces?|ozs?)(?![a-zA-Z]))?"
_START = r"(?<![\w./])"
_IN = r"(?:-?\s*inch(?:es)?(?![a-zA-Z])|\s?[\"”″](?!\w)|-in(?![a-zA-Z])\.?|in(?=\))|\s?in\.?(?=\s+(?:pan|dish|tin|skillet|round|square|springform|cake|loaf|deep|thick|long|wide|diameter|pieces?|cubes?|slices?|strips?)\b))"
_BUTTER = r"(?=\s*(?:\([^)]*\)\s*)?(?:of\s+)?(?:(?:cold|soft\w*|melted|unsalted|salted|sweet)[ ,]+)*(?:butter|margarine))"


def _near(value: float, step: float) -> float:
    return int(value / step + 0.5) * step


def _grams(value):
    return _near(value, 1 if value < 25 else 5 if value < 250 else 25) if value < 1000 else _near(value, 50)


def _mls(value):
    return _near(value, 1 if value < 20 else 5 if value < 250 else 10) if value < 1000 else _near(value, 50)


def _write(values, small, large, rounded):
    """One amount or a range, both in the unit that suits the larger."""
    values = [rounded(v) for v in values]
    big = values[-1] >= 1000
    text = "-".join(f"{v / 1000:.4g}" if big else f"{v:g}" for v in values)
    return text + (large if big else small)


def _numbers(text):
    return [number(n) for n in re.findall(_N, text)]


def _pair(text, shared):
    """The numbers of "1 to 2" or "1-2"."""
    m = re.fullmatch(rf"\s*({_N})(?:{_TO}({_N}))?\s*", text)
    return [number(m[1]) * shared, *([number(m[2]) * shared] if m[2] else [])]


# ---- temperatures ----

_DEG = r"\s*(?:°|º|˚|degrees?|deg\.?)?\s*"
_F = rf"(?<![\d.])(\d{{2,3}})(?:{_DEG}(?:F)?{_TO}(\d{{2,3}}))?{_DEG}(?:F(?![a-zA-Z])|Fahrenheit)"
_C = r"\d{2,3}(?:°-\d{2,3}|-\d{2,3})?°C"


def _celsius(value):
    c = (value - 32) / 1.8
    return round(c / 10) * 10 if value >= 250 else round(c)


def temperatures(text: str) -> str:
    text = re.sub(rf"(?<![\d.])(\d{{2,3}}){_DEG}(?:C)?{_TO}(\d{{2,3}})(?:\s*(?:°|º|˚|degrees?)\s*(?:C(?![a-zA-Z])|Celsius|centigrade)?|\s?C(?![a-zA-Z]))(?!\s*F)", r"\1-\2°C", text) if re.search(r"\d\s*(?:°|º|˚|degrees?)?\s*(?:C\b|Celsius|centigrade)", text) else text
    text = re.sub(r"(?<![\d.-])(\d{2,3})\s*(?:(?:°|º|˚|degrees?|deg\.?)\s*(?:C(?![a-zA-Z])|Celsius|centigrade)|\s?C(?![a-zA-Z])|\s?Celsius)", r"\1°C", text)
    # Given both ways: only the Celsius one.
    text = re.sub(rf"{_F}\s*\((?:or |about )?({_C}[^()]*)\)", r"\3", text)
    text = re.sub(rf"{_F}\s*(?:[/,|]|or)\s*(?={_C})", "", text)
    text = re.sub(rf"({_C}(?:\s*\(?fan\)?)?)\s*(?:\({_F}\)|(?:[/|]|,|\bor)\s*{_F})", r"\1", text, flags=re.I)
    text = re.sub(rf"\({_F}\s*[,/;]\s*", "(", text)
    if re.search(_C, text):
        text = re.sub(rf"\s*[,/;]\s*{_F}(?=\s*[,/;)]|\s*$)", "", text)

    def convert(m):
        return "-".join(str(_celsius(int(v))) for v in (m[1], m[2]) if v) + "°C"
    text = re.sub(_F, convert, text)
    # "350 degrees" is no oven in Celsius.
    text = re.sub(r"(?<![\d.])([3-5]\d{2}|2[789]\d)()\s*(?:°|º|˚|degrees?)(?!\s*[CF\d])", convert, text)
    return re.sub(r"(?<![\d.])(\d{2,3})\s*(?:°|º|˚)(?!\s*[CF\d])", r"\1°C", text) if re.search(r"\b(?:oven|bake|roast|grill|fan|gas)\b", text, re.I) else text


# ---- amounts ----

def american(text: str) -> bool:
    """Whether a recipe's pints are American: it also measures in cups, sticks, quarts or Fahrenheit."""
    return bool(re.search(rf"{_N}\s*(?:cups?|quarts?|sticks?)\b|\d\s*(?:°|º|˚|degrees?)?\s*F\b", text))


def metric(text: str, us: bool = False) -> str:
    if not re.search(r"\d|[½¼¾⅓⅔⅛]|\b(?:cup|pint|pound|ounce)", text):
        return text
    text = temperatures(text)
    if not re.search(r"cup|quart|qt|pint|gallon|fl|pound|lb|ounce|oz|stick|inch|\bin\b|-in|in\)|[\"”″]", text, re.I):
        return text
    # In words: "half a cup of", "a cup of", "one cup".
    text = re.sub(r"\b(?:a )?(half|quarter|third)(?: (?:an?|of an?))? (?=cup|pint|pound|ounce)", lambda m: {"half": "½ ", "quarter": "¼ ", "third": "⅓ "}[m[1].lower()], text, flags=re.I)
    text = re.sub(r"(?<!into )(?<!in )(?<!per )\b(?:an?|one) (?=(?:cup|pint|pound|ounce)s?\b(?! of tea| of coffee| or bowl)\s+[a-z])", "1 ", text, flags=re.I)
    # Given both ways: only the metric one, with what else is in the brackets.
    for _ in range(2):
        text = re.sub(rf"{_START}{_IMP}\s*\(\s*(?:or |=\s*)?({_MET})\s*\)", r"\1", text, flags=re.I)
        text = re.sub(rf"{_START}{_IMP}\s*\(\s*({_MET})\s*[;,]\s*", r"\1 (", text, flags=re.I)
        text = re.sub(rf"\(\s*{_IMP}\s*[;,/]\s*({_MET})\s*\)", r"(\1)", text, flags=re.I)
        text = re.sub(rf"{_START}{_IMP}\s*(?:/|\bor\b)\s*({_MET})", r"\1", text, flags=re.I)
        text = re.sub(rf"({_MET})\s*(?:\(\s*(?:about |approx\.? )?{_IMP}\s*\)|/\s*{_IMP})", r"\1", text, flags=re.I)
        text = re.sub(rf"({_MET})\s*\(\s*{_IMP}\s*[;,]\s*", r"\1 (", text, flags=re.I)
    text = re.sub(rf"({_CM})\s*(?:[/,]\s*|\(\s*)({_R}(?:\s*[x×]\s*{_N})*){_IN}(\s*\))?", r"\1", text, flags=re.I)
    text = re.sub(rf"{_START}{_R}(?:\s*[x×]\s*{_N})*{_IN}\s*(?:/\s*|\(\s*)({_CM})(\s*\))?", r"\1", text, flags=re.I)
    pint = US_PINT if us else PINT

    def volume(m):
        unit = m["unit"].casefold()
        size = CUP if unit[0] == "c" else QUART if unit[0] == "q" else GALLON if unit[0] == "g" else FL_OZ if unit[0] == "f" else pint
        return _write(_pair(m["n"], size), "ml", " litres", _mls)

    def weight(m):
        values = _pair(m["n"], POUND if m["unit"][0] in "pPlL" else OUNCE)
        if m["more"]:
            values[-1] += number(m["more"]) * OUNCE
        return _write(values, "g", "kg", _grams)

    def length(m):
        values = [v * INCH for v in _numbers(m["n"])]
        if max(values) < 0.9:
            return f"{'-'.join(f'{_near(v * 10, 1):g}' for v in values)}mm"
        parts = ["1" if 1.1 < v < 1.4 else f"{_near(v, 0.5 if v < 7 else 1):g}" for v in values]
        return ("x" if re.search(r"[x×]", m["n"]) else "-").join(parts) + "cm"
    text = re.sub(rf"{_START}(?P<n>{_R})\s*-?\s*(?P<unit>{_VOLUME})(?![a-zA-Z])", volume, text, flags=re.I)
    text = re.sub(rf"{_START}(?P<n>{_R})\s*-?\s*(?P<unit>{_WEIGHT})(?![a-zA-Z])(?:\s*(?P<more>{_N})\s*(?:ounces?|ozs?)(?![a-zA-Z]))?", weight, text, flags=re.I)
    text = re.sub(rf"{_START}(?P<n>{_R})\s*sticks?\b{_BUTTER}", lambda m: _write(_pair(m["n"], STICK), "g", "kg", _grams), text, flags=re.I)
    # "1/2-inch to 1/4-inch" and "9 x 13-inch" are one size each.
    text = re.sub(rf"({_N}){_IN}(?=\s*(?:to|[x×])\s*{_N}{_IN})", r"\1", text, flags=re.I)
    text = re.sub(rf"{_START}(?P<n>{_N}(?:(?:\s*[x×]\s*|{_TO}){_N})*){_IN}", length, text, flags=re.I)
    return re.sub(r"\b([Aa])n (?=(?!8|11\D|18\D)\d)", r"\1 ", text)  # an 8-inch tin, a 20cm tin


# ---- the oven and the hob ----

_GAS = r"gas\s*(?:mark\s*)?\d{1,2}(?:/\d)?"
_OVEN = re.compile(rf"(?:\bfan )?(?:{_C}|{_GAS})(?:\s*fan\b)?(?:[\s,/()]*(?:\b(?:for|or|a)\s+)*(?:{_C}(?:\s*\(?fan\b\)?)?|fan(?:\s*(?:oven\s*)?{_C})?|{_GAS}))*", re.I)
_LEVEL = r"(?:very |lowest |the )?(?:low(?:est)?|medium|moderate|high(?:est)?|gentle)(?:(?:[ -]|\s*to\s*)(?:low|medium|high))?"
_HOB = re.compile(rf"\b(?P<a>{_LEVEL})\s+(?:heat|flame)\b|\b(?:heat|flame|hob|it)\s+(?:up |down |back )?to\s+(?:a )?(?P<b>{_LEVEL})\b|"
                  rf"\b(?:reduce|lower|turn|increase|raise|bring)\b[^.;]{{0,24}}?\bto\s+(?:a )?(?P<c>{_LEVEL})\b(?! (?:speed|setting))|\b(?:cook|simmer|fry|heat)\s+on\s+(?P<d>low|medium|high)\b", re.I)
_CORE = re.compile(r"thermometer|internal|inside|register|probe|cent(?:re|er) of|core|oil (?:reaches|is)|until (?:it|the \w+) reach", re.I)


def heat(text: str) -> list[dict]:
    """What a step sets, in order: {'kind': 'oven' | 'hob' | 'inside', 'text'}. For text that is in Celsius already."""
    found = []
    for m in _OVEN.finditer(text):
        said = re.sub(r"\s*[(),/]+\s*|\s+(?=\d)", ", ", re.sub(r"\bfan (\d+(?:-\d+)?°C)", r"\1 fan", m[0], flags=re.I)).strip(" ,")
        said = re.sub(r"(°C),? fan\b", r"\1 fan", said, flags=re.I)
        said = re.sub(r"\bgas,? (?:mark,? )?(\d)", r"gas \1", said, flags=re.I)
        sentence = text[max(0, text.rfind(". ", 0, m.start())):m.end() + 40]
        found.append((m.start(), {"kind": "inside" if _CORE.search(sentence) and not re.search(r"gas|fan", said) else "oven", "text": said}))
    for m in _HOB.finditer(text):
        level = re.sub(r"^the ", "", (m["a"] or m["b"] or m["c"] or m["d"]).casefold())
        found.append((m.start(), {"kind": "hob", "text": f"{level} heat"}))
    out = []
    for _, item in sorted(found, key=lambda f: f[0]):
        if not out or out[-1] != item:
            out.append(item)
    return out
