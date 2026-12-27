"""Get a recipe out of a web page.

Three ways, the first that works: the page's schema.org data (nearly every recipe
site has it), the older schema.org marks in its HTML, and last the local model,
which may only pick lines that are on the page.
"""
import html
import ipaddress
import json
import logging
import re
import socket
from concurrent.futures import ThreadPoolExecutor, wait
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from . import llm

log = logging.getLogger("homeguide")

AGENT = "Mozilla/5.0 (compatible; HomeGuide recipe import)"
MAX_BYTES = 6_000_000
MAX_REDIRECTS = 5
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
BLOCK = {"p", "li", "br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ol", "ul", "section", "article", "dt", "dd"}


class PageError(ValueError):
    """Said to the person as it is."""


# ---- fetching ----

def public_address(host: str, port: int) -> str:
    """An address of a host on the internet. The app sits on the home network, so a
    link must not be a way to read the router or another service there."""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError) as exc:
        raise PageError("That website could not be found.") from exc
    addresses = [ipaddress.ip_address(a.split("%")[0]) for a in found]
    if not addresses or not all(a.is_global and not a.is_multicast for a in addresses):
        raise PageError("Only links to websites on the internet can be read.")
    return str(min(addresses, key=lambda a: a.version))


def fetch(url: str) -> tuple[str, str]:
    """(HTML, final link). Each redirect is checked like the first link."""
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
        for _ in range(MAX_REDIRECTS + 1):
            parts = urlsplit(url)
            try:
                port = parts.port or (443 if parts.scheme == "https" else 80)
            except ValueError as exc:
                raise PageError("That is not a web link.") from exc
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
                raise PageError("That is not a web link.")
            address = public_address(parts.hostname, port)
            # Connect to the address that was checked, not to a second look-up of the name.
            target = httpx.URL(url).copy_with(host=address)
            request = client.build_request("GET", target, headers={
                "Host": parts.netloc, "User-Agent": AGENT, "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-GB,en"}, extensions={"sni_hostname": parts.hostname})
            try:
                response = client.send(request, stream=True)
                try:
                    if response.is_redirect:
                        url = urljoin(url, response.headers["location"])
                        continue
                    if response.status_code in (401, 402, 403, 429, 451, 503):
                        raise PageError("That website does not let HomeGuide read the page. Copy the recipe from it and use “Paste a recipe”.")
                    if response.status_code in (404, 410):
                        raise PageError("There is no page at that link.")
                    if response.status_code != 200:
                        raise PageError(f"That website answered with error {response.status_code}.")
                    if "html" not in response.headers.get("content-type", "html"):
                        raise PageError("That link is not a web page.")
                    body = bytearray()
                    for block in response.iter_bytes():
                        body += block
                        if len(body) > MAX_BYTES:
                            raise PageError("That page is too large to read.")
                    try:
                        return bytes(body).decode(response.charset_encoding or "utf-8", "replace"), url
                    except LookupError:
                        return bytes(body).decode("utf-8", "replace"), url
                finally:
                    response.close()
            except httpx.HTTPError as exc:
                raise PageError("That website could not be reached.") from exc
    raise PageError("That link goes round in circles.")


# ---- reading the HTML ----

class _Reader(HTMLParser):
    """The JSON-LD blocks, the itemprop texts and the visible text of a page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.props, self.text, self.title = [], [], [], ""
        self._script = None  # the JSON-LD block that is open
        self._skip = 0
        self._stack = []  # (tag, itemprop entry or None)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and "ld+json" in (attrs.get("type") or "").lower():
            self._script = []
            return
        if tag in ("script", "style", "noscript", "template", "svg"):
            self._skip += tag not in VOID
        if tag in BLOCK:
            self._write("\n")
        if tag == "li":  # its end tag may be left out: a new item ends the one before
            for i in range(len(self._stack) - 1, -1, -1):
                if self._stack[i][0] in ("li", "ul", "ol"):
                    if self._stack[i][0] == "li":
                        del self._stack[i:]
                    break
        entry = None
        for name in (attrs.get("itemprop") or "").split():
            value = attrs.get("content") or attrs.get("datetime") or (attrs.get("src") if tag == "img" else None)
            entry = {"name": name, "value": value, "parts": []}
            self.props.append(entry)
        if tag not in VOID:
            self._stack.append((tag, entry))

    def handle_endtag(self, tag):
        if tag == "script" and self._script is not None:
            self.blocks.append("".join(self._script))
            self._script = None
            return
        if tag in ("script", "style", "noscript", "template", "svg"):
            self._skip = max(0, self._skip - 1)
        if tag in BLOCK:
            self._write("\n")
        # Pages leave tags open: close back to the one that matches, if there is one.
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break

    def handle_data(self, data):
        if self._script is not None:
            self._script.append(data)
        elif not self._skip:
            if self._stack and self._stack[-1][0] == "title":
                self.title += data
            else:
                self._write(data)

    def _write(self, data):
        if self._skip:
            return
        self.text.append(data)
        for _, entry in self._stack:
            if entry:
                entry["parts"].append(data)


def plain(value) -> str:
    """Text without tags or entities (some sites encode them twice), on one line."""
    text = html.unescape(html.unescape(str(value)))
    text = re.sub(r"<[a-zA-Z/!][^<>]*>", " ", text)
    text = " ".join(text.replace("\u200b", "").split())
    text = re.sub(r"\(\s*\(([^()]*)\)\s*\)", r"(\1)", text)  # recipe plugins double them
    return re.sub(r"\(\s*[,;]\s*", "(", re.sub(r"\s+([,.;:)])", r"\1", text)).strip()


def lines(value) -> list[str]:
    """The lines of a block of text, without their numbers or bullets."""
    text = html.unescape(str(value))
    text = re.sub(r"<\s*(?:br|/p|/li|/div|/h\d)\s*/?\s*>", "\n", text, flags=re.I)
    found = [plain(line) for line in re.split(r"[\r\n]+", text)]
    found = [re.sub(r"^(?:(?:step\s*)?\d{1,2}\s*[.):]\s+|[-•*▢□]\s*)", "", line, flags=re.I) for line in found]
    return [line for line in found if line and not re.fullmatch(r"(?:step\s*)?\d{1,2}[.:)]?", line, re.I)]


# ---- schema.org ----

def _kinds(node):
    kind = node.get("@type") or ""
    return {str(k).rsplit("/", 1)[-1].casefold() for k in (kind if isinstance(kind, list) else [kind])}


def _recipes(node, depth=0):
    if depth > 12:
        return
    if isinstance(node, dict):
        if "recipe" in _kinds(node):
            yield node
        for value in node.values():
            yield from _recipes(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            yield from _recipes(value, depth + 1)


def _as_list(value):
    return value if isinstance(value, list) else [] if value in (None, "") else [value]


def _steps(value, group="", depth=0):
    """[{'group', 'text'}] from any of the forms sites use for recipeInstructions."""
    found = []
    if depth > 6:
        return found
    for item in _as_list(value):
        if isinstance(item, dict):
            inner = item.get("itemListElement") or item.get("steps")
            name = plain(item.get("name") or "")
            text = item.get("text") or item.get("description") or ""
            if inner and ("howtosection" in _kinds(item) or not text):
                found += _steps(inner, name if "howtosection" in _kinds(item) else group, depth + 1)
                continue
            text = " ".join(lines(" \n".join(map(str, _as_list(text)))))
            # "Step 1" and the start of the step itself are not headings.
            if name and not re.fullmatch(r"(?:step\s*)?\d*", name, re.I) and name.casefold().rstrip(" .:…")[:40] not in text.casefold():
                text = f"{name.rstrip(' .:')}: {text}" if text else name
            if text:
                found.append({"group": group, "text": text})
        else:
            found += [{"group": group, "text": line} for line in lines(item)]
    return found


def minutes(value) -> int | None:
    """PT1H30M, P0DT0H30M, "1 hour 30 minutes", "45"."""
    text = str(value or "").strip()
    if m := re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:\d+(?:\.\d+)?S)?)?", text, re.I):
        total = int(m[1] or 0) * 1440 + float(m[2] or 0) * 60 + float(m[3] or 0)
    else:
        parts = re.findall(r"(\d+(?:\.\d+)?)\s*(d|h|m)", text, re.I)
        total = sum(float(n) * {"d": 1440, "h": 60, "m": 1}[unit.lower()] for n, unit in parts)
        if not parts and text.isdigit():
            total = int(text)
    return round(total) if 0 < total < 60 * 24 * 14 else None


def servings(value) -> tuple[float | None, str]:
    """(number it can be scaled by, the words). "1 loaf" beats a bare "16"."""
    texts = [plain(v) for v in _as_list(value) if str(v).strip()]
    if not texts:
        return None, ""
    words = max(texts, key=lambda t: (bool(re.search(r"[a-z]", t, re.I)), len(t)))
    m = re.search(r"\d+(?:\.\d+)?", words) or re.search(r"\d+(?:\.\d+)?", texts[0])
    number = float(m[0]) if m else None
    return (number if number and number <= 500 else None), words[:80]


def _image(value, base) -> str:
    for item in _as_list(value):
        link = (item.get("url") or item.get("contentUrl")) if isinstance(item, dict) else item
        link = _as_list(link)[0] if _as_list(link) else ""
        if isinstance(link, str) and link:
            link = urljoin(base, html.unescape(link))
            if urlsplit(link).scheme in ("http", "https"):
                return link[:2000]
    return ""


def _recipe(node, base):
    ingredients = []
    for item in _as_list(node.get("recipeIngredient") or node.get("ingredients")):
        item = item.get("name") or item.get("text") or "" if isinstance(item, dict) else item
        ingredients += [{"group": "", "text": line} for line in lines(item)]
    number, words = servings(node.get("recipeYield") or node.get("yield"))
    times = [minutes(node.get(k)) for k in ("prepTime", "cookTime", "totalTime")]
    if times[2] is None and any(times):
        times[2] = sum(t or 0 for t in times[:2])
    title = re.sub(r"(?<=\w)\s+recipes?$", "", plain(node.get("name") or ""), flags=re.I)
    return {"notes": "", "title": title[:200], "servings": number, "servings_text": words,
            "prep_minutes": times[0], "cook_minutes": times[1], "total_minutes": times[2],
            "image_url": _image(node.get("image"), base), "ingredients": ingredients,
            "steps": _steps(node.get("recipeInstructions"))}


def _marked(reader):
    """The same names from itemprop marks, as a JSON-LD node would have them."""
    node = {}
    for entry in reader.props:
        name = entry["name"].rsplit("/", 1)[-1]
        value = entry["value"] or "".join(entry["parts"]).strip()
        if not value:
            continue
        if name in ("recipeIngredient", "ingredients", "recipeInstructions", "image", "recipeYield"):
            node.setdefault("recipeIngredient" if name == "ingredients" else name, []).append(value)
        else:
            node.setdefault(name, value)
    return node


def _site(url):
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    return host


def _complete(recipe):
    return bool(recipe["title"] and recipe["ingredients"] and recipe["steps"])


# ---- the local model, for a page without data or pasted text ----

PROMPT = (
    "You copy a recipe out of text. Reply with one JSON object only: "
    '{"title": "", "servings": "", "prep": "", "cook": "", "ingredients": [""], "steps": [""], "notes": [""]}. '
    "Copy each ingredient and each step word for word, in order, one entry each. Copy the cook's own notes and tips "
    "about this recipe to notes. Leave out the introduction, adverts, comments by readers "
    'and nutrition. Use "" for what the text does not say. If there is no recipe, use empty lists.'
)


def _key(text):
    return "".join(re.findall(r"\w+", text.casefold()))


def from_text(text: str, title: str = "") -> dict | None:
    """A recipe the model found in text. A line that is not in the text is dropped, so
    it can leave something out but not make something up: the result is to be checked."""
    if not llm.enabled():
        return None
    text = "\n".join(filter(None, (" ".join(line.split()) for line in text.splitlines())))[:24000]
    answer = llm.complete(PROMPT, text, max_tokens=4000)
    start, end = answer.find("{"), answer.rfind("}")
    try:
        data = json.loads(answer[start:end + 1], strict=False)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    recipe = checked(data, text, title)
    return recipe if recipe["ingredients"] and recipe["steps"] else None


def checked(data: dict, text: str, title: str = "") -> dict:
    """What the model copied, without the lines that are not in the text."""
    source = _key(text)

    def kept(name):
        found = [line for item in _as_list(data.get(name)) if isinstance(item, str) for line in lines(item)]
        return [{"group": "", "text": line} for line in found if _key(line) and _key(line) in source]

    def copied(name):
        value = plain(data.get(name) or "") if isinstance(data.get(name), (str, int)) else ""
        return value if value and _key(value) in source else ""

    number, words = servings(copied("servings"))
    prep, cook = minutes(copied("prep")), minutes(copied("cook"))
    return {"title": (copied("title") or title)[:200], "servings": number, "servings_text": words,
            "prep_minutes": prep, "cook_minutes": cook, "total_minutes": (prep or 0) + (cook or 0) or None,
            "image_url": "", "ingredients": kept("ingredients"), "steps": kept("steps"),
            "notes": "\n".join(i["text"] for i in kept("notes"))[:8000]}


# ---- the cook's notes ----

# What the recipe plugins and the larger sites call them. Recipe data has no place for notes.
NOTES = re.compile(r"(?:wprm-recipe-notes|tasty-recipes-notes(?:-body)?|mv-create-notes(?:-content)?|ERSNotes|recipe-notes|recipe-tips|recipe__tips|recipe-page__top-tip|molecule-tip|ingredient-section__footnote)")
HEADING = re.compile(r"(?:(?:recipe|cook['’]?s?|chef['’]?s?|top)\s+)?(?:notes?|tips?)(?:\s+(?:and|&)\s+(?:notes?|tips?|variations))?\s*:?", re.I)
CHATTER = re.compile(r"\b(?:did you make|leave a (?:comment|review|rating)|rate this|pin (?:it|this)|tag (?:me|us)|follow (?:me|us)|subscribe|newsletter|instagram|affiliate|let me know|visit our shop)\b|^(?:print|share|save|advertisement|close|read more)$", re.I)


class _Notes(HTMLParser):
    """The lines of the blocks that hold notes, and those under a heading "Notes" or "Recipe tips"."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.marked, self.headed = [], []
        self._tag, self._depth, self._skip = "", 0, 0  # the block of notes that is open
        self._heading, self._level, self._under = None, 0, False
        self._lists = []

    def _write(self, data):
        if self._depth:
            self.marked.append(data)
        elif self._under and self._heading is None:
            self.headed.append(data)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("script", "style", "noscript", "template", "svg", "button", "form"):
            self._skip += 1
        if self._depth:
            self._depth += tag == self._tag
        elif tag not in VOID and not self._skip and any(NOTES.fullmatch(c) for c in (attrs.get("class") or "").split()):
            self._tag, self._depth = tag, 1
            self._write("\n")
        if re.fullmatch(r"h[1-6]", tag):
            self._write("\n")
            if self._under and int(tag[1]) <= self._level:
                self._under = False
            if not self._under:
                self._heading, self._level = [], int(tag[1])
        elif tag in ("section", "footer", "aside", "form") and self._under:
            self._under = False
        if tag in ("ol", "ul"):
            self._lists.append(0 if tag == "ol" else None)
        if tag in BLOCK or "display:block" in (attrs.get("style") or "").replace(" ", "").casefold():
            self._write("\n")
        if tag == "li" and self._lists and self._lists[-1] is not None:
            self._lists[-1] += 1
            self._write(f"{self._lists[-1]}. ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template", "svg", "button", "form"):
            self._skip = max(0, self._skip - 1)
        if tag in ("ol", "ul") and self._lists:
            self._lists.pop()
        if tag in BLOCK:
            self._write("\n")
        if self._depth and tag == self._tag:
            self._depth -= 1
        if re.fullmatch(r"h[1-6]", tag) and self._heading is not None:
            self._under = bool(HEADING.fullmatch(plain("".join(self._heading))))
            self._heading = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._heading is not None and not self._depth:
            self._heading.append(data)
        self._write(data)


def notes(page: str) -> str:
    """The notes of a recipe page, one a line. Their numbers stay: ingredients refer to "Note 2"."""
    reader = _Notes()
    reader.feed(page)
    reader.close()

    def cleaned(parts):
        found = []
        for line in "".join(parts).split("\n"):
            line = re.sub(r"^[-•▢□–]\s*", "", plain(line))
            if re.fullmatch(r"(?:\d+\.\s*)?\W*", line) or HEADING.fullmatch(line) or CHATTER.search(line) or line in found:
                continue
            found.append(line)
        return found
    lines_ = cleaned(reader.marked) or cleaned(reader.headed)[:20]
    return "\n".join(lines_)[:8000]


# ---- links to other recipes ----

class _Links(HTMLParser):
    """Every link with its words and the text of the line or paragraph it stands in."""

    LINE = {"li", "p", "td", "dd", "div", "h2", "h3", "h4", "body"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found, self._lines, self._link, self._skip = [], [], None, 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "template", "svg"):
            self._skip += 1
        elif tag in self.LINE:
            self._lines.append((tag, []))
        elif tag == "a":
            attrs = dict(attrs)
            self._link = {"href": attrs.get("href") or "", "rel": attrs.get("rel") or "", "words": [], "line": self._lines[-1][1] if self._lines else []}

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template", "svg"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._link:
            self.found.append(self._link)
            self._link = None
        elif tag in self.LINE:
            for i in range(len(self._lines) - 1, -1, -1):
                if self._lines[i][0] == tag:
                    del self._lines[i:]
                    break

    def handle_data(self, data):
        if self._skip:
            return
        if self._lines:
            self._lines[-1][1].append(data)
        if self._link:
            self._link["words"].append(data)


NOT_RECIPES = re.compile(r"/(?:category|categories|tags?|glossary|shop|products?|author|about|ingredients?|collections?|how-to-use)(?:/|$)|/(?:shop|product|glossary)-", re.I)


def linked(page: str, url: str, recipe: dict) -> list[dict]:
    """[{'url', 'phrase'}]: links in the ingredients and the method to other pages of the same site. The recipe data
    of a page has no links, so they are taken from the page and matched to its lines by their words."""
    reader = _Links()
    reader.feed(page)
    lines_ = [key for i in recipe["ingredients"] + recipe["steps"] if (key := _key(i["text"]))]
    out = {}
    for link in reader.found:
        words = plain(" ".join(link["words"]))
        said, around = _key(words), _key(" ".join(link["line"]))
        try:
            target = urljoin(url, link["href"]).split("#")[0]
            here = _site(target) == _site(url) and urlsplit(target).path.rstrip("/") not in ("", urlsplit(url).path.rstrip("/"))
        except ValueError:
            continue
        if len(said) < 4 or not here or NOT_RECIPES.search(urlsplit(target).path) or "sponsored" in link["rel"]:
            continue
        if any(said in line and (line in around and len(around) <= 4 * len(line) or around in line and len(around) >= 0.6 * len(line)) for line in lines_):
            out.setdefault(target, {"url": target, "phrase": words[:200]})
    return list(out.values())[:6]


def confirmed(links: list[dict]) -> list[dict]:
    """Those that are a recipe, with its name. A link may as well go to a page about onions."""
    def look(item):
        try:
            return {**item, "title": read(*fetch(item["url"]), guess=False)["title"]}
        except (ValueError, httpx.HTTPError):
            return None
    if not links:
        return []
    pool = ThreadPoolExecutor(max_workers=4)
    try:
        jobs = [pool.submit(look, item) for item in links]
        done, _ = wait(jobs, timeout=20)
        return [job.result() for job in jobs if job in done and job.result()]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def read(page: str, url: str = "", guess: bool = True) -> dict:
    """The recipe of a page, with 'check' when it did not come from the page's own data. guess: the model may be asked."""
    reader = _Reader()
    reader.feed(page)
    reader.close()
    found = []
    for block in reader.blocks:
        block = re.sub(r"^\s*(?:<!--|/\*\s*<!\[CDATA\[\s*\*/|<!\[CDATA\[)|(?:-->|/\*\s*\]\]>\s*\*/|\]\]>)\s*$", "", block)
        try:
            data = json.loads(block, strict=False)
        except ValueError:
            continue
        found += [_recipe(node, url) for node in _recipes(data)]
    marked = _recipe(_marked(reader), url)
    whole = [r for r in (*found, marked) if _complete(r)]
    if whole:
        # A page may list other recipes by name: the one with the most in it is this page's.
        best = max(whole, key=lambda r: len(r["ingredients"]) + len(r["steps"]))
        return {**best, "notes": notes(page), "source_url": url, "source_name": _site(url), "check": False}
    if not guess:
        raise PageError("No recipe was found on that page.")
    title = next((r["title"] for r in (*found, marked) if r["title"]), "") or plain(reader.title)
    try:
        recipe = from_text("".join(reader.text), title)
    except Exception:
        log.exception("The model could not read a recipe page")
        recipe = None
    if recipe and recipe["title"]:
        return {**recipe, "source_url": url, "source_name": _site(url), "check": True}
    raise PageError("No recipe was found on that page. If there is one, copy it and use “Paste a recipe”.")
