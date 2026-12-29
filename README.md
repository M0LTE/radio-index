# Radio publication full-text index

Local page-level full-text search for a folder of amateur-radio publication PDFs
(RadCom, RadCom Plus, RadCom Basics, Scatterpoint, and anything else you map in
`collections.json`).

- Uses Python + PyMuPDF for native PDF text extraction.
- Stores text in a single SQLite database with an FTS5 (BM25) index.
- Uses MinerU (optional, GPU recommended) for OCR of image-only/low-text pages.
- **Does not download PDFs or reconstruct them.** It only indexes PDFs that are
  already present in your collection folders.
- The repository contains only tooling — no PDFs, extracted text, credentials,
  or index database.

## Layout

The tooling and index normally live in a folder alongside the PDF collections:

```
Publications/
  RSGB RadCom (1968-)/
    RSGB RadCom 2026 12.pdf
    ...
  RSGB RadCom Plus/
  RSGB RadCom Basics/
  Scatterpoint/
  _radio-index/
    index.sqlite          # local index (NOT committed to git)
    update_index.py       # one-shot incremental update
    ocr_pages.py          # incremental OCR / tier-upgrade campaign
    search.py             # query CLI
    common.py
    collections.json      # optional mapping (defaults built in)
    README.md
```

Default paths: `--root` is the parent directory of the folder containing the
script, and `--db` is `index.sqlite` next to the script. Both can be overridden.

## Setup

Python 3.11+ with SQLite FTS5 (standard in Python's bundled SQLite).

```bash
python3 -m venv ~/.venvs/radio-index
. ~/.venvs/radio-index/bin/activate
pip install -r requirements.txt
```

Optional OCR support (only needed for OCR / re-OCR):

```bash
# Install a CUDA-enabled PyTorch build appropriate for your GPU/driver first
# (for example from https://pytorch.org/get-started/locally/), then:
pip install "mineru[torch]"
mineru-kit models download --tier basic --small-backend torch
# Standard tier (higher quality, slower; uses llama.cpp/Vulkan or vLLM):
mineru-kit models download --tier standard --small-backend torch --vlm-engine llama-cpp
mineru-kit hardware info
```

If `mineru-kit hardware info` reports `Cannot find the packaged ggml device
registry library`, check the `mineru_llama_cpp/lib/` directory in the venv. If
it contains `libggml.so.1` but not `libggml.so`, creating a local symlink
`libggml.so -> libggml.so.1` inside the venv fixes the probe.

`collections.json` is optional; the defaults are:

```json
{
  "RSGB RadCom": "RSGB RadCom (1968-)",
  "RSGB RadCom Plus": "RSGB RadCom Plus",
  "RSGB RadCom Basics": "RSGB RadCom Basics",
  "Scatterpoint": "Scatterpoint"
}
```

Add or remap collections in `collections.json` next to `index.sqlite`. Only
direct PDF files in each mapped folder are scanned (subfolders such as `old` or
`Digest` are ignored).

## Fetching new RadCom issues with radcom-getter

This repository only indexes PDFs already in the collection folders. To fetch
new RSGB RadCom editions, use the companion
[`radcom-getter`](https://github.com/M0LTE/radcom-getter) tool. It downloads the
current editions and names them in the archive convention
`RSGB RadCom YYYY MM.pdf`, which `update_index.py` understands directly.

`radcom-getter` targets .NET 9 (`radcom-getter.csproj`). Install a matching .NET
SDK, or with a newer SDK (tested with .NET 10) clone it and change
`<TargetFramework>net9.0</TargetFramework>` to `net10.0` in
`radcom-getter.csproj`.

Point `--output-dir` at the mounted RadCom folder (or a local staging folder).
The tool checks for existing output files and skips them, so it only downloads
missing editions. Omit `--issues` to choose interactively from pending editions,
or pass the edition names explicitly:

```bash
git clone https://github.com/M0LTE/radcom-getter.git
cd radcom-getter
# If using a newer .NET SDK: change net9.0 to net10.0 in radcom-getter.csproj first.

RADCOM_DIR="/path/to/Publications/RSGB RadCom (1968-)"
dotnet run -c Release -- \
  --publication "RSGB RadCom" \
  --output-dir "$RADCOM_DIR" \
  --issues "Dec 2026,Jan 2027"
```

Notes:

- `--issues` takes edition names as displayed by the tool (e.g. `Jan 2027`).
  Omit it to get an interactive multi-select list of editions not yet present in
  `--output-dir`.
- To stage downloads separately, point `--output-dir` at a local folder such as
  `/tmp/radcom-staging`, then move the new `RSGB RadCom YYYY MM.pdf` files into
  the archive folder before indexing.
- `radcom-getter` also supports `--publication "RSGB RadCom Plus"` and
  `"RSGB RadCom Basics"`.
- After fetching, run the one-shot index update below so the new issues are
  searchable and any newly flagged pages are OCR'd.

## Updating the index (one-shot)

Put new issue PDFs into their collection folders (for RadCom, see the
`radcom-getter` section above), make sure the share is mounted/accessible as a
local directory, then run:

```bash
cd /path/to/Publications
/path/to/venv/bin/python _radio-index/update_index.py
```

This is incremental and safe to run repeatedly. It:

1. Scans the mapped collection folders for new or changed PDFs.
2. Skips unchanged files using size + mtime (and verifies SHA-256 when needed).
3. Extracts native page text for new/changed PDFs and updates FTS5 in one
   transaction per PDF.
4. OCRs newly flagged image-only/low-text pages with `--ocr-tier basic` by
   default, if `mineru-kit` is available. If it isn't found, the native update
   still succeeds and the pages remain flagged for a later OCR run.

Useful options:

```bash
update_index.py --ocr-tier none       # native text only; leave OCR pending
update_index.py --ocr-tier standard   # use standard tier for newly flagged pages
update_index.py --reindex             # re-extract all PDFs regardless of size/mtime
update_index.py --prune-missing       # remove index docs whose PDF no longer exists
update_index.py --db /path/index.sqlite --root /path/Publications
```

If `mineru-kit` isn't on `PATH`, pass `--mineru-kit /path/to/mineru-kit`.

## Searching

```bash
python search.py "AX.25"
python search.py "phase noise" --collection "RSGB RadCom" --year 2020
python search.py "G8CUB/P" --limit 0 --sort relevance
python search.py --page 350 11        # print full text of doc_id 350, page 11
```

Defaults: newest issue first, 25 results, punctuation in terms handled
automatically (e.g. `AX.25`, `G8CUB/P`). Use `--sort relevance`, `--sort oldest`,
`--limit 0` for all matches, `--json` for machine-readable output, or
`--db /path/index.sqlite` to query another index.

## Detailed OCR campaign (upgrading basic → standard)

The initial bulk OCR uses MinerU's **basic** tier (fast, roughly 1–2 s/page on a
12 GB RTX 3060 with 4 parallel workers). Every OCR page records its tier in
`pages.ocr_tier`; existing OCR pages are marked `basic`.

To progressively replace basic OCR with the higher-quality **standard** tier:

```bash
# Check how many pages are left to upgrade
python ocr_pages.py --tier standard --upgrade --dry-run

# Process a limited chunk (resumable; run repeatedly / via cron or manually)
python ocr_pages.py --tier standard --upgrade \
  --workers 2 --batch-size 5 --limit-pages 500
```

- Only pages with `source='ocr'` and `ocr_tier != 'standard'` are selected, and
  each page is updated atomically, so the campaign can be interrupted and
  resumed over days.
- Drop `--limit-pages` (or set 0) to run the whole remaining campaign.
- Standard tier is much slower than basic (roughly 5–20+ s/page on dense pages);
  run within whatever thermal/power budget is convenient.
- Add `--collection "RSGB RadCom"` to restrict the campaign.
- `--tmp-dir /path/to/tmp` can be used to choose where temporary single-page
  PDFs are staged (defaults to the system temp directory).

OCR of newly flagged pages can also be invoked directly, without touching the
rest of the index:

```bash
python ocr_pages.py --tier basic --workers 4 --batch-size 25
# or a limited number:
python ocr_pages.py --tier basic --limit-pages 1000
```

OCR text is written back to `pages`, which fires the FTS triggers and makes it
searchable immediately.

## Database schema

- `documents`: one row per PDF (collection, filename, issue, year, month, page
  counts, SHA-256, size, mtime_ns, status, indexed_at/updated_at).
- `pages`: one row per PDF page (`doc_id`, `page_number`, `text`, `char_count`,
  `nonws_count`, `needs_ocr`, `source` = `native`/`ocr`, `ocr_tier`, `ocr_at`).
- `pages_fts`: FTS5 virtual table over `pages.text` with triggers keeping it in
  sync; tokenizer `porter unicode61`.

The index database contains extracted publication text. Keep it local/private
and do not commit it to git (`.gitignore` excludes `*.sqlite*`).
