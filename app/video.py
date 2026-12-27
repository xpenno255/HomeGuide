"""Get a recipe out of a YouTube video, from what is written and said, not from the picture.

The first that works: the written recipe its description links to, the recipe in the description itself, and what is
said in the video. Nothing is saved here: each recipe is a draft for a person to check.
"""
import json
import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from difflib import get_close_matches
from importlib import metadata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import db, llm, recipe_page
from .recipe_page import PageError, plain

log = logging.getLogger("homeguide")

SITES = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com"}
MAX_SAID = 60_000  # characters, about an hour of talking: what fits in the local model
_one = threading.Lock()  # YouTube refuses an address that asks for several at once


def video_id(url: str) -> str | None:
    """The id in any form of a link to one video."""
    try:
        parts = urlsplit(url if "://" in url else "https://" + url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if host not in SITES:
        return None
    path = [p for p in parts.path.split("/") if p]
    found = path[0] if host.endswith("youtu.be") and path else path[1] if len(path) > 1 and path[0] in ("shorts", "live", "embed", "v") else (parse_qs(parts.query).get("v") or [""])[0]
    return found if re.fullmatch(r"[\w-]{11}", found) else None


def link(id_: str) -> str:
    return "https://www.youtube.com/watch?v=" + id_


# ---- asking YouTube ----

def _version(text):
    return tuple(int(n) for n in re.findall(r"\d+", text))


def _newer() -> Path | None:
    """The yt-dlp fetched after this image was built, when it is newer than the image's own."""
    folder = db.DATA_DIR / "yt-dlp"
    have = next(folder.glob("yt_dlp-*.dist-info"), None)
    try:
        own = metadata.version("yt-dlp")
    except metadata.PackageNotFoundError:
        own = "0"
    return folder if have and _version(have.name.removeprefix("yt_dlp-").removesuffix(".dist-info")) > _version(own) else None


def _update() -> bool:
    """Fetch the latest yt-dlp: YouTube changes, and an older one then stops working. At most once a day."""
    folder, stamp = db.DATA_DIR / "yt-dlp", db.DATA_DIR / "yt-dlp-looked"
    if stamp.exists() and time.time() - stamp.stat().st_mtime < 86400:
        return False
    stamp.touch()
    fresh = db.DATA_DIR / "yt-dlp-new"
    shutil.rmtree(fresh, ignore_errors=True)
    before = _newer()
    done = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-deps", "--only-binary", ":all:",
                           "--target", str(fresh), "yt-dlp"], capture_output=True, text=True, timeout=90)
    if done.returncode:
        log.warning("yt-dlp could not be updated: %s", done.stderr[-300:])
        return False
    was = next(before.glob("yt_dlp-*.dist-info")).name if before else ""
    shutil.rmtree(folder, ignore_errors=True)
    fresh.rename(folder)
    now = _newer()
    return bool(now) and next(now.glob("yt_dlp-*.dist-info")).name != was


SAID = [(r"429|too many requests|not a bot", "YouTube is refusing requests for now. Try again in an hour or so."),
        (r"private video", "That video is private."),
        (r"confirm your age|age.restricted|inappropriate", "YouTube only shows that video to people who are signed in."),
        (r"members.only|join this channel", "That video is only for members of its channel."),
        (r"unavailable|removed|terminated|does not exist|not available", "That video is not available."),
        (r"timed out|resolve|connection|network|unreachable", "YouTube could not be reached.")]


def _run(id_):
    newer = _newer()
    command = [sys.executable, "-I", str(Path(__file__).with_name("video_fetch.py")), id_, *([str(newer)] if newer else [])]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60)
        return json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        return {"error": "timed out"}
    except ValueError:
        return {"error": "crashed: " + done.stderr[-300:]}


def fetch(id_: str) -> dict:
    with _one:
        found = _run(id_)
        known = next((said for match, said in SAID if re.search(match, found.get("error", ""), re.I)), None)
        if "error" in found and not known:
            log.warning("YouTube could not be read: %s", found["error"])
            try:
                if _update():
                    found = _run(id_)
            except (OSError, subprocess.SubprocessError):
                log.exception("yt-dlp could not be updated")
    if "error" in found:
        raise PageError(known or "That video could not be read. YouTube may have changed something; try again tomorrow.")
    if found.get("captions_error"):
        log.warning("No captions: %s", found["captions_error"])
    return found


# ---- the written recipe that the description links to ----

NOT_A_RECIPE = re.compile(r"(?:^|\.)(?:youtube|youtu|instagram|facebook|fb|tiktok|twitter|x|threads|pinterest|pin|patreon|amazon|amzn|snapchat|discord|"
                          r"spotify|apple|google|paypal|ko-fi|buymeacoffee|linktr|teespring|etsy|ebay|walmart|epidemicsound|whatsapp|t)\.\w+(?:\.\w+)?$", re.I)


def _same_dish(recipe: str, video: str) -> bool:
    from .recipes import words
    recipe, video = words(recipe), set(words(video))
    return bool(recipe) and sum(w in video for w in recipe) / len(recipe) >= 0.6


def _links(description: str) -> list[str]:
    found = []
    for url in re.findall(r"https?://[^\s<>\"')\]]+", description):
        url = url.rstrip(".,;:!")
        parts = urlsplit(url)
        if parts.hostname and not NOT_A_RECIPE.search(parts.hostname) and parts.path.strip("/") and url not in found:
            found.append(url)
    return found


def linked(info: dict) -> tuple[dict | None, str]:
    """(the recipe on the website, a link that says it is the recipe but could not be read)."""
    urls = _links(info["description"])[:6]
    if not urls:
        return None, ""

    def look(url):
        page, final = recipe_page.fetch(url)
        recipe = recipe_page.read(page, final, guess=False)
        return {**recipe, "links": recipe_page.confirmed(recipe_page.linked(page, final, recipe))} if _same_dish(recipe["title"], info["title"]) else None
    pool, refused = ThreadPoolExecutor(max_workers=3), ""
    try:
        jobs = {url: pool.submit(look, url) for url in urls}
        wait(jobs.values(), timeout=30)
        for url, job in jobs.items():
            if not job.done():
                continue
            if error := job.exception():
                said = re.search(r"[^\n]*(?:\n[^\n]*)?" + re.escape(url), info["description"])
                if not refused and "does not let" in str(error) and re.search(r"recipe|ingredients|method", said[0].replace(url, "") if said else "", re.I):
                    refused = url
            elif job.result():
                return job.result(), ""
        return None, refused
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ---- the local model ----

_LINES = {"type": "array", "items": {"type": "string"}, "maxItems": 60}
_FIELDS = {"title": {"type": "string"}, "servings": {"type": "string"}, "prep": {"type": "string"}, "cook": {"type": "string"},
           "ingredients": _LINES, "steps": _LINES, "notes": _LINES}
RECIPES = {"type": "object", "additionalProperties": False, "required": ["recipes"], "properties": {"recipes": {
    "type": "array", "maxItems": 8, "items": {"type": "object", "additionalProperties": False, "required": list(_FIELDS), "properties": _FIELDS}}}}
STEPS = {"type": "object", "additionalProperties": False, "required": ["steps", "notes"], "properties": {"steps": _LINES, "notes": _LINES}}

WRITTEN = (
    "You copy the recipes out of the description of a cooking video. Reply with JSON. Make one entry in recipes for each dish the description gives "
    "ingredients for; the parts of one dish, such as its sauce, belong to that dish. Copy each ingredient, with its amount, and each step word for word, "
    "in order, one entry each. Copy the cook's tips about the dish to notes. Leave out links, adverts, equipment, hashtags, chapter times and nutrition. "
    'Use "" and empty lists for what the description does not say. If it gives no ingredients, recipes is empty.'
)
SPOKEN = (
    "You write down the recipes a cook explains in a video, from the captions. Reply with JSON. Make one entry in recipes for each separate dish that is cooked "
    "from start to finish; the parts of one dish, such as its sauce, belong to that dish. ingredients: every ingredient of that dish, also those of its sauce, topping and garnish, "
    "so that everything the steps use is in the list, one entry each, "
    'as "amount unit ingredient", with the amount exactly as the cook says it, such as "2 tbsp olive oil"; when no amount is said, only the ingredient. '
    "Never guess or convert an amount. steps: what to do, in order, as short instructions, with every temperature and time that is said. notes: the cook's tips "
    'about the dish. servings, prep and cook: only if said, else "". The captions have mishearings: write the food that was meant. Leave out '
    "chatter, adverts and other videos. If nothing is cooked, or no ingredients are named, recipes is empty."
)
METHOD = (
    "You write down the method of one recipe a cook explains in a video, from the captions. Its ingredients are known and given. Reply with JSON. "
    "steps: what to do, in order, as short instructions, with every temperature and time that is said. Never guess or convert an amount, a temperature or a time. "
    "notes: the cook's tips about the dish. The captions have mishearings: write the food that was meant. Leave out chatter, adverts and other dishes. "
    "If the captions do not say how it is made, steps is empty."
)


def _ask(prompt, text, schema):
    answer = llm.complete(prompt, text, max_tokens=6000, schema=schema)
    try:
        data = json.loads(answer[answer.find("{"):answer.rfind("}") + 1], strict=False)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# ---- was it really said? ----

NUMBERS = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
TENS = {w: i * 10 for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
PARTS = {"½": "1/2", "¼": "1/4", "¾": "3/4", "⅓": "1/3", "⅔": "2/3", "⅛": "1/8", "half": "1/2", "quarter": "1/4", "quarters": "1/4", "third": "1/3", "thirds": "1/3",
         "eighth": "1/8", "couple": "2", "dozen": "12", "a": "1", "an": "1"}
DECIMALS = {"0.5": "1/2", "0.25": "1/4", "0.75": "3/4", ".5": "1/2"}
MEASURES = set("cup cups tablespoon tablespoons teaspoon teaspoons tbsp tsp ounce ounces pound pounds gram grams litre litres liter liters pint pints pinch dash clove cloves "
               "tin tins can cans large small medium fresh freshly chopped sliced diced minced ground whole about roughly optional more taste plus with your some into piece pieces "
               "from each extra finely grated peeled for the and".split())


def _tokens(text):
    """Words and numbers, with "thirty five", "½" and the "a/4" of YouTube's captions as numbers."""
    text = re.sub(r"\ba/(?=\d)", "1/", text)
    for sign, part in PARTS.items():
        if len(sign) == 1 and not sign.isalpha():
            text = text.replace(sign, f" {part} ")
    out, spoken = [], 0  # spoken: the places a number in words still leaves open, 100 after "four hundred" and 10 after "thirty"
    for w in re.findall(r"\d+/\d+|\d*\.\d+|\d+|[^\W\d_]+", text.casefold().replace(",", "").replace("’", "'").replace("'", "")):
        ten, w = w in TENS, str(TENS[w]) if w in TENS else DECIMALS.get(w, NUMBERS.get(w, PARTS.get(w, w)))
        if w == "hundred" and out and re.fullmatch(r"[1-9]", out[-1]):
            out[-1], spoken = out[-1] + "00", 100
            continue
        if w == "and" and spoken == 100:
            out.append(w)
            continue
        if spoken and w.isdigit() and 0 < int(w) < spoken:
            if out[-1] == "and":
                out.pop()
            out[-1], spoken = str(int(out[-1]) + int(w)), 10 if ten else 0
            continue
        spoken = 10 if ten else 0
        out.append(w)
    return out


def _number(word):
    return bool(re.fullmatch(r"\d+(?:/\d+)?|\d*\.\d+", word))


def _food(word):
    return len(word) > 2 and not _number(word) and word not in MEASURES


class Source:
    """The words of the description and the captions, to hold what the model wrote against."""

    def __init__(self, text):
        self.words = _tokens(text)
        self.where = {}
        for i, w in enumerate(self.words):
            self.where.setdefault(w, []).append(i)
        self.all = list(self.where)

    def _places(self, word):
        forms = {word, word + "s", word + "es", word.removesuffix("s"), word.removesuffix("es")}
        found = [f for f in forms if f in self.where]
        if not found and len(word) > 4:  # a mishearing that the model put right
            found = get_close_matches(word, self.all, n=2, cutoff=0.8)
        return [i for f in found for i in self.where[f]]

    def ingredient(self, line) -> str:
        """'' when it is not there at all, 'amount' when its amount was not heard near it, else 'ok'."""
        words = _tokens(line)
        places = [i for w in words if _food(w) for i in self._places(w)]
        if not places:
            return ""
        for n in filter(_number, words):
            near = self.where.get(n, [])
            if not any(abs(a - b) <= 12 for a in near for b in places):
                return "amount"
        return "ok"

    def numbers(self, line) -> bool:
        return all(n in self.where for n in filter(_number, _tokens(line)))


# ---- putting it together ----

def _title(text):
    """A video's title without what is said around the name of the dish."""
    first = re.split(r"\s*[|•–—]\s*|\s+-\s+", plain(text))[0]
    first = re.sub(r"#\w+|[\U0001F000-\U0001FFFF\u2600-\u27BF\uFE0F]", "", first)
    first = " ".join(re.sub(r"^how to (?:make|cook)\s+(?:an?\s+|the\s+)?|(?<=\w)\s+recipes?$", "", first.strip(" !"), flags=re.I).split())
    return (first.capitalize() if first.isupper() else first[:1].upper() + first[1:])[:200]


def _amounts(lines):
    return sum(bool(re.search(r"[\d½¼¾⅓⅔⅛]", i["text"])) for i in lines)


def _entries(data):
    return [r for r in data.get("recipes") or [] if isinstance(r, dict)] if isinstance(data.get("recipes"), list) else []


def written(info) -> list[dict]:
    """The recipes in the description. A line that is not in it word for word is dropped."""
    text = "\n".join(filter(None, (" ".join(line.split()) for line in info["description"].splitlines())))
    if len(text) < 40:
        return []
    found = _entries(_ask(WRITTEN, f"Title: {info['title']}\n\n{text}", RECIPES))
    drafts = [recipe_page.checked(r, text, _title(info["title"]) if len(found) == 1 else "") for r in found]
    drafts = [d for d in drafts if len(d["ingredients"]) >= 3 and _amounts(d["ingredients"]) * 2 >= len(d["ingredients"])]
    for n, d in enumerate(drafts, 1):
        d["title"] = d["title"] or f"{_title(info['title'])} {n}"
    return drafts


def _said_lines(value):
    return [line for item in value or [] if isinstance(item, str) for line in recipe_page.lines(item)]


def spoken(info, said) -> list[dict]:
    """The recipes that are explained in the video. An ingredient that was not said is dropped."""
    source, drafts = Source(info["description"] + "\n" + said), []
    for r in _entries(_ask(SPOKEN, f"Title: {info['title']}\n\nDescription:\n{info['description'][:3000]}\n\nCaptions:\n{said}", RECIPES)):
        ingredients, doubts = [], []
        for line in _said_lines(r.get("ingredients")):
            if heard := source.ingredient(line):
                ingredients.append({"group": "", "text": line})
                doubts += [line] * (heard == "amount")
        steps = _said_lines(r.get("steps"))
        doubts += [s for s in steps if not source.numbers(s)]
        texts = {k: plain(r.get(k) or "") if source.numbers(str(r.get(k) or "")) else "" for k in ("servings", "prep", "cook")}
        number, words = recipe_page.servings(texts["servings"])
        prep, cook = recipe_page.minutes(texts["prep"]), recipe_page.minutes(texts["cook"])
        if len(ingredients) >= 2 and steps:
            drafts.append({"title": (_title(r.get("title") or "") or _title(info["title"])), "servings": number, "servings_text": words if number else "",
                           "prep_minutes": prep, "cook_minutes": cook, "total_minutes": (prep or 0) + (cook or 0) or None, "ingredients": ingredients,
                           "steps": [{"group": "", "text": s} for s in steps], "notes": "\n".join(_said_lines(r.get("notes")))[:8000], "doubts": doubts})
    return drafts


def _thin(steps):
    """Only the names of the steps ("Brown the beef"), as descriptions often have them."""
    return sum(len(s["text"]) for s in steps) < 35 * len(steps)


def _add_method(draft, info, said, others):
    """What is said about how it is made, in the place of a description without a method or with only its headings."""
    known = "\n".join(i["text"] for i in draft["ingredients"])
    also = f"\nThe video makes these as well, leave their steps out: {', '.join(others)}" if others else ""
    data = _ask(METHOD, f"Dish: {draft['title']}{also}\n\nIngredients:\n{known}\n\nCaptions:\n{said}", STEPS)
    source = Source(info["description"] + "\n" + said)
    steps = _said_lines(data.get("steps"))
    if not steps:
        return
    draft["steps_from"] = "captions"
    draft["steps"] = [{"group": "", "text": s} for s in steps]
    draft["doubts"] = [s for s in steps if not source.numbers(s)]
    draft["notes"] = draft["notes"] or "\n".join(_said_lines(data.get("notes")))[:8000]


def read(id_: str) -> list[dict]:
    """The recipes of a video, each with 'note': where it came from and what to look at before saving it."""
    info = fetch(id_)
    info["title"], info["description"] = info.get("title") or "", info.get("description") or ""
    said = "\n".join(c for c in info["captions"] if not re.fullmatch(r"(?:\W*[\[(♪][^\])]*[\])♪]?\W*)+", c))
    short, said = len(said) > MAX_SAID, said[:MAX_SAID]
    talks = len(said) >= 300
    about = {"video_url": link(id_), "image_url": info.get("thumbnail") or "", "source_url": "", "source_name": (info.get("uploader") or "YouTube")[:200]}

    page, refused = linked(info)
    if page:
        return [{**about, **page, "image_url": page["image_url"] or about["image_url"], "doubts": [], "steps_from": "page",
                 "note": f"This is the written recipe on {page['source_name']} that the video links to. Check that it is the right one, then save."}]
    if not llm.enabled():
        raise PageError("The video links to no written recipe that can be read, and no local model is set up to read the video itself.")

    try:
        drafts, where = written(info), "description"
        for draft in drafts:
            draft["doubts"] = []
            draft["steps_from"] = "description"
            if talks and _thin(draft["steps"] or [{"text": ""}]):
                _add_method(draft, info, said, [d["title"] for d in drafts if d is not draft])
        if not drafts and talks:
            drafts, where = [{**d, "steps_from": "captions"} for d in spoken(info, said)], "captions"
    except Exception as exc:
        log.exception("The model could not read a video")
        raise PageError("The local model could not read that video just now. Try again in a minute.") from exc
    if info.get("captions_error") and not all(d["steps"] for d in drafts or [{"steps": []}]):
        raise PageError("YouTube did not give what is said in that video just now. Try again in a few minutes.")
    if not drafts:
        raise PageError("No recipe was found in what is written or said with that video." +
                        (f" Its written recipe may be at {refused}, which HomeGuide is not allowed to read: copy it and use “Paste a recipe”." if refused else
                         " Nobody explains it in English there. If the recipe is only on the screen, type it in." if not talks else ""))
    for draft in drafts:
        if where == "captions":
            note = "This was written down from what is said in the video, so check the amounts before saving."
        elif not draft["steps"]:
            note = "The ingredients come from the video’s description. The method is neither written nor said there, so add it before saving."
        elif draft["steps_from"] == "captions":
            note = "The ingredients come from the video’s description. The method was written down from what is said, so check it before saving."
        else:
            note = "This comes from the video’s description. Check that nothing is missing, then save."
        if short and draft["steps_from"] == "captions":
            note += " The video is long, and only about its first hour was read."
        if refused:
            note += f" There may be a written recipe at {refused}, which HomeGuide is not allowed to read."
        draft["note"] = note
    return [{**d, **about} for d in drafts]
