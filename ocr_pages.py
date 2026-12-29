#!/usr/bin/env python3
"""Incremental OCR for pages flagged as image-only or low-text.

Normal use: OCR newly flagged pages (needs_ocr=1) into the SQLite FTS5 index.
Upgrade campaign: with `--tier standard --upgrade`, re-OCR pages that were
previously processed with the basic OCR tier. State is recorded per page in
`pages.ocr_tier`, so the campaign can be interrupted/resumed and run in small
incremental chunks over days.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pymupdf

from common import (
    default_db,
    default_root,
    load_collections,
    nonws_len,
    open_db,
)


def strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


def collect_strings(obj, out: list[str]) -> None:
    if isinstance(obj, dict):
        for key in ("content", "text", "latex"):
            val = obj.get(key)
            if isinstance(val, str):
                out.append(val)
            elif isinstance(val, (dict, list)):
                collect_strings(val, out)
        hv = obj.get("html")
        if isinstance(hv, str):
            out.append(strip_html(hv))
        for key, val in obj.items():
            if key in {"content", "text", "latex", "html", "bbox", "image_url", "image_path", "metadata"}:
                continue
            if isinstance(val, (dict, list)):
                collect_strings(val, out)
    elif isinstance(obj, list):
        for item in obj:
            collect_strings(item, out)
    elif isinstance(obj, str):
        out.append(obj)


def extract_middle_json_text(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    parts: list[str] = []
    for page in data.get("pages", []):
        page_parts: list[str] = []
        for block in page.get("blocks", []):
            if not isinstance(block, dict):
                continue
            if block.get("type", "") in {"image", "figure", "chart"}:
                continue
            collect_strings(block.get("content", []), page_parts)
        text = "\n".join(p for p in page_parts if p and p.strip())
        text = re.sub(r"\n{3,}", "\n\n", text.strip())
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip()


def run_mineru_batch(
    mineru_kit: str,
    tier: str,
    batch: list[tuple[Path, int, int]],
    batch_dir: Path,
) -> dict[tuple[int, int], str]:
    outdir = batch_dir / "out"
    outdir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["GGML_VK_SERIALIZE_SUBMISSIONS"] = "1"
    env["GGML_VK_VISIBLE_DEVICES"] = "0"
    cmd = [
        mineru_kit, "parse",
        *[str(p) for p, _, _ in batch],
        "-o", str(outdir),
        "--tier", tier,
        "--format", "middle_json",
        "--ocr-mode", "ocr",
    ]
    logfile = batch_dir / "mineru.log"
    with open(logfile, "ab") as lf:
        r = subprocess.run(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, timeout=7200)
    results: dict[tuple[int, int], str] = {}
    for p, doc_id, page in batch:
        jf = outdir / (p.stem + ".json")
        if jf.is_file() and jf.stat().st_size > 2:
            try:
                results[(doc_id, page)] = extract_middle_json_text(jf)
            except Exception as e:
                print(f"  JSON parse error doc {doc_id} p{page}: {e}", flush=True)
    if len(results) < len(batch):
        missing = [(p, d, pg) for p, d, pg in batch if (d, pg) not in results]
        print(f"  batch rc={r.returncode}, missing={len(missing)}/{len(batch)}; retrying individually", flush=True)
        for p, doc_id, page in missing:
            sub_out = outdir / f"retry_{doc_id}_{page}"
            sub_out.mkdir(exist_ok=True)
            try:
                rr = subprocess.run(
                    [mineru_kit, "parse", str(p), "-o", str(sub_out), "--tier", tier,
                     "--format", "middle_json", "--ocr-mode", "ocr"],
                    env=env, stdout=lf, stderr=subprocess.STDOUT, timeout=1800,
                )
                jf = sub_out / (p.stem + ".json")
                if jf.is_file() and jf.stat().st_size > 2:
                    results[(doc_id, page)] = extract_middle_json_text(jf)
                else:
                    print(f"  retry failed doc {doc_id} p{page} rc={rr.returncode}", flush=True)
            except Exception as e:
                print(f"  retry error doc {doc_id} p{page}: {e}", flush=True)
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=default_root(__file__))
    ap.add_argument("--db", type=Path, default=default_db(__file__))
    ap.add_argument("--tier", default="basic", choices=["basic", "standard"])
    ap.add_argument("--upgrade", action="store_true",
                    help="Re-OCR previously OCR'd pages whose ocr_tier differs from --tier (use with --tier standard)")
    ap.add_argument("--batch-size", type=int, default=25)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit-pages", type=int, default=0, help="0 = all matching pages (incremental chunks if >0)")
    ap.add_argument("--collection", help="Limit to one collection")
    ap.add_argument("--mineru-kit", default="mineru-kit", help="Path/name of mineru-kit executable")
    ap.add_argument("--tmp-dir", type=Path, default=None, help="Directory for temporary single-page PDFs")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.upgrade and args.tier != "standard":
        ap.error("--upgrade is intended for --tier standard (basic is the initial bulk OCR tier)")
    root = args.root.expanduser().resolve()
    db_path = args.db.expanduser().resolve()
    if not root.is_dir():
        print(f"Root directory not found: {root}")
        return 2
    collections = load_collections(db_path.parent)
    mineru_kit = shutil.which(args.mineru_kit) or args.mineru_kit
    if not args.dry_run and not (Path(mineru_kit).is_file() or shutil.which(mineru_kit)):
        print(f"mineru-kit not found: {args.mineru_kit!r}. Install MinerU or pass --mineru-kit /path/to/mineru-kit.")
        return 2

    conn = open_db(db_path)
    if args.upgrade:
        sql = """
          SELECT p.doc_id, p.page_number, p.ocr_tier, d.collection, d.filename
          FROM pages p JOIN documents d ON d.id = p.doc_id
          WHERE p.source = 'ocr' AND COALESCE(p.ocr_tier, 'basic') != ?
            AND d.status = 'indexed'
        """
        params: list[object] = [args.tier]
    else:
        sql = """
          SELECT p.doc_id, p.page_number, p.ocr_tier, d.collection, d.filename
          FROM pages p JOIN documents d ON d.id = p.doc_id
          WHERE p.needs_ocr = 1 AND d.status = 'indexed'
        """
        params = []
    if args.collection:
        sql += " AND d.collection = ?"
        params.append(args.collection)
    sql += " ORDER BY d.collection, d.filename, p.page_number"
    if args.limit_pages:
        sql += " LIMIT ?"
        params.append(args.limit_pages)
    pending = conn.execute(sql, params).fetchall()
    mode = f"upgrade to {args.tier}" if args.upgrade else f"new flagged ({args.tier})"
    print(f"OCR pending [{mode}]: {len(pending)} pages", flush=True)
    if args.dry_run or not pending:
        rows = conn.execute(
            """SELECT d.collection, p.source, COALESCE(p.ocr_tier,'native'), COUNT(*)
               FROM pages p JOIN documents d ON d.id=p.doc_id
               WHERE p.needs_ocr=1 OR p.source='ocr'
               GROUP BY d.collection, p.source, COALESCE(p.ocr_tier,'native')
               ORDER BY d.collection, p.source"""
        ).fetchall()
        for r in rows:
            print(f"  {r[0]}: {r[1]} tier={r[2]} pages={r[3]}")
        conn.close()
        return 0

    by_doc: dict[int, dict] = {}
    for row in pending:
        entry = by_doc.setdefault(int(row["doc_id"]), {
            "collection": row["collection"],
            "filename": row["filename"],
            "pages": [],
        })
        entry["pages"].append(int(row["page_number"]))

    tmp_parent = args.tmp_dir or None
    if tmp_parent:
        tmp_parent.mkdir(parents=True, exist_ok=True)
    work_root = Path(tempfile.mkdtemp(prefix="radcom-ocr-", dir=tmp_parent))
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.workers)
    futures: dict[concurrent.futures.Future, tuple[list[tuple[Path, int, int]], Path]] = {}
    processed = failed = 0
    total_expected = len(pending)
    t_start = time.time()
    batch_counter = 0
    batch_dir = work_root / "b0"
    batch_dir.mkdir()
    batch: list[tuple[Path, int, int]] = []

    def process_done(fut: concurrent.futures.Future) -> None:
        nonlocal processed, failed
        items, bdir = futures.pop(fut)
        t0 = time.time()
        try:
            results = fut.result()
        except Exception as e:
            print(f"  BATCH ERROR: {e}", flush=True)
            results = {}
        ok = 0
        for p, doc_id, page in items:
            text = results.get((doc_id, page))
            if text is None:
                failed += 1
                print(f"  FAILED doc {doc_id} p{page}", flush=True)
            else:
                nonws = nonws_len(text)
                conn.execute(
                    """UPDATE pages SET text=?, char_count=?, nonws_count=?, needs_ocr=0,
                           source='ocr', ocr_tier=?, ocr_at=datetime('now')
                       WHERE doc_id=? AND page_number=?""",
                    (text, len(text), nonws, args.tier, doc_id, page),
                )
                processed += 1
                ok += 1
        conn.commit()
        shutil.rmtree(bdir, ignore_errors=True)
        print(f"Batch {bdir.name}: {ok}/{len(items)} ok in {time.time()-t0:.1f}s; progress {processed}/{total_expected} (failed {failed})", flush=True)

    def submit_batch() -> None:
        nonlocal batch_counter, batch_dir, batch
        if not batch:
            return
        items = batch
        bdir = batch_dir
        fut = executor.submit(run_mineru_batch, mineru_kit, args.tier, items, bdir)
        futures[fut] = (items, bdir)
        batch_counter += 1
        batch_dir = work_root / f"b{batch_counter}"
        batch_dir.mkdir()
        batch = []
        while len(futures) >= args.workers:
            done, _ = concurrent.futures.wait(futures, return_when=concurrent.futures.FIRST_COMPLETED)
            for d in done:
                process_done(d)

    for doc_id, info in by_doc.items():
        collection = info["collection"]
        filename = info["filename"]
        rel = collections.get(collection)
        if not rel:
            failed += len(info["pages"])
            print(f"  UNKNOWN COLLECTION {collection}", flush=True)
            continue
        pdf_path = root / rel / filename
        print(f"Reading {pdf_path.relative_to(root)} ({len(info['pages'])} pages flagged)", flush=True)
        try:
            doc = pymupdf.open(str(pdf_path))
        except Exception as e:
            failed += len(info["pages"])
            print(f"  OPEN ERROR {filename}: {e}", flush=True)
            continue
        for pno in info["pages"]:
            tmp_pdf = batch_dir / f"d{doc_id}_p{pno:04d}.pdf"
            try:
                od = pymupdf.open()
                od.insert_pdf(doc, from_page=pno - 1, to_page=pno - 1)
                od.save(str(tmp_pdf))
                od.close()
                batch.append((tmp_pdf, doc_id, pno))
            except Exception as e:
                failed += 1
                print(f"  RENDER ERROR doc {doc_id} p{pno}: {e}", flush=True)
            if len(batch) >= args.batch_size:
                submit_batch()
        doc.close()

    submit_batch()
    for fut in list(futures):
        process_done(fut)
    executor.shutdown(wait=True)
    try:
        conn.execute("INSERT INTO pages_fts(pages_fts) VALUES('optimize')")
        conn.commit()
    except Exception:
        pass
    if args.upgrade:
        remaining = conn.execute(
            """SELECT COUNT(*) FROM pages p JOIN documents d ON d.id=p.doc_id
               WHERE p.source='ocr' AND COALESCE(p.ocr_tier,'basic') != ? AND d.status='indexed'""",
            (args.tier,),
        ).fetchone()[0]
    else:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM pages p JOIN documents d ON d.id=p.doc_id WHERE p.needs_ocr=1 AND d.status='indexed'"
        ).fetchone()[0]
    print(f"OCR finished: processed={processed} failed={failed} remaining={remaining} elapsed={time.time()-t_start:.0f}s", flush=True)
    conn.close()
    if failed == 0:
        shutil.rmtree(work_root, ignore_errors=True)
    else:
        print(f"Temporary files kept for inspection: {work_root}", flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
