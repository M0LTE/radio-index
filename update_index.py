#!/usr/bin/env python3
"""One-shot incremental update of the radio-publication full-text index.

Scans the publication folders for new/changed PDFs, extracts native page text
into SQLite/FTS5, and optionally runs the OCR pass for newly flagged pages.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pymupdf

from common import (
    OCR_MIN_NONWS,
    collection_files,
    default_db,
    default_root,
    file_sha256,
    list_pdfs,
    load_collections,
    nonws_len,
    normalize_text,
    open_db,
    parse_meta,
)


def extract_native(path: Path) -> list[tuple[int, str, int, int, int]]:
    doc = pymupdf.open(str(path))
    try:
        if doc.needs_pass:
            raise RuntimeError("encrypted PDF")
        rows: list[tuple[int, str, int, int, int]] = []
        for i in range(doc.page_count):
            text = normalize_text(doc[i].get_text("text"))
            nonws = nonws_len(text)
            needs_ocr = 1 if nonws < OCR_MIN_NONWS else 0
            rows.append((i + 1, text, len(text), nonws, needs_ocr))
        return rows
    finally:
        doc.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=default_root(__file__),
                    help="Publications directory containing the collection folders (default: parent of index dir)")
    ap.add_argument("--db", type=Path, default=default_db(__file__),
                    help="SQLite index path (default: index.sqlite next to this script)")
    ap.add_argument("--collections-json", type=Path, default=None,
                    help="Optional JSON mapping collection name -> relative folder name")
    ap.add_argument("--ocr-tier", choices=["none", "basic", "standard"], default="basic",
                    help="OCR tier for pages flagged as image-only/low-text (default: basic; use none to skip)")
    ap.add_argument("--ocr-workers", type=int, default=4)
    ap.add_argument("--ocr-batch-size", type=int, default=25)
    ap.add_argument("--ocr-limit-pages", type=int, default=0, help="0 = all pending pages")
    ap.add_argument("--mineru-kit", default=None, help="Path/name of mineru-kit executable (optional)")
    ap.add_argument("--reindex", action="store_true", help="Re-extract all PDFs even if unchanged")
    ap.add_argument("--prune-missing", action="store_true", help="Remove index entries whose PDF file no longer exists")
    args = ap.parse_args()

    root = args.root.expanduser().resolve()
    db_path = args.db.expanduser().resolve()
    index_dir = db_path.parent
    if not root.is_dir():
        print(f"Root directory not found: {root}", file=sys.stderr)
        return 2
    if args.collections_json:
        import json
        collections = json.loads(args.collections_json.read_text(encoding="utf-8"))
    else:
        collections = load_collections(index_dir)

    conn = open_db(db_path)
    docs = {
        (r["collection"], r["filename"]): r
        for r in conn.execute("SELECT * FROM documents")
    }
    seen: set[tuple[str, str]] = set()
    new_count = updated_count = unchanged_count = error_count = 0
    t0 = time.time()

    for collection, path in collection_files(root, collections):
        filename = path.name
        key = (collection, filename)
        seen.add(key)
        st = path.stat()
        existing = docs.get(key)
        if existing is not None and not args.reindex:
            same_size = existing["size"] == st.st_size
            same_mtime = existing["mtime_ns"] == st.st_mtime_ns
            if same_size and same_mtime and existing["status"] == "indexed":
                unchanged_count += 1
                continue
            if same_size and existing["sha256"]:
                digest = file_sha256(path)
                if digest == existing["sha256"]:
                    conn.execute(
                        "UPDATE documents SET size=?, mtime_ns=?, updated_at=datetime('now') WHERE id=?",
                        (st.st_size, st.st_mtime_ns, existing["id"]),
                    )
                    conn.commit()
                    unchanged_count += 1
                    continue
        try:
            digest = file_sha256(path)
            pages = extract_native(path)
        except Exception as e:
            error_count += 1
            print(f"ERROR {collection}/{filename}: {e}", flush=True)
            if existing is None:
                conn.execute(
                    "INSERT INTO documents(collection, filename, status, error, size, mtime_ns, indexed_at, updated_at) VALUES (?,?,?,?,?,?,datetime('now'),datetime('now'))",
                    (collection, filename, "error", str(e), st.st_size, st.st_mtime_ns),
                )
            else:
                conn.execute(
                    "UPDATE documents SET status='error', error=?, updated_at=datetime('now') WHERE id=?",
                    (str(e), existing["id"]),
                )
            conn.commit()
            continue

        issue, year, month = parse_meta(collection, filename)
        page_count = len(pages)
        text_pages = sum(1 for _, _, _, nw, _ in pages if nw > 0)
        needs = sum(r[4] for r in pages)
        if existing is None:
            cur = conn.execute(
                """INSERT INTO documents(collection, filename, issue, year, month, pages, text_pages,
                       needs_ocr_pages, sha256, size, mtime_ns, status, error, indexed_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,'indexed',NULL,datetime('now'),datetime('now'))""",
                (collection, filename, issue, year, month, page_count, text_pages, needs, digest, st.st_size, st.st_mtime_ns),
            )
            doc_id = cur.lastrowid
            new_count += 1
            tag = "NEW"
        else:
            doc_id = existing["id"]
            conn.execute("DELETE FROM pages WHERE doc_id=?", (doc_id,))
            conn.execute(
                """UPDATE documents SET issue=?, year=?, month=?, pages=?, text_pages=?, needs_ocr_pages=?,
                       sha256=?, size=?, mtime_ns=?, status='indexed', error=NULL, updated_at=datetime('now')
                   WHERE id=?""",
                (issue, year, month, page_count, text_pages, needs, digest, st.st_size, st.st_mtime_ns, doc_id),
            )
            updated_count += 1
            tag = "UPDATED"
        conn.executemany(
            """INSERT INTO pages(doc_id, page_number, text, char_count, nonws_count, needs_ocr, source)
               VALUES (?,?,?,?,?,?,'native')""",
            [(doc_id, pno, text, cc, nw, ocr) for pno, text, cc, nw, ocr in pages],
        )
        conn.commit()
        print(f"{tag} {collection}/{filename}: {page_count}p, text={text_pages}, needs_ocr={needs}", flush=True)

    missing = [key for key in docs if key not in seen and key[0] in collections]
    if args.prune_missing:
        for collection, filename in missing:
            row = docs[(collection, filename)]
            conn.execute("DELETE FROM pages WHERE doc_id=?", (row["id"],))
            conn.execute("DELETE FROM documents WHERE id=?", (row["id"],))
        if missing:
            conn.commit()
            print(f"Pruned {len(missing)} missing document(s).", flush=True)

    pending = conn.execute(
        "SELECT COUNT(*) FROM pages p JOIN documents d ON d.id=p.doc_id WHERE p.needs_ocr=1 AND d.status='indexed'"
    ).fetchone()[0]
    print(
        f"Native update complete in {time.time()-t0:.1f}s: new={new_count} updated={updated_count} "
        f"unchanged={unchanged_count} errors={error_count} missing={len(missing)} pending_ocr={pending}",
        flush=True,
    )

    ocr_rc = 0
    if pending and args.ocr_tier != "none":
        mineru_cmd = args.mineru_kit or "mineru-kit"
        mineru_found = shutil.which(mineru_cmd) or Path(mineru_cmd).is_file()
        if not mineru_found:
            print(
                f"OCR skipped: {mineru_cmd!r} not found. {pending} pages remain flagged for OCR; "
                "run ocr_pages.py later with --mineru-kit /path/to/mineru-kit (or use --ocr-tier none).",
                file=sys.stderr,
            )
        else:
            ocr_script = Path(__file__).resolve().parent / "ocr_pages.py"
            cmd = [
                sys.executable, str(ocr_script),
                "--root", str(root), "--db", str(db_path),
                "--tier", args.ocr_tier,
                "--workers", str(args.ocr_workers),
                "--batch-size", str(args.ocr_batch_size),
                "--mineru-kit", mineru_cmd,
            ]
            if args.ocr_limit_pages:
                cmd += ["--limit-pages", str(args.ocr_limit_pages)]
            try:
                ocr_rc = subprocess.run(cmd).returncode
            except FileNotFoundError as e:
                print(f"OCR skipped: {e}", file=sys.stderr)
    elif pending:
        print(f"{pending} pages remain flagged for OCR (--ocr-tier none).", flush=True)

    try:
        conn.execute("INSERT INTO pages_fts(pages_fts) VALUES('optimize')")
        conn.commit()
    except Exception:
        pass
    conn.close()
    return 0 if error_count == 0 and ocr_rc == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
