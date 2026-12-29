#!/usr/bin/env python3
"""Query the radio-publication SQLite FTS5 index."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent / "index.sqlite"


def open_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_fts_query(query: str) -> str:
    """Fallback for plain queries containing punctuation such as AX.25 or G8CUB/P."""
    tokens = query.split()
    out: list[str] = []
    for tok in tokens:
        if tok.upper() in {"AND", "OR", "NOT", "NEAR"}:
            out.append(tok)
        elif len(tok) >= 2 and tok.startswith('"') and (tok.endswith('"') or tok.endswith('"*')):
            out.append(tok)
        elif re.search(r"[^A-Za-z0-9_*]", tok):
            out.append('"' + tok.replace('"', '""') + '"')
        else:
            out.append(tok)
    return " ".join(out)


def _run_search(
    conn: sqlite3.Connection,
    match: str,
    collection: str | None,
    year: int | None,
    limit: int,
    sort: str,
) -> tuple[list[sqlite3.Row], int]:
    clauses = ["pages_fts MATCH ?", "d.status = 'indexed'"]
    params: list[object] = [match]
    if collection:
        clauses.append("d.collection = ?")
        params.append(collection)
    if year is not None:
        clauses.append("d.year = ?")
        params.append(year)
    if sort == "relevance":
        order = "bm25(pages_fts), COALESCE(d.year,0) DESC, COALESCE(d.month,0) DESC, d.filename DESC, p.page_number"
    elif sort == "oldest":
        order = "COALESCE(d.year,0), COALESCE(d.month,0), d.filename, p.page_number"
    else:
        order = "COALESCE(d.year,0) DESC, COALESCE(d.month,0) DESC, d.filename DESC, p.page_number"
    where = " AND ".join(clauses)
    total = conn.execute(
        f"""SELECT COUNT(*) FROM pages_fts
            JOIN pages p ON p.id = pages_fts.rowid
            JOIN documents d ON d.id = p.doc_id
            WHERE {where}""",
        params,
    ).fetchone()[0]
    sql_limit = -1 if limit <= 0 else limit
    sql = f"""
      SELECT p.id AS page_id, d.id AS doc_id, d.collection, d.filename, d.issue,
             d.year, d.month, p.page_number, p.source, p.ocr_tier,
             snippet(pages_fts, 0, '[[', ']]', ' ... ', 32) AS snippet,
             bm25(pages_fts) AS score
      FROM pages_fts
      JOIN pages p ON p.id = pages_fts.rowid
      JOIN documents d ON d.id = p.doc_id
      WHERE {where}
      ORDER BY {order}
      LIMIT ?
    """
    rows = conn.execute(sql, [*params, sql_limit]).fetchall()
    return rows, total


def search(
    db: Path,
    query: str,
    collection: str | None,
    year: int | None,
    limit: int,
    sort: str = "newest",
) -> tuple[list[sqlite3.Row], int]:
    conn = open_db(db)
    try:
        try:
            return _run_search(conn, query, collection, year, limit, sort)
        except sqlite3.OperationalError:
            safe = _safe_fts_query(query)
            if safe == query:
                raise
            return _run_search(conn, safe, collection, year, limit, sort)
    finally:
        conn.close()


def show_page(db: Path, doc_id: int, page_number: int) -> int:
    conn = open_db(db)
    row = conn.execute(
        """SELECT d.collection, d.filename, d.issue, p.page_number, p.text, p.source,
                  p.ocr_tier, p.needs_ocr
           FROM pages p JOIN documents d ON d.id = p.doc_id
           WHERE p.doc_id = ? AND p.page_number = ?""",
        (doc_id, page_number),
    ).fetchone()
    conn.close()
    if row is None:
        print("Page not found", file=sys.stderr)
        return 1
    tier = f"/{row['ocr_tier']}" if row["ocr_tier"] else ""
    print(f"{row['collection']} / {row['filename']} — page {row['page_number']} [{row['source']}{tier}]")
    print()
    print(row["text"])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("query", nargs="?", help="FTS5 query, e.g. 'noise figure', '\"phase noise\"'")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite index path")
    ap.add_argument("--collection", help="Limit to a collection, e.g. 'RSGB RadCom'")
    ap.add_argument("--year", type=int, help="Limit to a year")
    ap.add_argument("--limit", type=int, default=25, help="Max results; default 25, use 0 for all")
    ap.add_argument("--sort", choices=["newest", "oldest", "relevance"], default="newest",
                    help="Sort order; default newest issue first")
    ap.add_argument("--json", action="store_true", help="Output JSON")
    ap.add_argument("--page", nargs=2, type=int, metavar=("DOC_ID", "PAGE"), help="Show full text of a page")
    args = ap.parse_args()
    db = args.db.expanduser().resolve()
    if not db.is_file():
        print(f"Index database not found: {db}", file=sys.stderr)
        return 2
    if args.page:
        return show_page(db, *args.page)
    if not args.query:
        ap.error("query is required unless --page is used")
    try:
        rows, total = search(db, args.query, args.collection, args.year, args.limit, args.sort)
    except sqlite3.OperationalError as e:
        print(f"Search error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"total": total, "sort": args.sort, "results": [dict(r) for r in rows]}, indent=2, ensure_ascii=False))
    else:
        if not rows:
            print("No matches.")
            return 0
        print(f"Showing {len(rows)} of {total} matching pages (sorted {args.sort}).")
        for i, r in enumerate(rows, 1):
            issue = f" issue {r['issue']}" if r["issue"] else ""
            ocr = f", OCR {r['ocr_tier']}" if r["ocr_tier"] else ""
            print(f"{i:2d}. [{r['collection']}] {r['filename']}{issue} — page {r['page_number']} (doc {r['doc_id']}, score {r['score']:.2f}{ocr})")
            snippet = " ".join((r["snippet"] or "").split())
            print(f"    {snippet}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
