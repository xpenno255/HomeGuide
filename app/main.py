"""HomeGuide — a local document library your Home Assistant voice agent can query.

Endpoints:
  GET  /                       web UI
  GET  /query?q=...            search (used by the HA agent; also accepts POST JSON)
  POST /api/upload             add a document (multipart: file, title, category)
  GET  /api/documents          list documents
  DELETE /api/documents/{id}   remove a document
  GET  /api/documents/{id}/file  original PDF
  GET  /api/documents/{id}/cover its first page as a picture
  GET  /recipes                favourite recipes page
  GET  /api/recipes?q=...      list or search recipes; POST adds one by hand
  GET  /api/recipes/find?q=... the recipe that was asked for by name (used by voice)
  POST /api/recipes/link       save the recipe of a web page; for a YouTube video, read it without saving it
  POST /api/recipes/paste      read a recipe out of pasted text, without saving it
  GET  /api/recipes/{id}?servings=N   one recipe in metric measures, its amounts changed for N; PUT, DELETE
                               as_written=true gives the website's own measures
  POST /api/recipes/{id}/links        this recipe uses another one; DELETE takes that away
  POST /api/recipes/{id}/look         look on its website for notes and for recipes it links to
  GET  /health                 liveness + index stats
"""

import logging
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool

from . import catalog, covers, db, embeddings, ingest, llm, procedure, recipe_page, recipes, search

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("homeguide")

STATIC_DIR = Path(__file__).parent / "static"
ALLOWED_SUFFIXES = {".pdf", ".txt", ".md"}
DEFAULT_K = 5
MAX_K = 10


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = db.connect()
    # Anything mid-ingest when the container stopped is stale
    with db.lock:
        conn.execute(
            "UPDATE documents SET status = 'error', error = 'Interrupted during indexing — reindex or re-upload' "
            "WHERE status = 'processing'"
        )
        conn.commit()
    # Warm the embedding model off the request path
    threading.Thread(target=embeddings.get_model, daemon=True).start()
    yield


app = FastAPI(title="HomeGuide", docs_url="/api/docs", lifespan=lifespan)

# Browsers must ask whether a page or its styles changed, or an update shows new pages in old styles.
FRESH = {"Cache-Control": "no-cache"}


class Assets(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers.update(FRESH)
        return response


app.mount("/assets", Assets(directory=STATIC_DIR / "assets"))


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html", headers=FRESH)


@app.get("/health")
def health():
    conn = db.connect()
    docs = conn.execute("SELECT COUNT(*) AS n FROM documents WHERE status = 'ready'").fetchone()["n"]
    chunks = conn.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()["n"]
    return {
        "status": "ok",
        "documents": docs,
        "chunks": chunks,
        "semantic_search": embeddings.available(),
        "llm": llm.enabled(),
    }


def _run_query(q: str, k: int, category: str | None, appliance_id: str | None = None):
    q = (q or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="Missing query")
    try:
        k = max(1, min(int(k), MAX_K))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="'k' must be an integer")
    appliance = None
    if appliance_id is not None:
        appliance, failure = catalog.scope_for(appliance_id, q)
        if failure:
            return failure
    reviewed = procedure.resolve(q, appliance, category)
    if reviewed:
        return reviewed
    results = search.hybrid_search(q, k=k, category=category,
                                   doc_ids=set(appliance['document_ids']) if appliance else None)
    if not results:
        return {
            "status": "no_match",
            "results": [],
            "retryable": False,
            "note": (
                "No matching content found for this query in the household document library. "
                "This search did not find an answer; it does not prove the information "
                "is absent from every document."
            ),
        }
    return {"status": "matched", "results": results,
            **({'appliance': {k: appliance[k] for k in ['id', 'name', 'manufacturer', 'model', 'region']}} if appliance else {})}


@app.get("/query")
def query_get(q: str = "", k: int = DEFAULT_K, category: str | None = None,
              appliance_id: str | None = None):
    return _run_query(q, k, category, appliance_id)


@app.post("/query")
async def query_post(payload: dict):
    return _run_query(
        payload.get("query") or payload.get("q") or "",
        payload.get("k") or DEFAULT_K,
        payload.get("category"),
        payload.get("appliance_id"),
    )


@app.post("/api/resolve")
def resolve_procedure(payload: dict):
    """Read-only reviewed answers for Assist; never performs an LLM call."""
    question = str(payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Missing question")
    return procedure.resolve(question) or {"status": "not_applicable"}


@app.post("/api/ask")
def ask(payload: dict):
    """UI-only: full RAG round-trip through the local LLM, mirroring what the
    Home Assistant agent does with the /query results."""
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Missing question")

    reviewed = _run_query(question, DEFAULT_K, None, payload.get("appliance_id"))
    if "answer" in reviewed:
        return reviewed
    if not llm.enabled():
        raise HTTPException(status_code=503, detail="No LLM configured (set LLM_BASE_URL)")
    results = reviewed["results"]
    if not results:
        return {
            "answer": "The document library doesn't contain anything about that.",
            "results": [],
        }
    try:
        answer = llm.ask(question, results)
        if not answer or not answer.strip():
            answer = "The document lookup returned no spoken answer. Please consult the referenced manual pages."
    except Exception as exc:
        log.exception("LLM request failed")
        raise HTTPException(status_code=502, detail=f"LLM request failed: {exc}")
    return {"answer": answer, "results": results}


@app.post("/api/upload")
async def upload(
    background: BackgroundTasks,
    file: UploadFile,
    title: str = Form(""),
    category: str = Form("manual"),
    appliance_id: str = Form(""),
    verified: bool = Form(False),
):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"Unsupported file type '{suffix}'. Use PDF, TXT, or MD.")
    title = title.strip() or Path(file.filename).stem.replace("_", " ").replace("-", " ").strip()
    category = category.strip().lower() or "manual"

    conn = db.connect()
    if appliance_id and not conn.execute('SELECT 1 FROM appliances WHERE id=?', (appliance_id,)).fetchone():
        raise HTTPException(status_code=400, detail='Select an existing appliance before uploading.')
    with db.lock:
        cur = conn.execute(
            "INSERT INTO documents (title, category, filename) VALUES (?, ?, ?)",
            (title, category, file.filename),
        )
        conn.commit()
    doc_id = cur.lastrowid
    if appliance_id:
        catalog.link_document(doc_id, appliance_id, verified)

    dest = db.pdf_path(doc_id, file.filename)
    with dest.open("wb") as out:
        shutil.copyfileobj(file.file, out)

    background.add_task(ingest.ingest_document, doc_id)
    return {"id": doc_id, "title": title, "status": "processing"}


@app.get("/api/documents")
def list_documents():
    conn = db.connect()
    rows = conn.execute(
        "SELECT id, title, category, filename, pages, chunk_count, status, error, created_at, active "
        "FROM documents ORDER BY created_at DESC, id DESC"
    ).fetchall()
    return {'documents': [dict(r) | {'appliances': [dict(a) for a in conn.execute(
        'SELECT appliance_id,verified FROM document_appliances WHERE doc_id=? ORDER BY appliance_id', (r['id'],))]} for r in rows]}


class ApplianceInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: str = 'other'
    manufacturer: str = Field(default='', max_length=100)
    model: str = Field(default='', max_length=100)
    region: str = Field(default='', max_length=100)
    aliases: list[str] = Field(default_factory=list, max_length=20)


class DocumentLink(BaseModel):
    appliance_id: str
    verified: StrictBool


class DocumentAvailability(BaseModel):
    active: StrictBool


@app.get('/api/catalog')
def get_catalog():
    return catalog.get_catalog()


@app.get('/api/appliances')
def get_appliances():
    return {'appliances': catalog.list_appliances(), 'kinds': catalog.KINDS}


@app.post('/api/appliances')
def create_appliance(payload: ApplianceInput):
    try:
        return catalog.save_appliance(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put('/api/appliances/{appliance_id}')
def update_appliance(appliance_id: str, payload: ApplianceInput):
    try:
        return catalog.save_appliance(payload.model_dump(), appliance_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail='Appliance not found') from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post('/api/documents/{doc_id}/appliances')
def associate_document(doc_id: int, payload: DocumentLink):
    try:
        catalog.link_document(doc_id, payload.appliance_id, payload.verified)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {'document_id': doc_id, **payload.model_dump()}


@app.patch('/api/documents/{doc_id}')
def set_document_availability(doc_id: int, payload: DocumentAvailability):
    conn = db.connect()
    with db.lock:
        cur = conn.execute('UPDATE documents SET active=? WHERE id=?', (int(payload.active), doc_id))
        conn.commit()
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail='Document not found')
    search.invalidate_cache()
    return {'id': doc_id, 'active': payload.active}


@app.post("/api/reindex")
def reindex_all(background: BackgroundTasks):
    """Rebuild every document from its stored file.

    Sequential in one background task: reindexing is CPU-bound embedding work,
    and running documents in parallel would just thrash the cores while search
    serves half-rebuilt results for longer. Documents whose original file is
    missing are skipped and reported rather than failing the whole run.
    """
    conn = db.connect()
    rows = conn.execute("SELECT id, filename FROM documents ORDER BY id").fetchall()
    todo = [r["id"] for r in rows if db.pdf_path(r["id"], r["filename"]).exists()]
    skipped = [r["id"] for r in rows if r["id"] not in todo]

    def run(ids: list[int]) -> None:
        for doc_id in ids:
            ingest.reindex_document(doc_id)

    background.add_task(run, todo)
    return {"queued": todo, "skipped_missing_file": skipped}


@app.post("/api/documents/{doc_id}/reindex")
def reindex_document(doc_id: int, background: BackgroundTasks):
    conn = db.connect()
    row = conn.execute("SELECT filename FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")
    if not db.pdf_path(doc_id, row["filename"]).exists():
        raise HTTPException(status_code=409, detail="Original file missing — delete and re-upload")
    background.add_task(ingest.reindex_document, doc_id)
    return {"id": doc_id, "status": "processing"}


@app.delete("/api/documents/{doc_id}")
def delete_document(doc_id: int):
    if not ingest.delete_document(doc_id):
        raise HTTPException(status_code=404, detail="Document not found")
    return JSONResponse({"deleted": doc_id})


@app.get("/api/documents/{doc_id}/file")
def get_file(doc_id: int):
    conn = db.connect()
    row = conn.execute("SELECT filename FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")
    path = db.pdf_path(doc_id, row["filename"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="File missing on disk")
    return FileResponse(path, filename=row["filename"], content_disposition_type="inline")


@app.get("/api/documents/{doc_id}/cover")
def get_cover(doc_id: int):
    cover = covers.path(doc_id)
    if not cover.exists():
        # The page asks for every cover at once, and the shared connection cannot run one query in two threads
        conn = db.connect()
        with db.lock:
            row = conn.execute("SELECT filename FROM documents WHERE id = ?", (doc_id,)).fetchone()
        cover = row and covers.get(doc_id, db.pdf_path(doc_id, row["filename"]))
    if not cover:
        raise HTTPException(status_code=404, detail="No cover for this document")
    # A document's file never changes and its id is never used again
    return FileResponse(cover, headers={"Cache-Control": "max-age=604800"})


# ---- recipes ----

class RecipeLine(BaseModel):
    group: str = Field(default="", max_length=200)
    text: str = Field(max_length=5000)


class RecipePage(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    phrase: str = Field(default="", max_length=5000)
    title: str = Field(default="", max_length=200)


class RecipeInput(BaseModel):
    title: str = Field(max_length=200)
    source_url: str = Field(default="", max_length=2000)
    source_name: str = Field(default="", max_length=200)
    image_url: str = Field(default="", max_length=2000)
    servings: float | None = Field(default=None, gt=0, le=500)
    servings_text: str = Field(default="", max_length=80)
    prep_minutes: int | None = Field(default=None, gt=0, le=20160)
    cook_minutes: int | None = Field(default=None, gt=0, le=20160)
    total_minutes: int | None = Field(default=None, gt=0, le=20160)
    ingredients: list[RecipeLine] = Field(max_length=200)
    steps: list[RecipeLine] = Field(max_length=200)
    notes: str = Field(default="", max_length=10000)
    video_url: str = Field(default="", max_length=2000)
    links: list[RecipePage] | None = Field(default=None, max_length=20)


class RecipeLink(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    again: bool = False


class RecipePart(BaseModel):
    recipe_id: int
    phrase: str = Field(default="", max_length=5000)


class RecipeText(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)


@app.get("/recipes")
def recipes_page():
    return FileResponse(STATIC_DIR / "recipes.html", headers=FRESH)


@app.get("/api/recipes")
def list_recipes(q: str = ""):
    return {"recipes": recipes.search(q)}


@app.get("/api/recipes/find")
def find_recipe(q: str = Query(min_length=1, max_length=200)):
    return recipes.find(q)


@app.post("/api/recipes/link")
def add_recipe_link(payload: RecipeLink):
    try:
        return recipes.add_link(payload.url, payload.again)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/recipes/paste")
def read_recipe_text(payload: RecipeText):
    if not llm.enabled():
        raise HTTPException(status_code=503, detail="Reading pasted text needs the local model (LLM_BASE_URL). Fill in the boxes by hand instead.")
    try:
        recipe = recipe_page.from_text(payload.text)
    except Exception as exc:
        log.exception("The model could not read a pasted recipe")
        raise HTTPException(status_code=502, detail="The local model did not answer. Fill in the boxes by hand, or try again.") from exc
    if recipe is None:
        raise HTTPException(status_code=422, detail="No ingredients and steps were found in that text.")
    return recipe


@app.post("/api/recipes")
def create_recipe(payload: RecipeInput):
    try:
        return recipes.save(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/recipes/{recipe_id}")
def get_recipe(recipe_id: int, servings: float | None = Query(default=None, gt=0, le=500), as_written: bool = False):
    try:
        recipe = recipes.get(recipe_id, servings, as_written)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if recipe is None:
        raise HTTPException(status_code=404, detail="Recipe not found")
    return recipe


@app.put("/api/recipes/{recipe_id}")
def update_recipe(recipe_id: int, payload: RecipeInput):
    """Saving a recipe by hand is what checks it, so the mark for that goes."""
    try:
        return recipes.save(payload.model_dump(), recipe_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Recipe not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/recipes/{recipe_id}")
def delete_recipe(recipe_id: int):
    if not recipes.delete(recipe_id):
        raise HTTPException(status_code=404, detail="Recipe not found")
    return {"deleted": recipe_id}


def _links(change, *args):
    try:
        return change(*args)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Recipe not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/recipes/{recipe_id}/links")
def link_recipes(recipe_id: int, payload: RecipePart):
    return _links(recipes.join, recipe_id, payload.recipe_id, payload.phrase)


@app.delete("/api/recipes/{recipe_id}/links")
def unlink_recipes(recipe_id: int, other: int | None = None, url: str = ""):
    return _links(recipes.part, recipe_id, other, url)


@app.post("/api/recipes/{recipe_id}/look")
def look_at_the_website(recipe_id: int):
    return _links(recipes.look_again, recipe_id)
