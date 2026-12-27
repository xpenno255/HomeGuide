"""The first page of a PDF as a small picture, for the library page.

Each picture is drawn once, in a process of its own, and kept in the data folder:
PyMuPDF must not be used from two threads at once, and a document may be indexing
in another thread while the page asks for its covers.
"""

import logging
import subprocess
import sys
import threading
from pathlib import Path

from . import db

log = logging.getLogger("homeguide")

WIDTH = 480
DRAW = """
import sys, pymupdf
page = pymupdf.open(sys.argv[1])[0]
scale = int(sys.argv[3]) / page.rect.width
page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).save(sys.argv[2], jpg_quality=85)
"""
_one = threading.Lock()  # a library opened for the first time asks for all of them together


def path(doc_id: int) -> Path:
    return db.PDF_DIR.parent / "covers" / f"{doc_id}.jpg"


def get(doc_id: int, pdf: Path) -> Path | None:
    """The cover of a document, drawn now if there is none yet. None if it cannot be drawn."""
    cover = path(doc_id)
    if cover.exists():
        return cover
    if pdf.suffix.lower() != ".pdf" or not pdf.exists():
        return None
    with _one:
        if cover.exists():
            return cover
        cover.parent.mkdir(parents=True, exist_ok=True)
        part = cover.with_suffix(".part.jpg")
        try:
            subprocess.run([sys.executable, "-I", "-c", DRAW, str(pdf), str(part), str(WIDTH)],
                           check=True, capture_output=True, timeout=30)
            part.replace(cover)
        except (subprocess.SubprocessError, OSError) as exc:
            log.warning("No cover for document %s: %s", doc_id, exc)
            part.unlink(missing_ok=True)
            return None
    return cover


def remove(doc_id: int) -> None:
    path(doc_id).unlink(missing_ok=True)

