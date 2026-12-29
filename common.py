"""Shared helpers for the radio-publication SQLite/FTS5 index."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Iterable

OCR_MIN_NONWS = 50

DEFAULT_COLLECTIONS = {
    "RSGB RadCom": "RSGB RadCom (1968-)",
    "RSGB RadCom Plus": "RSGB RadCom Plus",
    "RSGB RadCom Basics": "RSGB RadCom Basics",
    "Scatterpoint": "Scatterpoint",
}

BASE_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-200000;

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection TEXT NOT NULL,
    filename TEXT NOT NULL,
    issue TEXT,
    year INTEGER,
    month INTEGER,
    pages INTEGER,
    text_pages INTEGER,
    needs_ocr_pages INTEGER,
    sha256 TEXT,
    size INTEGER,
    mtime_ns INTEGER,
    status TEXT NOT NULL,
    error TEXT,
    indexed_at TEXT,
    updated_at TEXT,
    UNIQUE(collection, filename)
);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES documents(id),
    page_number INTEGER NOT NULL,
    text TEXT NOT NULL,
    char_count INTEGER NOT NULL,
    nonws_count INTEGER NOT NULL,
    needs_ocr INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'native',
    ocr_tier TEXT,
    ocr_at TEXT,
    UNIQUE(doc_id, page_number)
);

CREATE INDEX IF NOT EXISTS idx_pages_doc_page ON pages(doc_id, page_number);
CREATE INDEX IF NOT EXISTS idx_pages_needs_ocr ON pages(needs_ocr);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    text,
    content='pages',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE OF text ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO pages_fts(rowid, text) VALUES (new.id, new.text);
END;
"""


def repo_dir(script_file: str) -> Path:
    return Path(script_file).resolve().parent


def default_db(script_file: str) -> Path:
    return repo_dir(script_file) / "index.sqlite"


def default_root(script_file: str) -> Path:
    """Assume the index directory sits inside the publications directory."""
    return repo_dir(script_file).parent


def load_collections(index_dir: Path) -> dict[str, str]:
    cfg = index_dir / "collections.json"
    if cfg.is_file():
        data = json.loads(cfg.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            raise ValueError(f"Invalid collections file: {cfg}")
        return data
    return dict(DEFAULT_COLLECTIONS)


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(BASE_SCHEMA)
    migrate_schema(conn)
    conn.commit()
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def migrate_schema(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the original index build."""
    doc_cols = _table_columns(conn, "documents")
    for col, typ in (("size", "INTEGER"), ("mtime_ns", "INTEGER"), ("updated_at", "TEXT")):
        if col not in doc_cols:
            conn.execute(f"ALTER TABLE documents ADD COLUMN {col} {typ}")
    page_cols = _table_columns(conn, "pages")
    for col, typ in (("ocr_tier", "TEXT"), ("ocr_at", "TEXT")):
        if col not in page_cols:
            conn.execute(f"ALTER TABLE pages ADD COLUMN {col} {typ}")
    # Existing OCR text predates tier tracking and was produced with the basic tier.
    conn.execute("UPDATE pages SET ocr_tier='basic' WHERE source='ocr' AND ocr_tier IS NULL")


def parse_meta(collection: str, filename: str) -> tuple[str | None, int | None, int | None]:
    stem = filename[:-4] if filename.lower().endswith(".pdf") else filename
    if collection == "RSGB RadCom":
        m = re.match(r"^RSGB RadCom (\d{4}) (\d{2})$", stem)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            return f"{y:04d}-{mo:02d}", y, mo
    elif collection == "Scatterpoint":
        m = re.match(r"^SP (\d{2})(\d{2})", stem)
        if m:
            y, mo = 2000 + int(m.group(1)), int(m.group(2))
            return f"SP {y:04d}-{mo:02d}", y, mo
        m = re.search(r"(\d{4})", stem)
        return stem, (int(m.group(1)) if m else None), None
    elif collection in ("RSGB RadCom Plus", "RSGB RadCom Basics"):
        m = re.match(r"^RSGB RadCom (?:Plus|Basics) (\d{4}) (\d{2})", stem)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            return f"{y:04d}-{mo:02d}", y, mo
        m = re.search(r"(\d{4})", stem)
        return stem, (int(m.group(1)) if m else None), None
    return stem, None, None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def list_pdfs(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")


def nonws_len(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def normalize_text(text: str) -> str:
    return (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()


def collection_files(root: Path, collections: dict[str, str]) -> Iterable[tuple[str, Path]]:
    for collection, rel in collections.items():
        folder = root / rel
        for pdf in list_pdfs(folder):
            yield collection, pdf
