"""Recipes: reading a page, changing amounts, finding one by what was said, and the API."""
import json
import socket

import httpx
import pytest

from app import amounts, llm, measures, recipe_page, recipes


def page(node, **kw):
    return f'<html><head><title>x</title><script type="application/ld+json">{json.dumps(node)}</script></head><body>{kw.get("body", "")}</body></html>'


def node(**kw):
    return {"@context": "https://schema.org", "@type": "Recipe", "name": "Bean stew", "recipeYield": "4",
            "recipeIngredient": ["400g tin beans", "1 onion"], "recipeInstructions": ["Chop the onion.", "Add the beans."], **kw}


CLIENT = httpx.Client


def texts(lines):
    return [i["text"] for i in lines]


class TestReading:
    def test_plain(self):
        r = recipe_page.read(page(node(prepTime="PT10M", cookTime="PT1H", image="/a.jpg")), "https://www.example.com/stew")
        assert (r["title"], r["servings"], r["prep_minutes"], r["cook_minutes"], r["total_minutes"]) == ("Bean stew", 4, 10, 60, 70)
        assert texts(r["ingredients"]) == ["400g tin beans", "1 onion"] and texts(r["steps"]) == ["Chop the onion.", "Add the beans."]
        assert (r["image_url"], r["source_name"], r["check"]) == ("https://www.example.com/a.jpg", "example.com", False)

    @pytest.mark.parametrize("wrapped", [
        lambda n: {"@graph": [{"@type": "WebPage", "name": "Site"}, n]},
        lambda n: [n],
        lambda n: {"@type": "WebPage", "mainEntity": n},
        lambda n: {**n, "@type": ["Recipe", "NewsArticle"]},
        lambda n: {**n, "@type": "http://schema.org/Recipe"},
    ])
    def test_where_sites_put_it(self, wrapped):
        assert recipe_page.read(page(wrapped(node())))["title"] == "Bean stew"

    @pytest.mark.parametrize("given", [
        [{"@type": "HowToStep", "name": "Step 1", "text": "Chop."}, {"@type": "HowToStep", "text": "Fry."}],
        "Chop.\nFry.", "1. Chop.\n2. Fry.", "<ol><li>Chop.</li><li>Fry.</li></ol>", "<p>Chop.</p><p>Fry.</p>",
        [{"@type": "HowToStep", "name": "Chop.", "text": "Chop."}, {"@type": "HowToStep", "name": "Fry."}],
        {"@type": "ItemList", "itemListElement": [{"@type": "HowToStep", "text": "Chop."}, {"@type": "HowToStep", "text": "Fry."}]},
    ])
    def test_forms_of_the_steps(self, given):
        assert texts(recipe_page.read(page(node(recipeInstructions=given)))["steps"]) == ["Chop.", "Fry."]

    def test_sections_and_step_names(self):
        given = [{"@type": "HowToSection", "name": "For the sauce", "itemListElement": [{"@type": "HowToStep", "name": "Base", "text": "Fry it."}]}]
        assert recipe_page.read(page(node(recipeInstructions=given)))["steps"] == [{"group": "For the sauce", "text": "Base: Fry it."}]

    def test_encoded_text(self):
        r = recipe_page.read(page(node(name="Mac &amp;amp; cheese", recipeIngredient=["1 cup yoghurt (, full fat)", "2 tsp masala ((Note 1))", "&frac12; tsp <b>salt</b>"])))
        assert r["title"] == "Mac & cheese"
        assert recipe_page.read(page(node(name="Bean stew recipe")))["title"] == "Bean stew"
        assert texts(r["ingredients"]) == ["1 cup yoghurt (full fat)", "2 tsp masala (Note 1)", "½ tsp salt"]

    def test_broken_json_beside_a_good_block(self):
        bad = '<script type="application/ld+json">{"@type": "Recipe", </script>'
        assert recipe_page.read(bad + page(node()))["title"] == "Bean stew"
        newline = page(node()).replace("Bean stew", "Bean\n stew")
        assert recipe_page.read(newline)["title"] == "Bean stew"

    def test_the_fullest_recipe_is_the_pages(self):
        other = node(name="See also", recipeIngredient=["1 egg"], recipeInstructions=["Boil."])
        assert recipe_page.read(page([other, node()]))["title"] == "Bean stew"

    def test_older_marks(self):
        r = recipe_page.read('<div itemscope itemtype="http://schema.org/Recipe"><h1 itemprop="name">Bean stew</h1><p itemprop="recipeYield">Serves 4</p>'
                             '<time itemprop="cookTime" datetime="PT30M">half an hour</time><ul><li itemprop="recipeIngredient">1 <b>onion</b><li itemprop="recipeIngredient">2 tins beans</ul>'
                             '<div itemprop="recipeInstructions"><ol><li>Chop.</li><li>Fry.</li></ol></div></div>')
        assert (r["title"], r["servings"], r["cook_minutes"]) == ("Bean stew", 4, 30)
        assert texts(r["ingredients"]) == ["1 onion", "2 tins beans"] and texts(r["steps"]) == ["Chop.", "Fry."]

    def test_no_recipe(self, monkeypatch):
        monkeypatch.setattr(llm, "BASE_URL", "")
        with pytest.raises(recipe_page.PageError, match="No recipe"):
            recipe_page.read("<html><body>Our blog</body></html>")

    @pytest.mark.parametrize("text,expected", [("PT1H30M", 90), ("P0DT0H45M", 45), ("PT75M", 75), ("1 hour 10 minutes", 70), ("45", 45),
                                               ("PT0S", None), ("", None), (None, None), ("overnight", None), ("PT", None)])
    def test_minutes(self, text, expected):
        assert recipe_page.minutes(text) == expected

    @pytest.mark.parametrize("given,number,words", [("Serves 8", 8, "Serves 8"), (["3", "3 - 4"], 3, "3 - 4"), (["16", "1 loaf"], 1, "1 loaf"),
                                                    (6, 6, "6"), (None, None, ""), ("a crowd", None, "a crowd")])
    def test_servings(self, given, number, words):
        assert recipe_page.servings(given) == (number, words)


class TestModel:
    """The model may pick lines, not write them."""

    def _answer(self, monkeypatch, answer):
        monkeypatch.setattr(llm, "BASE_URL", "http://model")
        monkeypatch.setattr(llm, "complete", lambda *a, **k: answer)

    def test_only_what_is_there(self, monkeypatch):
        self._answer(monkeypatch, '```json\n' + json.dumps({"title": "Bean stew", "servings": "Serves 4", "prep": "", "cook": "2 hours",
                     "ingredients": ["1 onion", "2 tsp cumin"], "steps": ["1. Chop the onion.", "Serve with rice."]}) + '\n```')
        r = recipe_page.read("<title>Bean stew</title><p>Serves 4</p><p>1 onion</p><p>Chop the onion.</p>", "https://example.com/")
        assert texts(r["ingredients"]) == ["1 onion"] and texts(r["steps"]) == ["Chop the onion."]
        assert r["servings"] == 4 and r["cook_minutes"] is None and r["check"] is True

    @pytest.mark.parametrize("answer", ["", "Sorry", "[]", "{", '{"ingredients": [], "steps": []}', '{"ingredients": 4, "steps": [{}]}'])
    def test_no_use(self, monkeypatch, answer):
        self._answer(monkeypatch, answer)
        assert recipe_page.from_text("1 onion") is None


class TestFetching:
    def _resolve(self, monkeypatch, *addresses):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (x, 443)) for x in addresses])

    @pytest.mark.parametrize("address", ["192.168.1.1", "127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "fe80::1%eth0", "fd00::1", "0.0.0.0", "100.64.0.1", "::ffff:192.168.1.1"])
    def test_nothing_on_the_home_network(self, monkeypatch, address):
        self._resolve(monkeypatch, address)
        with pytest.raises(recipe_page.PageError, match="on the internet"):
            recipe_page.fetch("https://recipes.example/")
        self._resolve(monkeypatch, "93.184.216.34", address)
        with pytest.raises(recipe_page.PageError):
            recipe_page.fetch("https://recipes.example/")

    @pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://a.example/", "https://user:pw@a.example/", "https:///x", "https://a.example:99999/"])
    def test_only_web_links(self, monkeypatch, url):
        self._resolve(monkeypatch, "93.184.216.34")
        with pytest.raises(recipe_page.PageError):
            recipe_page.fetch(url)

    def _serve(self, monkeypatch, handler):
        monkeypatch.setattr(recipe_page.httpx, "Client", lambda **kw: CLIENT(transport=httpx.MockTransport(handler), follow_redirects=False))

    def test_the_checked_address_is_the_one_used(self, monkeypatch):
        self._resolve(monkeypatch, "93.184.216.34")
        seen = []

        def handler(request):
            seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
            return httpx.Response(200, html="<p>hello</p>")
        self._serve(monkeypatch, handler)
        assert recipe_page.fetch("https://recipes.example/a") == ("<p>hello</p>", "https://recipes.example/a")
        assert seen == [("93.184.216.34", "recipes.example", "recipes.example")]

    def test_a_redirect_is_checked_too(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [(0, 0, 0, "", ("192.168.1.1" if host == "router" else "93.184.216.34", 80))])
        self._serve(monkeypatch, lambda request: httpx.Response(302, headers={"location": "http://router/admin"}))
        with pytest.raises(recipe_page.PageError, match="on the internet"):
            recipe_page.fetch("https://recipes.example/a")
        self._serve(monkeypatch, lambda request: httpx.Response(302, headers={"location": "/a"}))
        with pytest.raises(recipe_page.PageError, match="circles"):
            recipe_page.fetch("https://recipes.example/a")

    @pytest.mark.parametrize("status,said", [(403, "Paste a recipe"), (404, "no page"), (500, "500")])
    def test_refusals(self, monkeypatch, status, said):
        self._resolve(monkeypatch, "93.184.216.34")
        self._serve(monkeypatch, lambda request: httpx.Response(status))
        with pytest.raises(recipe_page.PageError, match=said):
            recipe_page.fetch("https://recipes.example/a")

    def test_not_a_page_or_too_large(self, monkeypatch):
        self._resolve(monkeypatch, "93.184.216.34")
        self._serve(monkeypatch, lambda request: httpx.Response(200, content=b"x", headers={"content-type": "image/png"}))
        with pytest.raises(recipe_page.PageError, match="not a web page"):
            recipe_page.fetch("https://recipes.example/a")
        monkeypatch.setattr(recipe_page, "MAX_BYTES", 10)
        self._serve(monkeypatch, lambda request: httpx.Response(200, html="x" * 100))
        with pytest.raises(recipe_page.PageError, match="too large"):
            recipe_page.fetch("https://recipes.example/a")


class TestAmounts:
    @pytest.mark.parametrize("line,double", [
        ("2 garlic cloves", "4 garlic cloves"), ("1½ tsp cumin", "3 tsp cumin"), ("1 1/4 tsp salt", "2½ tsp salt"), ("0.75 pound beef", "1½ pounds beef"),
        ("500g mince", "1000g mince"), ("1.5kg lamb", "3kg lamb"), ("12-14 olives", "24-28 olives"), ("1 to 2 chillies", "2 to 4 chillies"),
        ("2 x 400g tins of tomatoes", "4 x 400g tins of tomatoes"), ("2x400g cans tomatoes", "4x400g cans tomatoes"), ("2 400g tins tomatoes", "4 400g tins tomatoes"),
        ("400g tin beans", "2 x 400g tin beans"), ("1 (400g) tin beans", "2 (400g) tin beans"), ("1 (28-ounce; 794g) can tomatoes", "2 (28-ounce; 794g) can tomatoes"),
        ("1 tin (400g) beans", "2 tin (400g) beans"), ("3 cups (360g) flour", "6 cups (720g) flour"), ("1kg/2¼lb beef", "2kg/4½lb beef"),
        ("500 ml stock (made with 2 stock cubes)", "1000 ml stock (made with 4 stock cubes)"), ("juice of 1 lemon", "juice of 2 lemon"), ("zest and juice of ½ lime", "zest and juice of 1 lime"),
        ("1 red, 1 yellow pepper", "2 red, 2 yellow pepper"), ("Half a cucumber", "1 cucumber"), ("Two eggs", "4 eggs"), ("1cm ginger", "1cm ginger"), ("1 onion, cut into 8 wedges", "2 onion, cut into 8 wedges"),
        ("2 steaks, about 200g each", "4 steaks, about 200g each"), ("1 cup sugar", "2 cups sugar"), ("salt", "salt"), ("A pinch of salt", "A pinch of salt"), ("1 cal cooking spray", "1 cal cooking spray"),
        ("2 tbsp oil, plus 1 tbsp for frying", "4 tbsp oil, plus 2 tbsp for frying"),
    ])
    def test_double(self, line, double):
        assert amounts.scale(line, 2)[0] == double

    @pytest.mark.parametrize("line,factor,expected", [("3 eggs", .5, "1½ eggs"), ("1 tsp salt", .25, "¼ tsp salt"), ("100g butter", 1 / 3, "33g butter"), ("2 cups flour", .5, "1 cup flour"),
                                                      ("1 tbsp oil", 4 / 3, "1⅓ tbsp oil"), ("5g yeast", 1.5, "7.5g yeast"), ("250ml milk", 1.5, "375ml milk")])
    def test_other_factors(self, line, factor, expected):
        assert amounts.scale(line, factor)[0] == expected

    def test_says_when_nothing_changed(self):
        assert amounts.scale("salt to taste", 2) == ("salt to taste", False)
        assert amounts.scale("anything", 1) == ("anything", True)

    @pytest.mark.parametrize("line", ["", "1/0 cup", "½", "(", "1 (", "٣ eggs", "1" * 400 + "g", "1/2/3", "-1 egg", "1–", "½½ x x 2"])
    def test_odd_lines_do_no_harm(self, line):
        for factor in (.1, 2, 100):
            assert isinstance(amounts.scale(line, factor)[0], str)


def add(title, **kw):
    return recipes.save({"title": title, "servings": 4, "ingredients": [{"text": "400g tin beans"}, {"text": "Salt"}], "steps": [{"text": "Cook."}], **kw})


class TestFinding:
    @pytest.fixture(autouse=True)
    def saved(self, data_dir):
        for title in ("Chilli con carne", "Chicken tikka masala", "Chicken pie", "Shakshuka", "The best chocolate brownies", "Mum's lasagne"):
            add(title)

    @pytest.mark.parametrize("said,title", [("my chilli recipe", "Chilli con carne"), ("chili con carne", "Chilli con carne"), ("chilly con carnie", "Chilli con carne"), ("shack shooka", "Shakshuka"),
                                            ("chocolate brownie", "The best chocolate brownies"), ("mums lasagna", "Mum's lasagne"), ("chicken pie", "Chicken pie"), ("tikka masala", "Chicken tikka masala")])
    def test_the_one(self, said, title):
        found = recipes.find(said)
        assert found["status"] == "matched" and [r["title"] for r in found["recipes"]] == [title]

    def test_more_than_one(self):
        found = recipes.find("the chicken recipe")
        assert found["status"] == "choose" and {r["title"] for r in found["recipes"]} == {"Chicken pie", "Chicken tikka masala"}

    @pytest.mark.parametrize("said", ["beef wellington", "pancakes", "the", "???", "fish pie"])
    def test_none_is_none(self, said):
        assert recipes.find(said) == {"status": "no_match", "recipes": []}


class TestApi:
    BODY = {"title": "Bean stew", "servings": 4, "ingredients": [{"text": "400g tin beans"}, {"group": "Sauce", "text": "Salt"}], "steps": [{"text": "Cook."}]}

    def test_a_whole_life(self, client):
        made = client.post("/api/recipes", json=self.BODY).json()
        at = f"/api/recipes/{made['id']}"
        assert made["ingredients"][1] == {"group": "Sauce", "text": "Salt"}
        assert [i["text"] for i in client.get(at, params={"servings": 8}).json()["ingredients"]] == ["2 x 400g tin beans", "Salt"]
        assert client.get(at).json() == made
        assert client.put(at, json={**self.BODY, "title": "Stew", "notes": "Good"}).json()["notes"] == "Good"
        assert [r["title"] for r in client.get("/api/recipes", params={"q": "bean"}).json()["recipes"]] == ["Stew"]  # by ingredient
        assert client.get("/api/recipes", params={"q": "beef"}).json() == {"recipes": []}
        assert client.get("/api/recipes/find", params={"q": "stew"}).json()["status"] == "matched"
        assert client.delete(at).status_code == 200
        assert [client.get(at).status_code, client.put(at, json=self.BODY).status_code, client.delete(at).status_code] == [404] * 3

    @pytest.mark.parametrize("change", [{"title": " "}, {"ingredients": []}, {"steps": [{"text": " "}]}, {"servings": 0}, {"source_url": "javascript:alert(1)"}])
    def test_refused(self, client, change):
        assert client.post("/api/recipes", json={**self.BODY, **change}).status_code in (400, 422)
        assert client.get("/api/recipes").json() == {"recipes": []}

    def test_no_servings_no_scaling(self, client):
        made = client.post("/api/recipes", json={**self.BODY, "servings": None}).json()
        assert client.get(f"/api/recipes/{made['id']}", params={"servings": 2}).status_code == 409

    def test_by_link(self, client, monkeypatch):
        monkeypatch.setattr(recipe_page, "fetch", lambda url: (page(node(image="javascript:x")), url))
        first = client.post("/api/recipes/link", json={"url": "www.example.com/stew?utm_source=a&id=2#method"}).json()
        assert (first["source_url"], first["already"], first["needs_check"], first["image_url"]) == ("https://www.example.com/stew?id=2", False, False, "")
        monkeypatch.setattr(recipe_page, "fetch", lambda url: pytest.fail("Already here"))
        again = client.post("/api/recipes/link", json={"url": "https://WWW.example.com/stew?id=2"}).json()
        assert again["already"] and again["id"] == first["id"]
        assert client.post("/api/recipes", json={**self.BODY, "source_url": first["source_url"]}).status_code == 400
        assert client.post("/api/recipes/link", json={"url": "chilli"}).status_code == 400

    def test_a_refusal_is_said(self, client, monkeypatch):
        def refuse(url):
            raise recipe_page.PageError("That website does not let HomeGuide read the page.")
        monkeypatch.setattr(recipe_page, "fetch", refuse)
        answer = client.post("/api/recipes/link", json={"url": "https://a.example/"})
        assert answer.status_code == 400 and "does not let" in answer.json()["detail"]

    def test_checked_by_saving(self, client, monkeypatch):
        monkeypatch.setattr(recipe_page, "fetch", lambda url: ("<p>x</p>", url))
        monkeypatch.setattr(recipe_page, "read", lambda p, url: {**self.BODY, "source_url": url, "source_name": "a", "check": True})
        made = client.post("/api/recipes/link", json={"url": "https://a.example/"}).json()
        assert made["needs_check"]
        assert not client.put(f"/api/recipes/{made['id']}", json={**self.BODY, "source_url": made["source_url"]}).json()["needs_check"]

    def test_paste(self, client, monkeypatch):
        monkeypatch.setattr(llm, "BASE_URL", "")
        assert client.post("/api/recipes/paste", json={"text": "x"}).status_code == 503
        monkeypatch.setattr(llm, "BASE_URL", "http://model")
        monkeypatch.setattr(llm, "complete", lambda *a, **k: json.dumps({"title": "Stew", "ingredients": ["1 onion"], "steps": ["Chop it."]}))
        assert client.post("/api/recipes/paste", json={"text": "Stew\n1 onion\nChop it."}).json()["title"] == "Stew"
        assert client.post("/api/recipes/paste", json={"text": "Nothing"}).status_code == 422
        monkeypatch.setattr(llm, "complete", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("no")))
        assert client.post("/api/recipes/paste", json={"text": "x"}).status_code == 502
        assert client.get("/api/recipes").json() == {"recipes": []}

    def test_recipes_stay_out_of_the_manual_search(self, client):
        client.post("/api/recipes", json=self.BODY)
        assert client.get("/query", params={"q": "bean stew"}).json()["status"] == "no_match"
        assert client.get("/health").json()["chunks"] == 0

    def test_pages(self, client):
        assert "favourite recipes" in client.get("/recipes").text and "/recipes" in client.get("/").text


class TestNotes:
    @pytest.mark.parametrize("body,found", [
        ('<h3>Notes</h3><div class="wprm-recipe-notes"><span style="display: block;">* Use lean beef.</span><div class="s"></div><span style="display: block;"><b>TO STORE</b>: One week.</span></div><p>After</p>', "* Use lean beef.\nTO STORE: One week."),
        ('<div class="wprm-recipe-notes-container"><div class="x wprm-recipe-notes"><div>1. Mild.</div><div>2. Hot.</div></div></div>', "1. Mild.\n2. Hot."),
        ('<div class="tasty-recipes-notes"><h3>Notes</h3><ol><li>First</li><li>Second</li></ol></div>', "1. First\n2. Second"),
        ('<h2>Recipe tips</h2><h3>Sides</h3><p>Rice.</p><p>Leave a comment below!</p><h2>Comments</h2><p>Lovely</p>', "Sides\nRice."),
        ('<h4>Cook’s Notes</h4><p>Rest it.</p><section><p>Other</p></section>', "Rest it."),
        ('<p class="comment-notes">Your email address</p><h2>Community Tips and Praise</h2><p>Great</p><span>Tip</span>', ""),
        ('<div class="molecule-tip"><svg><title>x</title></svg><button>Print</button>Swap it.</div>', "Swap it."), ("<div class=\"wprm-recipe-notes\"><p>Open", "Open"), ("", ""),
    ])
    def test_where_sites_put_them(self, body, found):
        assert recipe_page.notes(page(node(), body=body)) == found

    def test_saved_shown_and_looked_for_again(self, client, monkeypatch):
        body = '<div class="wprm-recipe-notes"><p>Makes 2 cups at 350°F.</p></div>'
        monkeypatch.setattr(recipe_page, "fetch", lambda url: (page(node(), body=body), url))
        made = client.post("/api/recipes/link", json={"url": "https://a.example/"}).json()
        at = f"/api/recipes/{made['id']}"
        assert made["notes"] == "Makes 480ml at 180°C."
        assert client.get(at, params={"as_written": True}).json()["notes"] == "Makes 2 cups at 350°F."
        sent = {k: made[k] for k in ("title", "ingredients", "steps", "source_url")}
        assert client.put(at, json={**sent, "notes": "Mine"}).status_code == 200
        assert client.post(at + "/look").json()["notes"] == "Mine"
        client.put(at, json={**sent, "notes": ""})
        assert client.post(at + "/look").json()["notes"] == "Makes 480ml at 180°C."


class TestMeasures:
    @pytest.mark.parametrize("line,shown", [
        ("1 1/2 cups beef stock", "360ml beef stock"), ("2 lbs ground beef (80/20 * See notes)", "900g ground beef (80/20 * See notes)"), ("28 oz tomatoes", "800g tomatoes"),
        ("1 cup (240ml) milk", "240ml milk"), ("3 cups (360g) flour", "360g flour"), ("1 stick (113g) butter", "113g butter"), ("2 sticks unsalted butter", "225g unsalted butter"),
        ("2 sticks of celery", "2 sticks of celery"), ("1 (14 oz) can beans", "1 (400g) can beans"), ("1 (28-ounce; 794g) can tomatoes", "1 (794g) can tomatoes"), ("500 g / 1 lb mince", "500 g mince"),
        ("1.5 lb / 750 g chicken", "750 g chicken"), ("800g-1kg/1¾-2¼lb pasta", "800g-1kg pasta"), ("1 pint milk", "570ml milk"), ("half a cup of sugar", "120ml of sugar"), ("2-3 cups water", "480-720ml water"),
        ("1 lb 2 oz lamb", "500g lamb"), ("8 fl oz cream", "240ml cream"), ("5 cups stock", "1.2 litres stock"), ("3 lb potatoes", "1.35kg potatoes"), ("1/4 ounce yeast", "7g yeast"),
        ("9x13-inch dish", "23x33cm dish"), ('an 8" log', "a 20cm log"), ("a 23cm / 9 inch tin", "a 23cm tin"), ("cut 2 in half", "cut 2 in half"), ("spoon it into a cup, then", "spoon it into a cup, then"),
        ("2 tbsp oil", "2 tbsp oil"), ("10 paper cups", "10 paper cups"), ("salt", "salt"), ("400g tin beans", "400g tin beans"),
        ("Bake at 350°F (180°C) for 20 mins", "Bake at 180°C for 20 mins"), ("to 375 degrees F (190 degrees C).", "to 190°C."), ("Bake at 350F.", "Bake at 180°C."), ("Oven at 400 degrees", "Oven at 200°C"),
        ("350-375°F", "180-190°C"), ("200C/180C fan/gas 6", "200°C/180°C fan/gas 6"), ("gas mark 4/180°C/160°C Fan/350ºF, and", "gas mark 4/180°C/160°C Fan, and"), ("until it is 165°F inside", "until it is 74°C inside"),
    ])
    def test_shown(self, line, shown):
        assert measures.metric(line) == shown
        assert measures.metric(shown) == shown

    def test_an_american_pint(self):
        assert measures.metric("1 pint cream", measures.american("1 pint cream 2 cups flour")) == "480ml cream"

    @pytest.mark.parametrize("line", ["", "1/0 cup", "½", "(1 cup", "٣ cups", "1" * 300 + " cups", "1/2/3 lb", "-1 inch", "1– oz", "½½ cups x x 2", "9999999 °F", "1 cup (" * 50])
    def test_odd_lines_do_no_harm(self, line):
        assert isinstance(measures.metric(line), str) and isinstance(measures.heat(line), list)

    @pytest.mark.parametrize("step,found", [
        ("Heat oven to 180°C/160°C fan/gas 4.", [("oven", "180°C, 160°C fan, gas 4")]), ("Preheat the oven to gas mark 4/180°C/160°C Fan, and", [("oven", "gas 4, 180°C, 160°C fan")]),
        ("Place over medium heat. Increase the heat to high and add the beef.", [("hob", "medium heat"), ("hob", "high heat")]), ("Add the rest and reduce to low.", [("hob", "low heat")]),
        ("Fry over a medium-high heat", [("hob", "medium-high heat")]), ("Bake until a thermometer in the centre shows 88°C.", [("inside", "88°C")]), ("Chop the onion.", []), ("Turn off the heat.", []),
    ])
    def test_heat(self, step, found):
        assert [(h["kind"], h["text"]) for h in measures.heat(step)] == found


class TestLinked:
    LINE = '<li><input type="checkbox"><span>2</span> tablespoon <a href="/taco-seasoning/">taco seasoning</a></li>'
    NAV = '<ul><li><a href="/category/beef/">Beef</a></li><li><a href="/beans/">Beans</a></li></ul>'

    def chilli(self):
        return page(node(name="Chilli", recipeIngredient=["500g beef", "2 tablespoon taco seasoning", "1 cup beans"]), body=self.NAV + self.LINE)

    def web(self, monkeypatch):
        pages = {"https://a.example/chilli": self.chilli(), "https://a.example/taco-seasoning/": page(node(name="Taco Seasoning"))}

        def fetch(url):
            if url not in pages:
                raise recipe_page.PageError("No")
            return pages[url], url
        monkeypatch.setattr(recipe_page, "fetch", fetch)

    def test_only_the_links_of_its_own_lines(self):
        recipe = recipe_page.read(self.chilli())
        assert recipe_page.linked(self.chilli(), "https://a.example/chilli", recipe) == [{"url": "https://a.example/taco-seasoning/", "phrase": "taco seasoning"}]
        for other in ("https://shop.example/x", "/glossary/taco", "/chilli#top", "javascript:x", "http://[bad"):
            changed = self.chilli().replace("/taco-seasoning/", other)
            assert recipe_page.linked(changed, "https://a.example/chilli", recipe) == []

    @pytest.mark.parametrize("first", ["chilli", "taco-seasoning/"])
    def test_both_saved_in_either_order(self, client, monkeypatch, first):
        self.web(monkeypatch)
        links = ["chilli", "taco-seasoning/"]
        for name in (first, *(n for n in links if n != first)):
            assert client.post("/api/recipes/link", json={"url": f"https://a.example/{name}"}).status_code == 200
        ids = {r["title"]: r["id"] for r in client.get("/api/recipes").json()["recipes"]}
        chilli = client.get(f"/api/recipes/{ids['Chilli']}", params={"servings": 8}).json()
        assert chilli["ingredients"][1]["recipe"] == {"id": ids["Taco Seasoning"], "title": "Taco Seasoning", "url": "https://a.example/taco-seasoning/"}
        assert client.get(f"/api/recipes/{ids['Taco Seasoning']}").json()["used_in"] == [{"id": ids["Chilli"], "title": "Chilli"}]

    def test_one_that_is_not_saved_yet_and_taking_it_away(self, client, monkeypatch):
        self.web(monkeypatch)
        made = client.post("/api/recipes/link", json={"url": "https://a.example/chilli"}).json()
        at = f"/api/recipes/{made['id']}"
        assert made["ingredients"][1]["recipe"] == {"title": "Taco Seasoning", "url": "https://a.example/taco-seasoning/"}
        assert client.put(at, json={k: made[k] for k in ("title", "ingredients", "steps", "source_url")}).json()["linked"] == made["linked"]
        assert client.delete(at + "/links", params={"url": "https://a.example/taco-seasoning/"}).json()["linked"] == []
        assert client.post(at + "/look").json()["linked"] == []

    def test_by_name_and_by_hand(self, client):
        one = add("Lamb curry", ingredients=[{"text": "Naan bread, to serve"}, {"text": "1 lb lamb"}])
        naan, raita = add("Naan bread"), add("Raita")
        at = f"/api/recipes/{one['id']}"
        assert client.get(at).json()["ingredients"][0]["recipe"]["id"] == naan["id"]
        assert client.delete(at + "/links", params={"other": naan["id"]}).json()["linked"] == []
        joined = client.post(at + "/links", json={"recipe_id": raita["id"], "phrase": "1 lb lamb"}).json()
        assert joined["ingredients"][1] == {"group": "", "text": "450g lamb", "recipe": {"id": raita["id"], "title": "Raita"}}
        assert client.post(at + "/links", json={"recipe_id": naan["id"]}).json()["linked"][-1]["id"] == naan["id"]
        assert client.get(at, params={"as_written": True}).json()["ingredients"][1]["text"] == "1 lb lamb"
        client.delete(f"/api/recipes/{raita['id']}")
        assert [x["title"] for x in client.get(at).json()["linked"]] == ["Naan bread"]
        for bad, status in ((one["id"], 400), (999, 400)):
            assert client.post(at + "/links", json={"recipe_id": bad}).status_code == status
        assert client.post("/api/recipes/999/links", json={"recipe_id": naan["id"]}).status_code == 404
        assert client.post(at + "/look").status_code == 400
