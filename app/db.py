"""SQLite storage: documents, chunks, and an FTS5 index over chunk text.

Every thread has its own connection. One shared by all of them mixed up the
answers when the same query ran in two threads at once: rows went missing and
requests failed. WAL mode lets them read while one writes. Writes take `lock`.
"""

import logging
import os
import sqlite3
import threading
from pathlib import Path

log = logging.getLogger("homeguide")

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
PDF_DIR = DATA_DIR / "pdfs"
DB_PATH = DATA_DIR / "homeguide.db"

_local = threading.local()  # .conn, and .path it was opened for
_setup = threading.Lock()
_ready: Path | None = None  # the database whose tables have been created and brought up to date


class _WriteLock:
    """One writer at a time. A write that fails is undone at once: left open, it
    would keep every other thread's connection from writing."""

    def __init__(self):
        self._lock = threading.Lock()

    def __enter__(self):
        self._lock.acquire()

    def __exit__(self, failed, *_):
        try:
            if failed and (conn := getattr(_local, "conn", None)) is not None:
                conn.rollback()
        finally:
            self._lock.release()


lock = _WriteLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    category    TEXT NOT NULL DEFAULT 'manual',
    filename    TEXT NOT NULL,
    pages       INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'processing',
    error       TEXT,
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS chunks (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id    INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page      INTEGER NOT NULL,
    text      TEXT NOT NULL,
    embedding BLOB
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);

-- porter stemming so voice phrasing matches manual phrasing (cook/cooking, descale/descaling).
-- `title` carries the document title into every chunk: the appliance name is
-- usually only in the title ("Ninja Air Fryer User Manual"), never in the body,
-- so without it "air fryer guarantee" cannot be steered to the right manual.
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, title, tokenize='porter unicode61');

CREATE TABLE IF NOT EXISTS appliances (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'other',
    manufacturer TEXT NOT NULL DEFAULT '',
    model        TEXT NOT NULL DEFAULT '',
    region       TEXT NOT NULL DEFAULT '',
    aliases      TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS document_appliances (
    doc_id       INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    appliance_id TEXT NOT NULL REFERENCES appliances(id) ON DELETE CASCADE,
    verified     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (doc_id, appliance_id)
);

-- Recipes are not documents: they are never chunked, so they cannot disturb the
-- tuned manual search. ingredients and steps are JSON lists of {group, text}.
CREATE TABLE IF NOT EXISTS recipes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    source_url    TEXT NOT NULL DEFAULT '',
    source_name   TEXT NOT NULL DEFAULT '',
    image_url     TEXT NOT NULL DEFAULT '',
    servings      REAL,
    servings_text TEXT NOT NULL DEFAULT '',
    prep_minutes  INTEGER,
    cook_minutes  INTEGER,
    total_minutes INTEGER,
    ingredients   TEXT NOT NULL DEFAULT '[]',
    steps         TEXT NOT NULL DEFAULT '[]',
    notes         TEXT NOT NULL DEFAULT '',
    needs_check   INTEGER NOT NULL DEFAULT 0,
    links         TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_recipes_source ON recipes(source_url) WHERE source_url != '';
"""


def _migrate_fts_title(conn: sqlite3.Connection) -> None:
    """Add the `title` column to an index built before it existed.

    Rebuilt from the chunks already in the database, so no PDF is re-parsed and
    keyword search keeps working immediately. Embeddings are not rebuilt here —
    they only pick the title up on reindex.
    """
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(chunks_fts)")}
    if not columns or "title" in columns:
        return
    log.info("Migrating chunks_fts to include document titles...")
    conn.executescript(
        "DROP TABLE chunks_fts;\n"
        "CREATE VIRTUAL TABLE chunks_fts USING fts5(text, title, tokenize='porter unicode61');"
    )
    conn.execute(
        "INSERT INTO chunks_fts (rowid, text, title) "
        "SELECT c.id, c.text, d.title FROM chunks c JOIN documents d ON d.id = c.doc_id"
    )
    conn.commit()
    log.info("Migration complete. Reindex documents to add titles to embeddings too.")


def _prepare(conn: sqlite3.Connection) -> None:
    """Create the tables, or bring those of an older version up to date."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    if 'active' not in {r['name'] for r in conn.execute('PRAGMA table_info(documents)')}:
        conn.execute('ALTER TABLE documents ADD COLUMN active INTEGER NOT NULL DEFAULT 1')
    recipe_columns = {r['name'] for r in conn.execute('PRAGMA table_info(recipes)')}
    if 'links' not in recipe_columns:
        conn.execute("ALTER TABLE recipes ADD COLUMN links TEXT NOT NULL DEFAULT '[]'")
    if 'video_url' not in recipe_columns:
        conn.execute("ALTER TABLE recipes ADD COLUMN video_url TEXT NOT NULL DEFAULT ''")
    conn.commit()
    _migrate_fts_title(conn)


def connect() -> sqlite3.Connection:
    """This thread's connection. Do not hand it to another thread."""
    global _ready
    if getattr(_local, "conn", None) is not None and _local.path == DB_PATH:
        return _local.conn
    with _setup:
        if _ready != DB_PATH:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            PDF_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if _ready != DB_PATH:
            _prepare(conn)
            _ready = DB_PATH
    _local.conn, _local.path = conn, DB_PATH
    return conn


def close() -> None:
    """Close this thread's connection and check the tables again on the next one (used by the tests)."""
    global _ready
    if getattr(_local, "conn", None) is not None:
        _local.conn.close()
        _local.conn = None
    _ready = None


def pdf_path(doc_id: int, filename: str) -> Path:
    suffix = Path(filename).suffix.lower() or ".pdf"
    return PDF_DIR / f"{doc_id}{suffix}"
