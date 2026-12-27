"""The household's favourite recipes: saved copies, so they outlive the website."""
import json
import logging
import re
from difflib import SequenceMatcher
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import amounts, db, measures, recipe_page, video

log = logging.getLogger("homeguide")

SUMMARY = ("id", "title", "source_url", "source_name", "image_url", "servings", "servings_text",
           "prep_minutes", "cook_minutes", "total_minutes", "needs_check", "video_url")
FIELDS = ("title", "source_url", "source_name", "image_url", "servings", "servings_text", "prep_minutes",
          "cook_minutes", "total_minutes", "ingredients", "steps", "notes", "needs_check", "video_url")
IGNORED = {"a", "an", "the", "my", "our", "recipe", "recipes", "for", "of", "with", "and", "in", "some", "easy", "best"}
SAME = {"chili": "chilli", "chile": "chilli", "chilies": "chilli", "yogurt": "yoghurt", "lasagna": "lasagne"}


def _row(row, whole=True):
    item = {k: row[k] for k in SUMMARY}
    item["needs_check"] = bool(item["needs_check"])
    if whole:
        item |= {"ingredients": json.loads(row["ingredients"]), "steps": json.loads(row["steps"]), "notes": row["notes"]}
    return item


def _all():
    return db.connect().execute("SELECT * FROM recipes ORDER BY title COLLATE NOCASE, id").fetchall()


def get(recipe_id: int, servings: float | None = None, as_written: bool = False) -> dict | None:
    """One recipe, in metric measures unless as_written, with the oven and hob settings and the recipes it uses."""
    rows = _all()
    row = next((r for r in rows if r["id"] == recipe_id), None)
    if row is None:
        return None
    item = _row(row)
    lines, steps = item["ingredients"], item["steps"]
    if servings and not item["servings"]:
        raise ValueError("This recipe does not say how many it serves, so its amounts cannot be changed.")
    item["linked"] = linked(row, rows)
    item["used_in"] = [{"id": r["id"], "title": r["title"]} for r in rows if r["id"] != recipe_id and any(x.get("id") == recipe_id for x in linked(r, rows))]
    us = measures.american(" ".join(i["text"] for i in lines + steps))
    for line in lines:
        written = line["text"]
        if other := next((x for x in item["linked"] if x["phrase"] and _said(x["phrase"], written)), None):
            line["recipe"] = {k: other[k] for k in ("id", "title", "url") if other.get(k)}
        if not as_written:
            line["text"] = measures.metric(written, us)
        if servings:
            line["text"], line["scaled"] = amounts.scale(line["text"], servings / item["servings"])
    kinds = {}
    for step in steps:
        shown = measures.metric(step["text"], us)
        if heat := measures.heat(shown):
            step["heat"] = heat
            for h in heat:
                if h["text"] not in kinds.setdefault(h["kind"], []):
                    kinds[h["kind"]].append(h["text"])
        if not as_written:
            step["text"] = shown
    item["heat"] = kinds
    if not as_written:
        item["notes"] = "\n".join(measures.metric(line, us) for line in item["notes"].split("\n"))
    if servings:
        item["scaled_to"] = servings
    return item


# ---- recipes that use another one ----

def _said(phrase: str, text: str) -> bool:
    phrase, text = words(phrase), words(text)
    return any(text[i:i + len(phrase)] == phrase for i in range(len(text) - len(phrase) + 1)) if phrase else False


def linked(row, rows) -> list[dict]:
    """[{'id', 'title', 'url', 'phrase'}]: chosen by hand, linked to on the website, or an ingredient that has the
    whole name of another recipe. Without an id it is a page that is not saved here yet."""
    ids, urls, out, off = {r["id"]: r for r in rows}, {r["source_url"]: r for r in rows if r["source_url"]}, [], set()
    for x in json.loads(row["links"]):
        other = ids.get(x.get("recipe_id")) or urls.get(x.get("url"))
        if x.get("off"):
            off |= {other["id"] if other else None, x.get("url")} - {None}
        elif other and other["id"] != row["id"]:
            out.append({"id": other["id"], "title": other["title"], "url": x.get("url", ""), "phrase": x.get("phrase", "")})
        elif x.get("url") and not x.get("recipe_id") and not other:
            out.append({"title": x.get("title") or x.get("phrase") or x["url"], "url": x["url"], "phrase": x.get("phrase", "")})
    texts = [i["text"] for i in json.loads(row["ingredients"])]
    for other in rows:
        if other["id"] != row["id"] and len(words(other["title"])) > 1 and any(_said(other["title"], t) for t in texts):
            out.append({"id": other["id"], "title": other["title"], "url": "", "phrase": other["title"]})
    seen, kept = set(), []
    for x in out:
        key = x.get("id") or x["url"]
        if key not in seen | off:
            seen.add(key)
            kept.append(x)
    return kept


def _change_links(recipe_id: int, change) -> dict:
    conn = db.connect()
    with db.lock:
        row = conn.execute("SELECT links FROM recipes WHERE id=?", (recipe_id,)).fetchone()
        if row is None:
            raise KeyError(recipe_id)
        conn.execute("UPDATE recipes SET links=? WHERE id=?", (json.dumps(change(json.loads(row["links"])), ensure_ascii=False), recipe_id))
        conn.commit()
    return get(recipe_id)


def join(recipe_id: int, other_id: int, phrase: str = "") -> dict:
    if other_id == recipe_id:
        raise ValueError("A recipe cannot be part of itself.")
    if get(other_id) is None:
        raise ValueError("That recipe is not here any more.")
    return _change_links(recipe_id, lambda have: [x for x in have if x.get("recipe_id") != other_id] + [{"recipe_id": other_id, "phrase": phrase}])


def part(recipe_id: int, other_id: int | None = None, url: str = "") -> dict:
    """Take a link away, and keep that it was: neither the website nor the name brings it back."""
    item = get(recipe_id)
    if item is None:
        raise KeyError(recipe_id)
    gone = [x for x in item["linked"] if other_id and x.get("id") == other_id or url and x["url"] == url]
    urls = {x["url"] for x in gone if x["url"]}

    def change(have):
        kept = [x for x in have if not (other_id and x.get("recipe_id") == other_id or x.get("url") in urls)]
        return kept + [{"recipe_id": other_id, "off": True}] * bool(other_id) + [{"url": u, "off": True} for u in urls]
    return _change_links(recipe_id, change)


def look_again(recipe_id: int) -> dict:
    """Read the website once more, for the recipes it links to, and for its notes when there are none here."""
    item = get(recipe_id, as_written=True)
    if item is None:
        raise KeyError(recipe_id)
    if not item["source_url"]:
        raise ValueError("This recipe has no website.")
    page, final = recipe_page.fetch(item["source_url"])
    found = _found(page, final, item)
    if not item["notes"] and (notes := recipe_page.notes(page)):
        conn = db.connect()
        with db.lock:
            conn.execute("UPDATE recipes SET notes=? WHERE id=? AND notes=''", (notes, recipe_id))
            conn.commit()
    return _change_links(recipe_id, lambda have: have + [x for x in found if x["url"] not in {h.get("url") for h in have}])


def _found(page, url, recipe) -> list[dict]:
    try:
        return [{**x, "url": link(x["url"])} for x in recipe_page.confirmed(recipe_page.linked(page, url, recipe))]
    except Exception:  # the recipe itself is what matters
        log.exception("Could not look for linked recipes")
        return []


def link(url: str) -> str:
    """The same page has one link: without its position on the page or tracking tags. So has the same video."""
    url = url.strip()
    if "://" not in url and re.match(r"[\w-]+(?:\.[\w-]+)+(?:[/?]|$)", url):
        url = "https://" + url
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        host = None
    if not host or parts.scheme not in ("http", "https"):
        raise ValueError("That is not a web link.")
    if id_ := video.video_id(url):
        return video.link(id_)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not re.match(r"utm_|fbclid$|gclid$|mc_[ce]id$|igsh", k)]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path or "/", urlencode(query), ""))


def by_link(url: str) -> dict | None:
    row = db.connect().execute("SELECT * FROM recipes WHERE source_url=?", (url,)).fetchone()
    return _row(row) if row else None


def save(data: dict, recipe_id: int | None = None) -> dict:
    values = {k: data.get(k) for k in FIELDS}
    values["title"] = " ".join((values["title"] or "").split())
    if not values["title"]:
        raise ValueError("Give the recipe a name.")
    for name in ("ingredients", "steps"):
        values[name] = [{"group": " ".join((i.get("group") or "").split()), "text": " ".join(i["text"].split())}
                        for i in values[name] or [] if i["text"].strip()]
    if not values["ingredients"] or not values["steps"]:
        raise ValueError("A recipe needs at least one ingredient and one step.")
    values |= {name: json.dumps(values[name], ensure_ascii=False) for name in ("ingredients", "steps")}
    values["needs_check"] = int(bool(values["needs_check"]))
    fields = FIELDS
    if data.get("links") is not None:  # the form does not send them, and leaves them as they are
        values["links"], fields = json.dumps(data["links"], ensure_ascii=False), (*FIELDS, "links")
    values["source_url"] = link(values["source_url"]) if values["source_url"] else ""
    for name in ("source_name", "image_url", "servings_text", "notes"):
        values[name] = (values[name] or "").strip()
    values["video_url"] = link(values["video_url"]) if values["video_url"] else ""
    if values["source_url"] and not values["source_name"]:
        values["source_name"] = urlsplit(values["source_url"]).hostname.removeprefix("www.")
    if values["image_url"] and urlsplit(values["image_url"]).scheme not in ("http", "https"):
        values["image_url"] = ""
    conn = db.connect()
    with db.lock:
        same = conn.execute("SELECT id FROM recipes WHERE source_url=? AND source_url!='' AND id IS NOT ?",
                            (values["source_url"], recipe_id)).fetchone()
        if same:
            raise ValueError("There is already a recipe from that link.")
        if recipe_id is None:
            cur = conn.execute(f"INSERT INTO recipes ({','.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                               [values[k] for k in fields])
            recipe_id = cur.lastrowid
        else:
            cur = conn.execute(f"UPDATE recipes SET {','.join(k + '=?' for k in fields)}, updated_at=datetime('now') WHERE id=?",
                               [*(values[k] for k in fields), recipe_id])
            if not cur.rowcount:
                conn.rollback()
                raise KeyError(recipe_id)
        conn.commit()
    return get(recipe_id)


def delete(recipe_id: int) -> bool:
    conn = db.connect()
    with db.lock:
        cur = conn.execute("DELETE FROM recipes WHERE id=?", (recipe_id,))
        conn.commit()
    return bool(cur.rowcount)


def add_link(url: str, again: bool = False) -> dict:
    """Read a page and save its recipe. A link that is already here is given back as it is.
    A video gives drafts, not saved: they are to be checked by a person first. again: also when it was read before."""
    url = link(url)
    if id_ := video.video_id(url):
        saved = [_row(r, whole=False) for r in _all() if url in (r["video_url"], r["source_url"])]
        if saved and not again:
            return {"saved": saved, "drafts": []}
        drafts = video.read(id_)
        have = [h for d in drafts if d["source_url"] and (h := by_link(link(d["source_url"])))]  # its written recipe
        return {"saved": have or saved, "drafts": [] if have else drafts}
    if urlsplit(url).hostname in video.SITES:
        raise ValueError("That is not a link to one video. Open the video and copy its link.")
    if have := by_link(url):
        return {**have, "already": True}
    page, final = recipe_page.fetch(url)
    recipe = recipe_page.read(page, final)
    # The link that was given is what a person will paste again, so it is the one that is kept.
    return {**save({**recipe, "source_url": url, "needs_check": recipe["check"], "links": _found(page, final, recipe)}), "already": False}


# ---- finding one by what was said ----

def words(text: str) -> list[str]:
    found = [SAME.get(w, w) for w in re.findall(r"[^\W_]+", text.casefold().replace("'", "").replace("’", ""))]
    kept = [w for w in found if w not in IGNORED] or found
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in kept]


def _like(a, b):
    return 1.0 if a == b else SequenceMatcher(None, a, b, autojunk=False).ratio()


def score(asked: list[str], title: list[str]) -> float:
    """1 for every asked word in the title, however long it is. Speech recognition splits
    and misspells dishes ("shack shooka"), so the words are also compared run together."""
    if not asked or not title:
        return 0.0
    each = [max(_like(a, t) for t in title) for a in asked]
    covered = sum(s if s >= 0.75 else 0 for s in each) / len(asked)
    together = _like("".join(asked), "".join(title))
    return max(covered, together)


def find(asked: str, limit: int = 5) -> dict:
    """The recipe that was asked for: matched, choose (more than one fits) or no_match."""
    said = words(asked)
    found = sorted(((score(said, words(r["title"])), _like("".join(said), "".join(words(r["title"]))), r) for r in _all()),
                   key=lambda s: s[:2], reverse=True)
    found = [f for f in found if f[0] >= 0.7][:limit]
    if not found:
        return {"status": "no_match", "recipes": []}
    top = [f for f in found if f[0] >= found[0][0] - 0.1]
    alone = len(top) == 1 or (top[0][1] >= 0.95 and top[1][1] < 0.95)
    return {"status": "matched" if alone else "choose",
            "recipes": [_row(f[2], whole=False) for f in (top[:1] if alone else top)]}


def search(q: str = "") -> list[dict]:
    """For the page: a word in the name, else in an ingredient."""
    rows = _all()
    if not q.strip():
        return [_row(r, whole=False) for r in rows]
    asked = words(q)

    def has(text):
        there = words(text)
        return all(any(t.startswith(a) for t in there) for a in asked)

    return [_row(r, whole=False) for r in
            [*(r for r in rows if has(r["title"])),
             *(r for r in rows if not has(r["title"]) and has(" ".join(i["text"] for i in json.loads(r["ingredients"]))))]]
