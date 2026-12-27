"""Recipes from YouTube videos: the link, what counts as said, the order of the sources, and the API. YouTube is never asked."""
import json
import subprocess

import pytest

from app import llm, recipe_page, recipes, video, video_fetch

ID = "abcdefghijk"
WRITTEN = """My favourite stew!
Ingredients:
400 g beans
1 onion
2 tbsp olive oil
Method:
Chop the onion.
Fry it with the beans for 10 minutes.
Follow me: https://www.instagram.com/someone"""
SAID = ["today we make a bean stew with four hundred grams of beans", "one onion and two tablespoons of olive oil", "[Music]",
        "chop the onion and fry it with the beans for ten minutes", "some smoked paprika as well, about a/ teaspoon"] + ["and it is really very good"] * 12


def entry(**kw):
    return {"title": "", "servings": "", "prep": "", "cook": "", "ingredients": [], "steps": [], "notes": [], **kw}


@pytest.fixture
def tube(monkeypatch):
    """A video, and the model's answers in order. The questions it was asked are in .asked."""
    class Tube:
        info = {"title": "BEAN STEW RECIPE | So good!", "description": "", "uploader": "Some Cook", "thumbnail": "https://i.ytimg.com/a.jpg", "captions": [], "kind": "heard"}
        answers, asked = [], []
    tube = Tube()
    tube.info, tube.answers, tube.asked = dict(Tube.info), [], []

    def complete(system, user, **kw):
        tube.asked.append((system, user))
        return json.dumps(tube.answers.pop(0))
    monkeypatch.setattr(video, "fetch", lambda id_: dict(tube.info))
    monkeypatch.setattr(llm, "enabled", lambda: True)
    monkeypatch.setattr(llm, "complete", complete)
    return tube


def texts(lines):
    return [i["text"] for i in lines]


@pytest.mark.parametrize("url", [f"https://www.youtube.com/watch?v={ID}", f"youtube.com/watch?app=desktop&v={ID}&t=10s", f"https://youtu.be/{ID}?si=x",
                                 f"https://m.youtube.com/shorts/{ID}", f"https://www.youtube.com/live/{ID}?feature=share", f"https://www.youtube.com/embed/{ID}"])
def test_every_form_of_a_link_is_the_same_video(url):
    assert video.video_id(url) == ID and recipes.link(url) == f"https://www.youtube.com/watch?v={ID}"


@pytest.mark.parametrize("url", ["https://www.youtube.com/@someone", "https://www.youtube.com/playlist?list=PL1", "https://youtube.com.example.com/watch?v=" + ID,
                                 "https://example.com/watch?v=" + ID, f"https://www.youtube.com/watch?v={ID}extra", "https://youtu.be/", "https://www.youtube.com/watch?v=--config=/x"])
def test_other_links_are_not(url):
    assert video.video_id(url) is None


class TestSaid:
    SOURCE = video.Source("I've got a/ teaspoon each of salt. " + "and so on " * 10 + "maybe that's a/4 teaspoon of paprika. half a cup of cheddar, one and a half pounds of chickens, "
                          "thirty five grams of parmesean and 1 tbsp of oil")

    @pytest.mark.parametrize("line,heard", [
        ("1/4 tsp salt", "amount"), ("¼ tsp paprika", "ok"), ("0.5 cup cheddar", "ok"), ("1 1/2 lb chicken", "ok"), ("35 g parmesan", "ok"), ("350 g parmesan", "amount"),
        ("1 tablespoon oil", "ok"), ("salt", "ok"), ("2 eggs", ""), ("1 cup fresh", "")])
    def test_ingredients(self, line, heard):
        assert self.SOURCE.ingredient(line) == heard

    @pytest.mark.parametrize("said,number", [("four hundred", "400"), ("four hundred and fifty", "450"), ("three hundred fifty five", "355"), ("a hundred", "100"),
                                             ("twenty five", "25"), ("one and a half", "1/2"), ("400 and 2 eggs", "2"), ("two hundred and forty", "240")])
    def test_spoken_numbers(self, said, number):
        assert number in video._tokens(said)

    def test_numbers_in_a_step(self):
        assert self.SOURCE.numbers("Add 35 g of cheese.") and not self.SOURCE.numbers("Bake at 180 °C.")


class TestOrder:
    def test_the_written_recipe_it_links_to(self, tube, monkeypatch):
        tube.info["description"] = "Buy https://amzn.to/x and https://shop.example.com/. Another dish: https://example.com/soup\nRecipe: https://example.com/stew."
        page = {"title": "Bean stew", "ingredients": [{"group": "", "text": "1 onion"}], "steps": [{"group": "", "text": "Chop."}], "source_url": "https://example.com/stew",
                "source_name": "example.com", "image_url": "", "notes": "", "check": False}
        monkeypatch.setattr(recipe_page, "fetch", lambda url: (url, url))
        monkeypatch.setattr(recipe_page, "read", lambda p, url, guess: {**page, "title": "Bean stew" if "stew" in url else "Leek soup"})
        monkeypatch.setattr(recipe_page, "linked", lambda *a: [])
        [draft] = video.read(ID)
        assert (draft["source_url"], draft["video_url"], draft["image_url"]) == ("https://example.com/stew", video.link(ID), "https://i.ytimg.com/a.jpg")
        assert not tube.asked and "example.com" in draft["note"]

    def test_a_page_that_may_not_be_read_is_named(self, tube, monkeypatch):
        def fetch(url):
            raise recipe_page.PageError("That website does not let HomeGuide read the page.")
        monkeypatch.setattr(recipe_page, "fetch", fetch)
        tube.info["description"] = WRITTEN + "\nFull recipe: https://example.com/stew"
        tube.answers = [{"recipes": [entry(ingredients=["400 g beans", "1 onion", "2 tbsp olive oil"], steps=["Chop the onion."])]}]
        assert "https://example.com/stew" in video.read(ID)[0]["note"]

    def test_the_description_word_for_word(self, tube):
        tube.info |= {"description": WRITTEN, "captions": SAID}
        tube.answers = [{"recipes": [entry(ingredients=["400 g beans", "1 onion", "2 tbsp olive oil", "3 carrots"], steps=["Chop the onion.", "Fry it with the beans for 10 minutes.", "Serve with rice."])]}, {"steps": [], "notes": []}]
        [draft] = video.read(ID)
        assert texts(draft["ingredients"]) == ["400 g beans", "1 onion", "2 tbsp olive oil"] and texts(draft["steps"]) == ["Chop the onion.", "Fry it with the beans for 10 minutes."]
        assert (draft["title"], draft["source_name"], draft["source_url"], draft["doubts"]) == ("Bean stew", "Some Cook", "", [])
        assert "description. Check that nothing" in draft["note"]  # the captions had no more to say about its short steps

    def test_a_method_that_is_only_said(self, tube):
        tube.info |= {"description": WRITTEN.split("Method")[0], "captions": SAID}
        tube.answers = [{"recipes": [entry(ingredients=["400 g beans", "1 onion", "2 tbsp olive oil"])]}, {"steps": ["Fry for 10 minutes.", "Bake for 45 minutes."], "notes": []}]
        [draft] = video.read(ID)
        assert texts(draft["steps"]) == ["Fry for 10 minutes.", "Bake for 45 minutes."] and draft["doubts"] == ["Bake for 45 minutes."]
        assert "[Music]" not in tube.asked[1][1] and "2 tbsp olive oil" in tube.asked[1][1]

    def test_a_method_that_is_nowhere(self, tube):
        tube.info["description"] = WRITTEN.split("Method")[0]
        tube.answers = [{"recipes": [entry(ingredients=["400 g beans", "1 onion", "2 tbsp olive oil"])]}]
        [draft] = video.read(ID)
        assert draft["steps"] == [] and "add it before saving" in draft["note"]

    def test_everything_only_said_and_two_dishes(self, tube):
        tube.info |= {"captions": SAID, "title": "Two easy dinners"}
        tube.answers = [{"recipes": [entry(title="Bean stew", servings="4 people", ingredients=["400 g beans", "1/4 tsp smoked paprika", "3 eggs"], steps=["Fry for 10 minutes."]),
                                     entry(title="fried onion", ingredients=["1 onion", "2 tbsp olive oil"], steps=["Chop it."]), entry(title="Nothing")]}]
        stew, onion = video.read(ID)
        assert texts(stew["ingredients"]) == ["400 g beans", "1/4 tsp smoked paprika"] and stew["doubts"] == ["1/4 tsp smoked paprika"]
        assert stew["servings"] is None  # nobody said four
        assert onion["title"] == "Fried onion" and "check the amounts" in onion["note"]

    def test_nothing_written_or_said(self, tube):
        tube.info["description"] = "Like and subscribe!"
        with pytest.raises(recipe_page.PageError, match="on the screen"):
            video.read(ID)
        assert not tube.asked

    def test_captions_that_youtube_kept_back(self, tube):
        tube.info |= {"captions_error": "HTTP Error 429: Too Many Requests"}
        with pytest.raises(recipe_page.PageError, match="did not give what is said"):
            video.read(ID)

    def test_the_model_is_away(self, tube, monkeypatch):
        tube.info |= {"captions": SAID}
        monkeypatch.setattr(llm, "complete", lambda *a, **k: 1 / 0)
        with pytest.raises(recipe_page.PageError, match="Try again"):
            video.read(ID)


class TestFetching:
    @pytest.mark.parametrize("error,said", [("HTTP Error 429: Too Many Requests", "refusing"), ("Private video. Sign in", "private"), ("Video unavailable", "not available"), ("timed out", "reached")])
    def test_what_is_wrong_is_said(self, data_dir, monkeypatch, error, said):
        monkeypatch.setattr(video, "_run", lambda id_: {"error": error})
        monkeypatch.setattr(video, "_update", lambda: pytest.fail("an update does not help here"))
        with pytest.raises(recipe_page.PageError, match=said):
            video.fetch(ID)

    def test_an_update_when_youtube_changed(self, data_dir, monkeypatch):
        answers, updates = [{"error": "Unable to extract player"}, {"title": "x"}], []
        monkeypatch.setattr(video, "_run", lambda id_: answers.pop(0))
        monkeypatch.setattr(video, "_update", lambda: updates.append(1) or True)
        assert video.fetch(ID) == {"title": "x"} and updates == [1]

    def test_an_update_is_tried_once_a_day_and_only_a_newer_one_is_used(self, data_dir, monkeypatch):
        def pip(command, **kw):
            version = versions.pop(0)
            (data_dir / "yt-dlp-new" / f"yt_dlp-{version}.dist-info").mkdir(parents=True)
            return subprocess.CompletedProcess(command, 0, "", "")
        versions = ["2020.1.1", "2099.1.1"]
        monkeypatch.setattr(video.subprocess, "run", pip)
        assert not video._update() and video._newer() is None
        assert not video._update() and versions == ["2099.1.1"]
        (data_dir / "yt-dlp-looked").unlink()
        assert video._update() and video._newer() == data_dir / "yt-dlp"

    def test_captions_by_a_person_come_first(self):
        def form(url):
            return [{"ext": "vtt", "url": "no"}, {"ext": "json3", "url": url}]
        assert video_fetch.track({"subtitles": {"de": form("de"), "en-US": form("us")}, "automatic_captions": {"en": form("auto")}}) == ("us", "written")
        assert video_fetch.track({"automatic_captions": {"en": form("translated"), "en-orig": form("orig"), "en-de": form("x")}}) == ("orig", "heard")
        assert video_fetch.track({"automatic_captions": {"de": form("de"), "en": form("x?lang=de&tlang=en")}}) == ("", "")


class TestSaving:
    def draft(self, client, url=f"https://youtu.be/{ID}", **kw):
        return client.post("/api/recipes/link", json={"url": url, **kw})

    def test_a_video_is_checked_first_and_then_known(self, client, tube):
        tube.info |= {"description": WRITTEN}
        answer = {"recipes": [entry(ingredients=["400 g beans", "1 onion", "2 tbsp olive oil"], steps=["Chop the onion."])]}
        tube.answers = [answer, answer]
        found = self.draft(client).json()
        assert found["saved"] == [] and client.get("/api/recipes").json()["recipes"] == []
        saved = client.post("/api/recipes", json=found["drafts"][0]).json()
        assert saved["video_url"] == video.link(ID) and saved["source_name"] == "Some Cook" and not saved["needs_check"]
        assert [r["id"] for r in self.draft(client, video.link(ID)).json()["saved"]] == [saved["id"]] and len(tube.answers) == 1
        again = self.draft(client, again=True).json()
        assert client.post("/api/recipes", json={**again["drafts"][0], "title": "Second dish"}).status_code == 200

    def test_a_channel_is_not_a_video(self, client):
        said = self.draft(client, "https://www.youtube.com/@someone")
        assert said.status_code == 400 and "one video" in said.json()["detail"]

    def test_links_of_the_written_recipe_are_kept(self, client):
        body = {"title": "Stew", "ingredients": [{"text": "1 portion garlic sauce"}], "steps": [{"text": "Mix."}], "source_url": "https://example.com/stew", "video_url": video.link(ID),
                "links": [{"url": "https://example.com/garlic-sauce", "phrase": "garlic sauce", "title": "Garlic sauce"}]}
        saved = client.post("/api/recipes", json=body).json()
        assert [x["title"] for x in saved["linked"]] == ["Garlic sauce"]
        body.pop("links")
        assert client.put(f"/api/recipes/{saved['id']}", json=body).json()["linked"]


def test_a_server_without_schemas_still_answers(monkeypatch):
    import httpx
    sent = []

    def post(url, json, **kw):
        sent.append(json)
        code = 400 if "response_format" in json else 200
        return httpx.Response(code, json={"choices": [{"message": {"content": "{}"}}]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(llm.httpx, "post", post)
    monkeypatch.setattr(llm, "MODEL", "m")
    monkeypatch.setattr(llm, "BASE_URL", "http://x/v1")
    assert llm.complete("a", "b", schema={"type": "object"}) == "{}" and len(sent) == 2
