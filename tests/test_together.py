"""Requests that arrive together: two Echos asking at once, or a page loading all its parts."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from app import db, ingest

RECIPE = {"title": "Pancakes", "servings": 2, "ingredients": [{"group": "", "text": "100g flour"}],
          "steps": [{"group": "", "text": "Fry on medium heat."}]}


def _together(calls, workers=16):
    with ThreadPoolExecutor(workers) as pool:
        return [f.result() for f in [pool.submit(c) for c in calls]]


def test_same_question_many_times(client, stub_embeddings, add_doc):
    stub_embeddings.set("sausages", 0.85)
    add_doc("Cook sausages at 200C for 12 minutes.\n" * 3)
    one = client.get("/query", params={"q": "sausages cooking time"})
    assert one.json()["results"]
    for got in _together([lambda: client.get("/query", params={"q": "sausages cooking time"})] * 200):
        assert (got.status_code, got.json()) == (200, one.json())


def test_same_recipe_many_times(client):
    path = f"/api/recipes/{client.post('/api/recipes', json=RECIPE).json()['id']}"
    one = client.get(path).json()
    for got in _together([lambda: client.get(path)] * 200):
        assert (got.status_code, got.json()) == (200, one)


def test_reading_while_others_write(client):
    path = f"/api/recipes/{client.post('/api/recipes', json=RECIPE).json()['id']}"
    write = [lambda n=n: client.post("/api/recipes", json={**RECIPE, "title": f"Soup {n}"}) for n in range(40)]
    read = [lambda: client.get(path), lambda: client.get("/api/recipes")] * 40
    calls = [c for group in zip(write, read[::2], read[1::2]) for c in group]
    assert {r.status_code for r in _together(calls)} <= {200, 201}
    assert len(client.get("/api/recipes").json()["recipes"]) == 41


def test_a_failed_write_leaves_nothing_behind_and_blocks_nobody(data_dir):
    conn = db.connect()
    with pytest.raises(ZeroDivisionError):
        with db.lock:
            conn.execute("INSERT INTO documents (title, filename) VALUES ('half', 'x.md')")
            1 / 0

    def write():
        other = db.connect()
        with db.lock:
            other.execute("INSERT INTO documents (title, filename) VALUES ('whole', 'y.md')")
            other.commit()

    _together([write], 1)
    assert [r["title"] for r in conn.execute("SELECT title FROM documents")] == ["whole"]


def test_a_failed_indexing_keeps_no_passages(data_dir, stub_embeddings, monkeypatch):
    """The error is still recorded, and half an index is not."""
    conn = db.connect()
    with db.lock:
        doc_id = conn.execute("INSERT INTO documents (title, filename) VALUES ('t', 'doc.md')").lastrowid
        conn.commit()
    db.pdf_path(doc_id, "doc.md").write_text("Descale with citric acid.\n" * 200)
    good = stub_embeddings.embed_passages
    monkeypatch.setattr("app.embeddings.embed_passages_titled", lambda texts, title: good(texts)[:1])
    ingest.ingest_document(doc_id)
    assert conn.execute("SELECT status FROM documents").fetchone()["status"] == "error"
    assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
