# GT Order Automation — Full Project Context

> Single-file briefing on what this project is, how it works end to end, where everything lives, and how to run, debug and extend it. Written so a new teammate (or an AI assistant) can get productive without reading the whole codebase first.
>
> Snapshot date: 2026-12-04 (last live runs: 2026-12-04; Python extractor hardened that day, see §16). Derived from the code in this folder. The README is the short version of this file; where they differ, this file and the code win. For a plain-language tour of how decisions are made and a "change X → edit Y" table, jump to §18.

---

## 1. What this project is

**Business problem.** Nasher Miles (luggage brand) receives **General Trade (GT)** sales orders as messy evidence: email threads (saved as MHTML/EML/HTML), "GT Order Created" PDFs, Excel sheets, Word docs and images. A person currently reads these, works out the *final* actionable order per GT number, and re-types it into the internal **GT Sales Order Form** (a Google Apps Script web app).

**What the automation does.**

1. Reads everything dropped in `inbox/pending/` — an email is read **together with the Excel/PDF attachments it lists** (§4b).
2. Extracts the order two independent ways:
   - **Python rule-based pipeline (primary)** — deterministic parsers + a reconciliation engine; reads system emails, PO sheets with varied column names, tables over page breaks, one-line sentence orders, and recognises the customer from email text. Its order is the one filled when it is complete and Gemini agrees.
   - **Gemini (secondary)** — an LLM reads the same raw files. By default it runs for every file as an independent **check** (`GT_VERIFY_WITH_GEMINI=1`), and its order is used when Python found nothing usable (typical for plain request emails). If the Gemini call fails, Python's order is used unverified.
3. Maps product wording to **Vinculum SKU codes** with `masterlist_products_skus.xlsx` (§4c) and validates the order. A GT number is **not** required: new orders have none, the form creates it after approval.
4. **Cross-checks** Gemini against Python: if both found an order but disagree, the file is not used and goes to `inbox/failed/gemini_python_clash/` (§8).
5. Writes schema-validated JSON — one file per customer order, with one `GTOrder` group per GT number (or per delivery address for orders without a GT).
6. Opens Chrome (DrissionPage), fills the GT Sales Order Form (party picked by name, SKUs, quantities, discounts, address, contact), and clicks **Submit Order (Preview)**.
7. A **human reviews the preview and presses Confirm or Cancel**. The script **never** clicks "Confirm & Submit".
8. Anything that cannot be done is **logged and the file is filed under `inbox/failed/<reason>/`** with an `.error.txt` explaining what to fix (§4a-ii).

**Key design principle.** The *final system record* beats earlier customer requests, even if the request has a newer timestamp. The newest timestamp alone is never the deciding factor.

---

## 2. Quick start

```powershell
# 1. one-time setup
python -m pip install -r requirements.txt
copy gemini\.env.example gemini\.env      # then put your GEMINI_API_KEY in it
python login.py                            # sign in to Google once; session is saved

# 2. every run
#    drop order files into inbox\pending\
python main.py                             # or just double-click run_gt.bat
```

`run_gt.bat` (project root) is a one-click wrapper: it `cd`s to the project, picks `.venv`/`venv` Python if present (else system Python), installs `requirements.txt` once (marker file `.deps_installed`), runs `main.py` with any arguments you pass, and pauses with a result message (exit 0 = OK, 2 = needs manual review, other = errors → see `output\logs\errors.log`).

Environment used so far: Windows 10, Python 3.14.7, Chrome (driven by DrissionPage).

---

## 3. Command reference

| Command | What it does |
|---|---|
| `python main.py` | Full pipeline: stage inbox → parse → Python extract (primary) → Gemini check/extract (secondary) → SKU check → file inbox → fill form |
| `python main.py --no-fill` | Extract and write JSON only; don't open the browser |
| `python main.py --no-gemini` | Python extractor only (no API call, no check) |
| `python main.py --no-verify` | Fast mode: skip the Gemini check for files whose Python order is complete (same as `GT_VERIFY_WITH_GEMINI=0`); Gemini still runs where Python found nothing usable |
| `python main.py --no-move` | Process files in place; don't shuffle them through `inbox/processing → processed/failed` |
| `python main.py --combine` | Treat **all** pending files as ONE order source (old behaviour). Default is one independent unit per file — see §4a |
| `python main.py --workers N` | Parallel Gemini calls when several files are pending (default 3, or `GT_GEMINI_WORKERS`) |
| `python main.py --fill-review` | Also fill orders flagged for manual review (skipped by default) |
| `python main.py --fail-on-review` | Exit code 2 if any order needs manual review |
| `python main.py --include "C:\path\extra.pdf"` | Add individual files from outside the inbox |
| `python main.py --input DIR` | Process a specific folder (this also disables inbox moving) |
| `python main.py --orders DIR --reports DIR --logs DIR --schema FILE` | Override output locations |
| `python main.py --no-schema` | Skip JSON-schema validation |
| `python main.py --no-ocr` | Force OCR off |
| `python main.py --log-level DEBUG` | Verbose logging (`DEBUG/INFO/WARNING/ERROR`) |
| `python login.py` | One-time interactive Google login into the persistent Chrome profile (waits up to 10 min) |
| `python fill_form.py <json> [more.json]` | Re-fill the form from existing order JSON(s) |
| `python fill_form.py --all` | Re-fill every JSON in `gemini/orders/` (orders where Gemini's order was used) |
| `python fill_form.py --python` | Re-fill every JSON in `output/python_orders/` (Python's orders; the run report lists which file a run used) |
| `python fill_form.py --refresh-parties` | Open the form, read its ~1,160 party names into `config/party_list.json` (no order is filled); lets Python recognise customers offline |
| `python -m pytest -q` | Run the test suite |

**Exit codes of `main.py`:** `0` success · `1` errors and nothing usable was produced (no Gemini and no Python order) · `2` (only with `--fail-on-review`) at least one order requires manual review.

---

## 4. End-to-end flow (what `main.py` does, in order)

1. **Parse args & build settings** (`config/settings.py` + CLI overrides); create all directories.
2. **Logging** — pipeline log in `output/logs`, separate Gemini log in `gemini/logs`.
3. **Run ID** — `run_YYYYMMDD_HHMMSS_<6-char hash>`.
4. **Inbox staging** (only when `--input` is *not* given and `--no-move` is not set):
   - `_recover_stale_processing` — files left in `inbox/processing/` by a crashed run are moved back to `pending/`.
   - `_stage_pending_files` — everything in `inbox/pending/` (subfolders OK) moves to `inbox/processing/<run_id>/`.
   - If nothing is pending (and no `--include`), prints "No files in …" and exits 0.
5. **Scan** (`FileScanner`) — recursive, ignores junk/temp/lock files and ignored dirs, computes SHA-256, marks **duplicates** (same content) so they're skipped.
6. **Classify + parse** each unique file (`classify_file` → one of five parsers, see §6). Excel/PDF/Word files embedded in an `.eml`/MIME email are parsed too (`metadata.parent_file`). Failures are recorded per file and do not stop the run.
7. **Evidence extraction** (`OrderExtractor`) — turns each parsed document/message into `Snapshot`s (typed evidence with line candidates), tracked per file.
8. **Link attachments, build units** — emails are matched to the attachments they list by file name (§4b); by default **one unit per email (+ its attachments) or per remaining file**, `--combine` makes one unit for everything (§4a). Missing attachments are reported here.
9. **Per unit — Python path** — `OrderReconciler` decides the final order per GT (§7); each order then gets the SKU master-list check (§4c), `OrderValidator`, `build_order_output`, `write_order_json` (schema-validated, atomic) into `output/python_orders/`. Schema failures write `output/reports/invalid_<order_id>.json` and log an error.
10. **Gemini step** (unless `--no-gemini`) — one Gemini call per unit, several in parallel (§8). Per unit the order that is filled is decided like this (`_run_gemini_step`; "Python complete" = `_python_complete`: ≥1 order, every order written, none flagged for manual review, no missing attachment):

    | Situation | Order used | `extractor` / `verified_by` |
    |---|---|---|
    | Python complete, Gemini agrees | Python's (`output/python_orders/`) | `python` / `gemini` |
    | Python found nothing, or incomplete / flagged | Gemini's (`gemini/orders/`, SKU-checked and validated) | `gemini` |
    | Both produced an order and disagree | none: file → `failed/gemini_python_clash/` | — |
    | Gemini call fails | Python's, unverified | `python-fallback` |
    | Fast mode (`--no-verify`) and Python complete | Python's, **no Gemini call** | `python` / none |

    When Python's order is used, Gemini's JSON is not written (its raw answer stays in `gemini/raw_responses/`), so nothing is filled twice.
11. **Reports** — `output/reports/processing_report.{json,txt}` (mode, units, attachments, per-unit results, Gemini clashes), update `output/logs/processed_manifest.json` (write-only record), print a console summary.
12. **File the inputs, file by file** — a file whose unit produced an order → `inbox/processed/<YYYY-MM-DD>/<run_id>/`; otherwise → `inbox/failed/<reason>/<run_id>/` with a `<file>.error.txt` (§4a-ii). An email and its attachments always stay together. Duplicate files follow the file they duplicate.
13. **Fill the form** (unless `--no-fill`) — one browser tab per order, §9. Orders flagged for manual review are skipped unless `--fill-review`. Every order that could not be filled is logged (`errors.log`) and its source files are moved from `processed/` to `failed/<reason>/`.
14. Return the exit code.

### 4a. Batch mode: several pending files

```text
inbox/pending/  a.mhtml   b.pdf   c.xlsx
        │
        ▼  parse + Python-extract every file (fast, sequential)
   unit A      unit B      unit C          <- one independent unit per file
        │           │           │
        ▼  Gemini calls run in parallel (default 3 at once)
   orders A    orders B    orders C        <- a failed call falls back to that file's Python result only
        │
        ▼  fill forms one after another, each in its OWN Chrome tab
   Tab 1 (A)   Tab 2 (B)   Tab 3 (C)       <- every tab stays on its preview, waiting for Confirm/Cancel
```

- **Isolation:** each file has its own extraction, its own Gemini call (own `gemini/raw_responses/<run_id>_fNN.json`) and its own tab. A parse error, Gemini outage, or form failure in one file never affects the others.
- **Tabs:** one tab per order (a file with two customers → two tabs; two files → two tabs). The browser's blank start tab is re-used for the first order; every later order opens a new tab. Existing tabs are **never** re-used, so previews from an earlier run that you haven't approved yet are not overwritten when you run again.
- **Waiting for approval:** unchanged — the script clicks *Submit Order (Preview)* in each tab and stops; you press Confirm or Cancel in each tab. The Chrome window stays open. A "Form filling summary" at the end lists each tab (`WAITING for your Confirm/Cancel`, `FILLED but the preview did not open`, or `FAILED`) with its customer, GT numbers and source file; `output/form_fill/fill_log.jsonl` records source file, tab number and whether the preview opened.
- **Duplicate guard:** if two files produce orders with the *same* set of real GT numbers (orders with no GT number are never duplicates of each other), only the first is queued for the form (the second JSON is kept on disk) and the console says so. Partial GT overlap only prints a warning. If two files are really parts of one order (e.g. the email thread plus a "GT Order Created" PDF), use `--combine`.
- **Single file:** behaves exactly as before.
- **Speed:** Gemini (~2 min per file) dominates; with the default 3 workers, 3 files take about as long as 1. Raise with `--workers N` / `GT_GEMINI_WORKERS` (too many parallel calls may hit rate limits; retries and fallback models still apply). Form filling itself is sequential.

### 4a-ii. Failed files are sorted by reason

`inbox/failed/<reason>/<run_id>/` (reasons: `main.FAILURE_REASONS`). Files of one order source stay together (an email and its attachments land in the same folder). Two stages can fail a file:

1. **Filing, before the form:** `parse_error` (a corrupt / password-protected file now says so, with the real cause), `unsupported_file`, `no_order_found`, `missing_attachments` (no order and the email lists files that were not supplied), `gemini_python_clash`, and two verdicts found *before* any extraction or Gemini call: `not_an_order` (customer paperwork: ledger/customer creation, GST certificate, cancelled cheque, KYC; nothing is ordered) and `stock_transfer` (a site-to-site stock transfer / STO such as "po for palladium stock transfer"; handled outside the GT form).
2. **After the form step:** if an order could not be put into the form, the error is logged (`output/logs/errors.log`) and the file is moved from `processed/` to `failed/<reason>/<run_id>/`: `party_not_in_form` (customer not a party in the form), `gemini_unavailable` (Gemini was out of quota/overloaded and Python alone is not sure: just run again later), `needs_manual_review` (validation blocked filling; the form was never opened; the `.error.txt` names the reason, kept by the reconciler in `reconciliation.review_reasons`), `missing_information` (the form needs data the files do not contain, e.g. a delivery address: the tab is left filled so you can type it), or `form_fill_error`. The `.error.txt` says what to fix and gives the `python fill_form.py <order json>` command; the order JSON stays in `gemini/orders/`. With `--no-fill`/`--no-move` nothing is moved, the failure is only logged.

### 4b. Email attachments (Excel/PDF are read WITH the email)

Forwarded emails (`.mhtml`/`.eml`) usually carry the real order data in an Excel/PDF attachment (GT number, SKU codes, quantities, addresses). `processing/attachments.py` + `main.py` handle it:

1. **Embedded** attachments (real `.eml` / MIME parts) are saved to `output/reports/attachments/` and parsed as extra documents of the email's unit (`metadata.parent_file`).
2. **Listed** attachments (Gmail print pages show `name` + `99K` lines but the file is not inside the `.mhtml`; **a Gmail email printed to PDF lists them the same way**, read from the PDF text by `extract_attachment_refs_from_text`) are matched **by file name** against the other files in `inbox/pending/`. A match is merged into the email's unit (read together, one Gemini call, one tab) instead of becoming a separate order. Browser renames such as `Order (1).xlsx` still match.
3. Listed Excel/PDF/Word files found nowhere are **missing attachments**: a console `WARNING`, `report.attachments[]` + `run.missing_attachments`, a `NOTE:` line in the Gemini input, a validator warning on the order, and the hint in `<file>.error.txt` if the email produced no order. Listed pictures that were not supplied are ignored.
4. Pictures listed in a printed email (cheque / GST images) that are present in `pending/` are linked to the email too, so they no longer become separate orders.
5. `--combine` still puts everything into one unit.

To process e.g. the Crossword email: drop the `.mhtml` **and** its 4 attachments (`Kempscorner Order 04.11.2026.xlsx`, `Express Avenu Chennai Order 04.11.2026.xlsx`, the two `MS-26-POR-*.pdf`) into `inbox/pending/`.

### 4c. SKU master list (`masterlist_products_skus.xlsx`)

`processing/sku_catalog.py` loads the workbook (sheets `inventorymasterlist` + `VIN Dump`, ~7.4k SKUs, loaded once in a background thread) and is applied to **every order line** (Python and Gemini orders) before validation:

- A line whose SKU is already a master-list code → `verified`.
- A line with product wording (`Salzburg 55cm (Cabin) - Blk-Org`, `Nile 55cm Blk`) → mapped to the Vinculum SKU (`NMHPP0216FS`, `NMH80423CS`) → `resolved`; the validator adds a "please confirm" warning.
- Not unique / not found / code not in the list → left untouched and reported (`ambiguous`, `not_found`, `unknown_code`) with candidates; the validator raises an error so the order is flagged for manual review (form not filled unless `--fill-review`). Nothing is guessed.
- Results are stored in `order.reconciliation.sku_resolution` (visible in the order JSON).

Size rules (single bags): **44L = 20 inch = 55 cm = Small (S) → `_20`**, **76L = 24 inch = 65 cm = Medium (M) → `_24`**, **108L = 28 inch = 75 cm = Large (L) → `_28`**. Family sets: **20-24** (S+M, set of 2), **24-28** (M+L, set of 2), **S3** (20-24-28, set of 3). Conflicting sizes in one phrase (e.g. `44L 65cm`) are ambiguous. `S3` is also written `S-3`, `S 3` or "set of 3". When the wording **is** a catalogue description (`NM_Shibuya_Black_S-3` in a PO sheet) it is looked up exactly first, and two listings that differ only by a suffix (`NMHN80233CSML` and `NMHN80233CSML_REG`) resolve to the plain code. Colour abbreviations (`Blk`, `Org`, `Navy`…) are expanded; `_V` duplicate listings and spare parts (e.g. telescopic handles) never win over the real bag. The Gemini prompt (rules 10–13) tells Gemini to keep this wording in `sku` instead of inventing codes.

---

## 5. Folder / file map

```text
GT Form Filling/
├── main.py                  Entry point (orchestrates everything above)
├── login.py                 One-time Google login into the Chrome profile
├── fill_form.py             Re-fill the form from existing JSON (single file or --all)
├── run_gt.bat               One-click Windows runner
├── requirements.txt         Pinned dependencies
├── masterlist_products_skus.xlsx  SKU master list (sheets inventorymasterlist, VIN Dump, ...) — see §4c
├── README.md                Short project readme
├── PROJECT_CONTEXT.md       This file
├── .gitignore               Ignores secrets + all generated data (see below)
│
├── config/                  settings.py (paths, env overrides, tolerances, statuses, authority ranks, keywords),
│                            party_aliases.json (customer name in orders -> exact party name in the form) and
│                            party_list.json (cache of the form's ~1,160 party names, written by the form filler /
│                            `python fill_form.py --refresh-parties`; lets Python recognise customers offline)
├── processing/              Parsing, extraction, reconciliation, validation, JSON, Gemini, SKU master list,
│                            email attachments, Gemini-vs-Python cross-check, party recognition,
│                            plain-sentence orders, non-order detection
├── automation/form_filler.py  DrissionPage form automation
├── schemas/order_schema.json  JSON Schema for order output
├── tests/                   pytest suite + fixtures (sample MHTML and PDF)
│
├── inbox/                   EVERYTHING THAT COMES IN
│   ├── pending/             <- YOU drop order files here
│   ├── processing/<run_id>/ temporary, while a run is active
│   ├── processed/<date>/<run_id>/   successfully processed inputs
│   └── failed/<reason>/<run_id>/  failed inputs + <file>.error.txt, one folder per reason (see below)
│
├── gemini/                  EVERYTHING GEMINI
│   ├── .env                 API key + model config (SECRET)
│   ├── .env.example         Template for .env
│   ├── orders/              Gemini order JSON  <- this is what fills the form
│   ├── raw_responses/       Raw model answer per run (audit trail)
│   └── logs/gemini.log      Every call, retry, model used, error
│
└── output/                  EVERYTHING ELSE THAT GOES OUT
    ├── python_orders/       Python rule-based order JSON (PRIMARY: filled when complete and Gemini agrees, or when Gemini fails)
    ├── reports/             processing_report.txt/json, invalid_*.json, attachments/ from emails
    ├── logs/                pipeline.log, errors.log (ERRORS ONLY), processed_manifest.json
    ├── form_fill/           fill_log.jsonl (one line per fill) + debug/ page dumps on failure
    └── browser_profile/     Saved Google login for the form (PRIVATE)
```

`.gitignore` excludes: `gemini/.env`, `output/` (incl. `browser_profile/`), `inbox/`, `gemini/orders|raw_responses|logs`, `__pycache__`, `.pytest_cache`. Note the project is **not currently a git repository**.

---

## 6. Parsing layer (`processing/`)

| Module | Role |
|---|---|
| `file_scanner.py` | Recursive scan, ignore rules, SHA-256 dedupe → `ScannedFile` |
| `file_classifier.py` | Determines real format from magic bytes + extension → `FileKind` and parser name |
| `pdf_parser.py` | pdfplumber text/tables; PyMuPDF fallback (and optional OCR); reads the attachment names a Gmail-printed email lists |
| `document_parser.py` | `.docx/.doc`, `.txt`, `.csv` |
| `excel_parser.py` | `.xlsx/.xlsm/.xls` workbooks (openpyxl/pandas) |
| `email_parser.py` + `html_utils.py` | MHTML / EML / HTML threads: splits into individual messages (Gmail/Outlook `message` tables), extracts only real leaf tables (avoids quoted-thread wrapper tables), saves embedded attachments to `output/reports/attachments/` |
| `image_parser.py` | Image metadata; OCR via Tesseract only if enabled (`GT_OCR_ENABLED=1`). Without OCR, images are recorded as evidence errors rather than failing the run |
| `table_utils.py` | Table normalisation (header detection, cell→text) |
| `utils.py` | Money/number/percent/date parsing, GT-number regex, status normalisation, instruction detection (HOLD/REVISE/…), SKU-code heuristic (`is_sku_code`), hashing, slugging |
| `attachments.py` | Attachment names an email lists (Gmail print view: name line + size line), file-name matching with pending files, missing-attachment detection (§4b) |
| `sku_catalog.py` | Master-list loader and product-wording → Vinculum SKU resolver, size rules and families (§4c) |
| `cross_check.py` | Gemini-vs-Python clash detection (§8) |
| `text_orders.py` | Order lines written as plain sentences ("Ginza pro Blue 65 nos @3250/- per piece"); strict pattern, product stays as written (§7) |
| `parties.py` | Offline cache of the form's party names and customer recognition in email text (§7) |
| `non_orders.py` | Recognises ledger paperwork (`not_an_order`) and stock transfers (`stock_transfer`) before extraction / Gemini (§4a-ii). The verdict rests on file names and subjects only: a body that mentions "ledger requisition" or "stock transfer" in passing never makes an order paperwork |
| `text_tables.py` | Item rows printed as plain text in a purchase-order PDF -> table (§7) |
| `models.py` | Dataclasses for the extraction layer (`ExtractedDocument`, `EmailMessage`, `ExtractedTable`, `LineCandidate`, `Snapshot`, `ReconciledOrder`) and pydantic output models (`OrderLine`, `GTOrder`, `ValidationResult`, `OrderOutput`) |

Supported extensions: `.pdf .docx .doc .xlsx .xls .xlsm .html .htm .mhtml .mht .eml .txt .csv .png .jpg .jpeg .tif .tiff .bmp .webp`.

Ignored: `desktop.ini`, `thumbs.db`, `.ds_store`, files containing `~$ ~ .tmp .temp .crdownload .part .partial .lock .pyc .log`, and directories `.git .svn .hg __pycache__ .venv venv node_modules output`.

---

## 7. Python extraction & reconciliation (primary extractor)

**Evidence types** (`order_extractor.py`) — every message/document becomes a snapshot of one of:
`request`, `revised_request`, `system_gt_creation`, `allocation_record`, `available_inventory`, `instruction`.

Extraction maps table headers to fields (SKU, description, qty, MRP, CSP, discount %, value, status, GT number, order number), captures summary rows, and pulls system fields (GT number, party, delivery address, contact, delivery date) out of system-generated text.

**Authority ranking** (`config/settings.py`; higher wins on disagreement):

| Evidence | Authority |
|---|---|
| `allocation_record` | 100 |
| `system_gt_creation` | 70 |
| `revised_request` | 35 |
| `request` | 25 |
| `instruction` | 20 |
| `available_inventory` | 5 |

**Reconciliation rules** (`order_reconciler.py`):

1. The final system allocation record is authoritative for quantities, prices and statuses.
2. If no allocation record exists, system GT creation outranks the request.
3. HOLD/REVISE instructions are kept as conversation evidence but don't override a later system record.
4. Available-inventory numbers are informational only — never substituted for requested/confirmed quantities.
5. Requested SKUs missing from the final record are reported as **unfulfilled**.
6. `Value` stated by the source is used as `Total_Cost_Price`; otherwise it's computed from `CSP × (1 − Discount%)` or `Unit_Price × Quantity`.

Other behaviours: groups snapshots into orders by customer/GT overlap (union-find over GT sets), splits multi-party documents, handles pending-approval GTs, changed quantities/prices, and keeps full quantity/price history and resolved conflicts in the output `reconciliation` block for auditing. `order_id` is a stable hash of customer + GT numbers.

**Instruction keywords** (regex sets in settings): `HOLD`, `REVISE`, `CREATE`, `APPROVED`, `REJECTED`. Phrases that merely *request* approval ("reply with approved or reject", "pending approval", …) are stripped before looking for APPROVED/REJECTED. GT number pattern: `\bGT[0-9]{6,}[A-Z0-9]*\b`.

**Statuses:** `Confirmed, Allocated, Auto-approved, Pending approval, Rejected, On hold, Unknown`. Actionable = `Confirmed / Allocated / Auto-approved`; non-actionable = the rest.

**Table reading (`order_extractor.py`), hardened after the 2026-12-04 run:**

- **Column names.** `HEADER_SYNONYMS` knows the many names PO sheets use: SKU = sku/model/article/item code/product code/style no; description = sku name/item/product/particulars; quantity = qty/nos/pcs/pieces/ordered qty/transfer qty; price = rate/unit price/net rate/dealer price; value = value/amount/line value/line total.
- **Guessed columns.** If the headers give no usable mapping, the product column (cells that are SKU codes / `NM_...` names) and a quantity column (whole numbers) are inferred from the cell contents (`_infer_roles`). The result is marked `columns_inferred` and the order is **always flagged for review**: a guess is never trusted blindly. Nothing is guessed when no column looks like products.
- **Totals rows.** A row with numbers but no product (`130 | 751625`) or starting with "Total" is a totals row: it is not a line, and its numbers become the stated order total/quantity the validator checks against.
- **Header row anywhere in the first rows, quantity column named anything.** A sheet may start with a stray cell (the Kempscorner Excel has its total "21" above the column names), and the quantity column may be headed with a store name ("Kempscorner"). The header row is searched in the first 8 rows; if product and price columns are named but no quantity column, it is found from the cells (whole numbers, sparse). That guess is **confirmed, not flagged,** when the sum of the quantities equals the total stated above the header or in a totals row; otherwise the order stays flagged for review (`columns_inferred`). Price columns such as "Per Unit Billing Prices" are known.
- **Purchase-order PDFs printed as text rows** (`processing/text_tables.py`). A retailer PO (Crossword) prints `1 8904334028216 NM_1304_Paris_Orange_20_NMH130461IS 3 RS. 2250.00 45.00 3712.50` as plain lines, so pdfplumber finds no table. When no table can be analysed, such rows are read with a strict pattern (SKU taken from the end of the title, CSP, discount %, value) together with the footer line `21 Value 28289.25` as the stated totals the validator checks. Rows that do not match are ignored.
- **Several documents, no GT number = no Python opinion.** Two or more documents that each carry order lines for an order without a GT number (a PO per store plus its Excel) may be separate deliveries, and may disagree: `_split_is_ambiguous` flags such an order, it is neither primary nor held against Gemini, and Gemini decides.
- **Page breaks.** A headerless table with the same column count whose rows look like order lines continues the table before it (`merge_continuations`), so the second half is not lost.
- **No double counting.** System emails list the order once ("Order Items") and again split per warehouse ("Order Punching"). A later priced/request table whose SKUs are all already present, with no larger quantity, is a *breakdown* (`split_breakdowns`) and is not added; its exact unit prices (e.g. 1,151.28) refine the rounded main values (`refine_prices_from_breakdowns`) so totals match the system's own (₹26,737.20).
- **Key/value tables.** `Customer code`, `Party` and `Ship to` rows of system emails are read (`key_value_fields`); the customer code is stored on the GT group (`customer_code`) and typed into the form up front.
- **Sentences.** When no table gives lines, `text_orders.parse_text_order_lines` reads strict sentences (quantity + unit word `nos/pcs/sets…` + product, price after `@`/`rate`). Such an order is flagged `text_parsed` (always reviewed; Gemini still decides what is filled) and the product wording goes through the SKU master list.
- **Customer from the email text.** `processing/parties.py` matches the unit's email subject/body/file names against the cached party list (`config/party_list.json`, filled whenever the form filler reads the form, or by `python fill_form.py --refresh-parties`) plus the alias file. **Employees are never customers**: names written next to an `@nashermiles.com` address (the sender, the person who signs) are excluded (`staff_names`), because the form also lists people as parties. The recognised party is applied only when Python found no party anywhere in the unit, so it can never overwrite the party a system email states. A party is taken only when all its significant words appear (6+ letter words may carry a typo: "Luggagge" ~ "Luggage"), exactly one party fits best, and it is not made only of common words ("Bag House"). Otherwise the order has no customer yet and is left to Gemini / review. If the customer is not in the form at all (e.g. "Nexus"), nothing is guessed: add a party or an alias. **Gemini's wording is snapped too** (`snap_to_form_party`): "Rajendra Luggagge World Bangalore" becomes the form's "Rajendra Luggage World" when exactly one party of the cached list fits (names that already are a party, alias keys and unmatched names are left alone; the original is kept in `reconciliation.customer_as_written`).
- **A new request is not flagged just for having no status.** Without a real GT number, `Unknown`/`Pending approval` are ignored; only Rejected / On hold, a missing customer, unresolved conflicts or guessed data flag it.

---

## 8. Gemini extraction (secondary extractor: check + gap filler) — `processing/gemini_extractor.py`

- **Role:** Python is primary. Gemini runs for every unit by default to independently verify Python's order; it supplies the order itself only when Python found nothing usable. Switch the check off with `--no-verify` or `GT_VERIFY_WITH_GEMINI=0` (values `0/false/no/off`); then units whose Python order is complete make no Gemini call. Which units were decided how is recorded in `report.gemini` (`verify`, `units_python_primary`, `units_python_unverified`, `units_gemini_primary`, `units_failed`, `units_clashed`, `units_not_orders`, `units_python_discarded`). Units recognised as not being GT orders (`not_an_order`, `stock_transfer`) never get a Gemini call.

- **Input:** PDFs and images are sent as inline bytes (≤ 18 MB each, else text only); everything else (emails, Word, Excel) is sent as the text the Python parsers already produced (messages with sender/time/subject/body, plus tables rendered as `a | b | c`).
- **Prompt rules** (intent; the exact text is `PROMPT` in the module): the final system record is authoritative and outranks an earlier request regardless of timestamp; HOLD/REVISE are context only; available inventory ≠ order quantity; only include SKUs in the final record; Excel/PDF attachments provided are part of the order, and an email's missing attachments are noted; **if no SKU code is given, keep the product wording (collection, colour, size) in `sku`** and never invent a code — the system maps it (size equivalents 44L = 20" = 55 cm = S, 76L = 24" = 65 cm = M, 108L = 28" = 75 cm = L; families 20-24, 24-28, S3); delivery address, contact person, 10-digit number and date come from the system GT-creation message, else **from the order email itself**; **a GT number is not required** (use `N/A`, one group per delivery address); `customer` = the buying/billing party as it would appear in a party list; `unit_price` is net per unit (copied as stated even if "incl. GST"), `total_price` as stated, `discount_percent` only if stated; ambiguities go in `notes`. Rules 13-17 added after the 2026-12-04 run: with only a PO sheet attached the customer comes from the email subject/body/file name; a system email that lists the same items twice ("Order Items" and the per-warehouse "Order Punching" tables) counts every SKU once and the stated "Total: Qty" must equal the sum; a stated Vinculum customer code goes in `customer_code`; ledger/GST/cheque/KYC papers and site-to-site stock transfers return **no orders**; a catalogue name such as `NM_Shibuya_Black_S-3` is kept exactly.
- **Structured output:** Gemini must return JSON matching pydantic models `GResult → GOrder → GGT → GLine` (`response_schema`, `temperature=0`).
- **Config** (env vars, or `gemini/.env`, then project-root `.env`):

  | Variable | Default | Meaning |
  |---|---|---|
  | `GEMINI_API_KEY` / `GEMINI_API_KEY_1`, `_2`, `_3` … / `GEMINI_API_KEYS=a,b,c` (or `GOOGLE_API_KEY`) | — | At least one key. With several, the next key is used when one key's quota is reached (see *API keys* below) |
  | `GEMINI_KEY_DAILY_LIMIT` | `0` (off) | Set a key aside after N requests per model per Pacific day, before Google refuses it (free tier: 20) |
  | `GEMINI_MODEL` | `gemini-3.8-flash` | Primary model |
  | `GEMINI_FALLBACK_MODELS` | `gemini-3.7-flash,gemini-3.5-flash` | Tried in order when the primary fails |
  | `GEMINI_EFFORT` | `medium` | Thinking effort `low|medium|high` (budget tokens 2048/8192/24576 for 2.5-family models) |
  | `GEMINI_FAILURE_LIMIT` | `3` | Calls in a row without any answer after which Gemini is skipped for the rest of the run (`0` = never) |

- **API keys (several keys in `gemini/.env`):** keys are tried in the order `GEMINI_API_KEY`, `GEMINI_API_KEYS`, `GEMINI_API_KEY_1…n`, `GOOGLE_API_KEY`. For each model, best first, every key is tried before falling back to a weaker model. A `429 RESOURCE_EXHAUSTED` marks that key+model exhausted for the time Google names (`retryDelay`); this is remembered across runs in `gemini/key_state.json` (key fingerprints only, never the keys; delete the file to forget). An overload (503/504) waits once on the first key, then each other key gets a single try; a key Google rejects (expired, invalid, revoked, suspended, leaked: 400/401/403) is set aside at once, remembered in `gemini/key_state.json` for 6 hours (`GEMINI_DEAD_KEY_RECHECK_HOURS`) so the next key is the effective primary in later runs, reported once on the console (`WARNING: GEMINI_API_KEY_1 was rejected by Google ...`), then rechecked once; a different key value in `.env` is tried immediately. With `GEMINI_KEY_DAILY_LIMIT=N` a key is passed over after N answered requests per model on the Pacific day (the free-tier quota resets at midnight Pacific = about 13:30 IST). Keys are never written to logs or error texts. When every key is exhausted no network call is made and the message says so. Keys of the same Google project share one quota: use keys from different projects.
- **Per-file calls (batch mode):** `main.py` makes one call per unit (= per file by default) using a thread pool, so N files are extracted side by side instead of one big request. With a single unit the raw-response file is `<run_id>.json`; with several it is `<run_id>_f01.json`, `_f02.json`, …
- **Resilience:** 150 s request timeout; overload errors (500/503/504) retry after 5 s then 20 s, then move to the next fallback model. A **quota** error (`429 RESOURCE_EXHAUSTED`, "exceeded your current quota") is *not* retried on the same model (it will not clear in seconds): it goes straight to the next model. **Circuit breaker:** after `GEMINI_FAILURE_LIMIT` (default 3) calls in a row that got no answer at all, the remaining units of the run skip Gemini immediately ("Gemini skipped: ...") and use Python's result unverified, instead of every file burning minutes in retries (the 2026-12-04 run lost ~14 minutes this way). A missing API key does not trip it. If *every* model fails, or Gemini returns no orders/unparseable output, `GeminiUnavailable` is raised and **that file** falls back to its Python JSON for form filling (`extractor: "python-fallback"`), the error is logged and recorded in the report. Gemini problems never kill the Python result, and one file's failure does not affect the other files. **Model overload (2026-12-08):** a 503/504 means the *model* is overloaded on Google's side, not that a key is bad (all three keys failed on gemini-3.8/3.7 at once while gemini-3.5 answered). The in-place retry only happens for a quick failure (under 20 s) on the first key; a call that ran into its deadline is not repeated. A better model that is overloaded on two keys is skipped and remembered for 5 minutes in `gemini/key_state.json` (the next file/run goes straight to the next model). A call on a better model waits at most 100 s (and never past the file's budget); the weakest model always gets its own 150 s allowance after the budget, so a busy day still ends with an answer from the weaker model instead of none.
- **Audit trail:** raw response + token usage saved to `gemini/raw_responses/<run_id>.json`; all calls/retries/errors in `gemini/logs/gemini.log` (rotating, 5 MB × 5).
- **Conversion:** `to_reconciled_orders` turns Gemini output into the same `ReconciledOrder/GTOrder/OrderLine` objects as the Python path (totals computed from lines; contact number reduced to last 10 digits; `Source_Reference="gemini"`), then runs through the same SKU check, validator, output builder and schema validation. Statuses Gemini invents (e.g. `:pending`) are normalised with `status_normalize`, and a GT/delivery group without any SKU line is dropped (an email whose data is in a missing attachment therefore yields no order).
- **Observed behaviour:** a call typically takes ~1.5–2.5 minutes for one MHTML thread; the logs show occasional 503 "high demand" responses that triggered fallback to `gemini-3.5-flash`.


### Gemini-Python cross-check (`processing/cross_check.py`)

Both extractors read the same file. If **both** produced an order and they disagree on what was ordered, neither is trusted: the unit is **not filled**, no Python fallback is used, no JSON is passed on for filling, and the file(s) go to `inbox/failed/gemini_python_clash/<run>/` with the differences in `<file>.error.txt` (also printed, listed in `report.gemini.clashes` and `errors.log`, stage `gemini_python_clash`).

- Compared (after SKU mapping): per order (matched by real GT numbers, else by customer, else one-to-one) and per `(GT, SKU)` line: SKU present on both sides, quantity (tolerance 0.0001), unit price (0.05, widened to 1.0 ÷ quantity so a rounded ₹1,079 vs exact ₹1,079.28 is not a clash), line total (1.0). An order found by only one extractor is also a clash. Names, addresses, contacts and statuses are not compared.
- **No opinion = no clash:** if Python found nothing in the file (typical for plain request emails, which are not in the GT-system format), or Gemini failed (Python fallback), nothing is compared.
- **Only a Python order that adds up on its own counts as an opinion.** If Python's own line, GT, source-total or source-quantity checks fail (`_self_consistent` in `main.py`), that is Python's mistake, not a real disagreement: it is not compared against Gemini (`report.gemini.units_python_discarded`) and Gemini's order is used. In the 2026-12-04 run this wrongly sent two correct Gemini orders to `failed/`.
- Gemini order groups with no SKU lines are dropped (`to_reconciled_orders`), so an email whose real data is in a missing attachment produces no order and goes to `failed/` with the missing-attachment hint.

---

## 9. Form filling — `automation/form_filler.py`

**Target:** the *GT Sales Order Form*, a Google Apps Script web app on the `nashermiles.com` domain. URL default is hard-coded; override with `GT_FORM_URL` if the link changes. Page structure: `#sandboxFrame > #userHtmlFrame` iframes; lands on a Home page with a **General Trade (GT)** card that the script clicks.

**Browser:** DrissionPage `Chromium`, local debug port **9333** (override `GT_BROWSER_PORT`), persistent profile in `output/browser_profile` (override `GT_BROWSER_PROFILE`). First run needs Google sign-in (`login.py`); the script waits up to 900 s (`LOGIN_WAIT_SECONDS`) for the form to appear. One tab per order JSON, all in one Chrome window; the browser is **left open** so every preview can be inspected and approved. Tab choice is done by `_acquire_tab`: it re-uses only a lone blank start tab and otherwise opens a new tab, so tabs still holding an unapproved preview from an earlier run are never navigated away. `fill_orders` fills the orders one after another and a failure in one order (bad JSON, missing SKU, tab could not open) never stops the rest; each returns a `FillResult` with `tab_number`, `submitted` (preview button clicked) and `preview_open`.

**Per order JSON:**

1. Wait for the form (find the correct nested iframe; auto-accept "Leave site?" dialogs).
2. **Party:** wait for the async lists (`window.allParties`, `window.allSkuObjects`), read every party name the form knows (about 1,160; each read also refreshes the offline cache `config/party_list.json` that Python uses to recognise customers), and choose one for the order's `customer`: first an exact entry in `config/party_aliases.json` (customer name in orders -> exact form party name; keys starting with `_` are comments), else `best_party` (name similarity >= 0.6 and a clear lead over the runner-up; tolerates `Pvt Ltd`/`Private Limited` and `Kemps Corner`/`Kempscorner`). The chosen name is typed and picked in the dropdown. No match, a tie, or an alias pointing at a missing party -> the order is **not** filled and the error lists the 5 closest parties. If the list cannot be read it falls back to typing the name in the search box. `GT_PARTY_MODE=test` keeps the old behaviour (always `Test Party Name`).
3. **Shipping blocks:** one per GT / order group (a new order without a GT gets one per delivery address); clicks "Add Another Shipping Address" as needed.
4. **SKU cards:** one per order line (clicks "Add SKU Manually" as needed): SKU autocomplete pick (exact match, else contains), quantity, and distributor discount % (see below).
5. **Shipment details last** (the page asynchronously overwrites contact fields after party selection): contact person, contact number (unlock readonly pencil fields), delivery date (only if today or later; past dates keep the form's default and a note is printed), delivery address textarea.
6. **Verify quantities** — re-reads every SKU quantity from the page and re-enters any that didn't stick; prints warnings on mismatch.
7. **Missing delivery address check:** if a shipment's address box is still empty (the files give no address and the form's party default did not fill one), the filler does **not** click Preview (the form would refuse it, and the script never invents an address). It returns category `missing_information`, prints which shipment is affected and leaves the tab filled in Chrome so you can type the address and press Submit Order (Preview) yourself. The file goes to `failed/missing_information/`.
8. Click **Submit Order (Preview)** (`#previewBtn`), capturing `alert/confirm` text. If the form refuses (e.g. *Customer Code is required*) the filler reacts as described below and clicks again. It waits for `#previewModal` to be visible, then prints: *"Review the preview and press Confirm or Cancel yourself."* **The script never confirms.** A preview that never opens is a failure whose error text is the form's own message.

**Price basis (checked in the form's own script).** The form computes each line as `qty x CSP x (1 - discount%)` and labels the total *Total Value With GST*, adding no GST on top, so its CSP is GST-inclusive. A price an email states as "incl. GST" is therefore directly comparable with the form's CSP and no GST conversion is needed. If the email's price is *higher* than the form's CSP the discount is negative, which the form DOES accept (verified 2026-12-09): it is how the price is reproduced, and it is reported as a `CHECK:` line (older behaviour, before 2026-12-09: the form's own price was kept - no longer true). See the pricing paragraph below.

**What else the form can do (not automated).** Besides manual entry it has *Upload multi-address file* and *Download sample template* (many delivery addresses in one order), a per-address *Fetch* by ship-to code, *EBO* upload, *Add Transfer Price SKU* and *Add Sample / Freebie*. The `GT_Order_Template_v1 (...).xlsx` that arrives with some emails is the form's own order template. The script fills the form by hand-entering lines; it does not upload these files (it does read them, together with the email, as extra evidence).

**Things the form demands that the filler now handles by itself (seen live with Crossword).**
- *SKU pick verified:* after choosing a SKU the filler checks the form's hidden `skuCode` field and re-picks (3 tries) if the dropdown click did not register; otherwise the form later says "SKU Code is missing or invalid".
- *Customer code up front:* when the system email states the party's Vinculum customer code (`customer_code` on the GT group, read from the email's "Customer code" row), it is typed into the code box of the shipment right away if that box is empty and editable. The form then validates it in the background and answers the first Preview click with "Customer Code ... is still being checked - try again in a moment"; the filler waits and clicks Preview again (up to ~40 s), the same loop as for a code the form asked for. (A first version lacked this retry and filed two correct orders as `form_fill_error` on 2026-12-04.)
- *Customer code on demand:* some parties need a Vinculum customer code per shipment. If the preview is refused with "Customer Code is required ... (PARTY = 1004544)", the filler reads that code from the message, types it into every shipment's code box, and clicks Preview again, waiting (up to ~40 s) while the form says the code is "still being checked".
- *Ship-to confirm:* once a code is entered the form asks "Replace this Delivery Address with the Vinculum ship-to address of customer ...?". The filler answers **Cancel** so the address taken from the order email stays (one party-level code cannot tell two stores apart). All other confirms are answered OK.
- *A preview that does not open is a failure:* the form's message is returned as the error, the failure is logged, and the file is moved to `failed/form_fill_error/`.

**Discount logic.** If the JSON has `Discount_Percent`, it's typed in when it differs from what the form shows. If only `Unit_Price` exists, the script derives the discount that reproduces it: `(1 − Unit_Price / form_CSP) × 100`; if that falls outside 0–100% it prints a warning and lets the form use its own price.

**Required shipment fields and what the form can supply (2026-12-08).** The form's own validation refuses a preview when a shipment lacks `deliveryAddress`, `contact` or `number`. `_missing_shipment_fields` reads exactly those inputs (`[data-field=...]`; the read-only "Last Used Address" box is NOT the delivery address, which fooled the old check). What the order files lack is first taken from the form itself (`_fill_missing_from_form`): the party's **Last Used Address** (`#lastAddress`, filled by the form when the party is chosen) goes into an empty delivery address, then a known Vinculum customer code (from the order JSON or already typed) makes the form look up the ship-to address and phone (`vcLookupForInput`). Each such value is reported as a `CHECK:` note in the run summary and in `fill_log.jsonl` (`notes`): look at it in the preview. Only when nothing is available the tab is left filled and the files go to `failed/missing_information/`. The SKU picker (`_pick_sku`) ranks suggestions exact code > first word > prefix > contains, because `NMH2409346HS` is also the start of the set `NMH2409346HSM`. Each tab is brought to the foreground while it is filled. Gemini has a per-file time budget (`GEMINI_TIME_BUDGET_SECONDS`, default 240 s): during an outage (every model/key answering 503) the rotation stops and Python's result is used instead of waiting 7+ minutes.

**Safety nets added 2026-12-09 (after the Rajendra / Ginza Pro preview showed a cancelled order at the wrong price).** (1) *Cancelled orders:* `processing/email_signals.py` reads plain sentences of an email (never a spreadsheet, never `>` quoted history): "treating this order as cancelled", "please cancel the order", "do not process this order" ...; Gemini sets `GOrder.cancelled` (prompt rule 20) and its lines `Rejected`. Either signal files the source under `failed/cancelled_order/` and the form is not opened. (2) *Price check:* after every SKU the filler reads the form's line total back and compares it with the order (`_price_problem`, tolerance max(₹1, 0.1 %)). The form prices a line as CSP x (1 - discount %), so a net price above the CSP, a discount that did not stick or a default party discount (35 % for Rajendra, 32 % for Saravana) now stops the order before Preview: `failed/price_mismatch/`, the tab stays filled with the exact numbers in the error. (3) *Address to follow:* "Badal will share the delivery address" is stored as `reconciliation.address_pending`; the party's last used address is then NOT filled in and the order stops as `missing_information`. (4) A delivery date already in the past ("Tuesday" resolved from an old mail) keeps the form's default but now appears as a `CHECK:` line. (5) Free-text lines: quantity may be `N nos/pcs`, `qty N`, `x N`, `Nx`; price `@3250`, `at 3250`, `Rs.3250`, `₹3,250`, `3250/-`, `3250/pc`; `3.25k` / `lakh` leave the price empty; email header lines (`Subject:`, `Fwd:`), revision sentences ("make it 50 instead") are not order lines and the subject's copy of an item is dropped when the body has the fuller one. Tests: `tests/test_reading_and_safety.py`.

**Accuracy scoreboard (2026-12-09).** `accuracy/` holds real sample emails/sheets (`accuracy/samples/<case>/`, git-ignored: customer data) and `accuracy/cases.json` with the answer a person checked for each (customer, total quantity, total value, line count, cancelled / no order). `python accuracy/scoreboard.py` (or `run_accuracy.bat`) runs the real pipeline on a throw-away copy (nothing in inbox/output/gemini is touched, the form is never opened) and scores Python, Gemini and the two together; Gemini answers are cached per case (key = sample files + prompt) so a repeat costs no quota (`--refresh-gemini` asks again, `--no-gemini` is Python only, `--cases a,b` runs some). Pipeline outcomes: correct / held (the two disagree) / not automated / **silently wrong** (must stay 0; the command exits 2 otherwise). New emails: `--add NAME FILE...` writes a draft case from what the extractors found; check it against the email, then `--verify NAME`. Results are appended to `accuracy/results/history.jsonl` and the latest table is `accuracy/SCOREBOARD.md`. First result: Python 8/9 cases (97.7 % of fields), Gemini 9/9 (100 %), pipeline 9/9 correct, 0 silently wrong.

**Form pricing and SKU picking, verified live on 2026-12-09.** (1) *Each SKU card has three pencil-protected boxes* - CSP (`nmCspEdited`), Distributor Discount % (`nmMarkDiscOverride`) and Total Value (`nmTotalEdited`) - each with its own pencil inside its own `.editable-wrapper`. The old code clicked "the card's pencil", which is the CSP's, so the discount stayed locked and every typed discount was silently dropped (only discounts equal to the party default ever looked right). `_unlock(box)` now clicks the pencil next to the box. (2) The form accepts any discount, also a negative one: typing 3.125 on CSP 1600 gives exactly 1550, -6.667 on CSP 3000 gives exactly 3200. A price above the CSP is therefore entered as a negative discount and reported as one `CHECK:` line per order; nothing is held for it. (3) The CSP box fills a moment after the SKU is picked (it shows a placeholder such as 1925 first), so `_settled_csp` waits until it is above 0 and unchanged, and a mismatch triggers `_retry_discount` with the CSP the form shows by then. (4) `_price_problem` still reads the line total back after every SKU and stops the order (`failed/price_mismatch/`) when it differs from the order by more than max(1 rupee, 0.1 %). (5) SKU picking: the suggestion whose code is exactly the wanted one is clicked first (`<name> - <code>`), `<code>_REG` is accepted when the plain code is not listed (the form lists some products only as `_REG`), a `_V` listing is never preferred, and a click that did not register is repeated on the SAME suggestion (the next suggestion is tried only when the form took a different item). (6) The master-list matcher reads "S2" / "set of 2" as the product's only two-size set (Oslo S2 = 20-26) and ignores bracketed remarks such as "( Free with Stockholm S-3)". (7) A "Gemini returned no orders" answer is not an outage: a file whose email lists an attachment that was not supplied goes to `failed/missing_attachments/`, not `gemini_unavailable`. (8) *Flat-price SKUs* (the card says "Flat price (no sku_csp rate set) - no distributor discount") keep the discount box locked and ignore any typed discount; a SKU with CSP 0 has no list price at all. For both the order's price is typed into the CSP box with 0 % discount (`_price_via_csp`) and reported as a `CHECK:` line. The repair ladder is `_repair_price`: discount first (skipped on a flat-price card), then the CSP box; `_final_price_pass` reads every line back once more after the shipment details and quantities are filled, because the form resets some values late. `_enter` types through the box's own pencil and, when the value read back differs, sets it directly and fires the `input` event. (9) A spreadsheet whose header is split over two rows (`Model | Dist. Landing | Globus` above `Qty | Inv Value`) is merged by `_merge_header_rows`; `Dist. Landing` is the unit price and `Inv Value` the line value. (10) *Free / token-price items and unusual discounts.* A price at least 99 % below the form's CSP (the Sri Globus gift `NM_PackingCube_Black_S4 (Free with Stockholm S-3)` at Rs 1 against CSP ~900) is no longer entered as a 99.889 % discount: the price is typed into the CSP box with 0 % discount and the order gets a `CHECK:` line (`FREE / TOKEN-PRICE ITEM`). An explicit price of 0 (`Unit_Price` 0, never None) gets a 100 % discount and the same note; the Python reader sets 0 for a price cell saying FOC/Free/complimentary/nil, or for a `(Free with ...)` remark with no price, and Gemini rule 22 asks for 0 on free lines (null stays 'not stated'). Any other discount above 60 % gets a `CHECK:` line (`UNUSUAL DISCOUNT`); every negative discount already did. The 0-price path is covered by unit tests only, not yet verified live against the form. Read-back check of the previews against the source files: Sawanriya 24/24 lines, Saravana T Nagar 38/38, PADI 30/30, Lakeshore 16/16 (33 pcs, 2,12,967), Sri Globus GT161026A2R/A2T 4/4, Sri Globus GT271126A4R 5/5, Amicus 1/1, Sri Globus PO 21/21 (301 pcs, 12,97,305).

**Failure handling.** Any exception dumps the page HTML to `output/form_fill/debug/<name>.html`, logs the error, and returns a `FillResult(error=…)`. Every attempt appends a line to `output/form_fill/fill_log.jsonl` (`time, json, source, tab, skus_filled, preview_clicked, preview_open, error`). `main.py` then sorts failures into `party_not_in_form` / `missing_information` / `form_fill_error` (and `needs_manual_review` for orders it skipped, which never opened the form) and moves their source files to `inbox/failed/<reason>/` (§4a-ii).

**Which JSON is filled:** per unit, Python's JSON (`output/python_orders/`) when complete and verified by Gemini, else Gemini's (`gemini/orders/`), else Python's unverified if Gemini failed (§4 step 10). Orders with `requires_manual_review=true` are skipped unless `--fill-review`. `python fill_form.py <json>` fills any saved JSON later (e.g. after a party was added).

---

## 10. Output JSON

File name: `{customer}__{GTs}__{sourcetype}-{sourcename}__{order_id}.json` — written to `gemini/orders/` (Gemini) and `output/python_orders/` (Python). Validated against `schemas/order_schema.json` (required: `customer, channel, total_quantity, total_order_value, currency, gt_orders, validation`).

Top-level fields: `order_id, customer, channel ("GT"), total_quantity, total_order_value, currency ("INR"), order_status, gt_orders[], validation, source_files, reconciliation, generated_at, schema_version ("1.0.0")`.

Each `gt_orders[]` item: `gt_number, order_lines[], total_quantity, total_price, status, order_numbers, source_references, delivery_address, contact_person, contact_number, delivery_date`.

Each `order_lines[]` item: `SKU, Quantity, Unit_Price, Total_Cost_Price, Line_Status, GT_Number, SKU_Description, MRP, CSP, Discount_Percent, Source_Reference, Order_Number`.

`validation`: `quantity_verified, price_calculated, total_verified, requires_manual_review, errors[], warnings[], checks{}, source_total, computed_total`.

`reconciliation`: Python path — authority ranking, snapshots, instructions, quantity & price history, unfulfilled requested lines, resolved conflicts; Gemini path — `{extractor: "gemini", notes}`. Both paths add `sku_resolution` (per line: input wording, status `verified/resolved/ambiguous/not_found/unknown_code`, SKU, candidates) and, when an email's attachments were not supplied, `missing_attachments`.

---

## 11. Validation (`processing/order_validator.py`)

Checks run on every order (Gemini and Python alike): has lines · customer (party) identified · SKUs present · SKUs look like codes (not descriptions) · **every SKU is in the master list** (`skus_in_master_list`; wording mapped to a code is only a "please confirm" warning, ambiguous/unknown is an error) · quantities > 0 · prices present · line total ≈ qty × unit price · GT and order totals reconcile · matches the source-stated total/quantity (if one was stated; otherwise a warning that the total was calculated) · status supported · no unresolved conflicts.

**GT number is not required.** `checks.has_gt_number` is informational; when no real GT number exists the order is a *new request* (`checks.new_order_request`), for which `Unknown`/`Pending approval` status is ignored — only an explicit `Rejected`/`On hold` blocks it. Orders with a real GT number keep the original status rule (actionable = `Confirmed/Allocated/Auto-approved`). "Real" means it matches `GT[0-9]{6,}…` (`is_real_gt`); `N/A`, `Unknown` and blanks are not.

`requires_manual_review` is true if there are any errors, a blocking status, unresolved conflicts, or a reconciler hint. Warnings (not errors) are emitted for resolved quantity changes, unfulfilled requested SKUs, source-total-vs-CSP rounding differences, SKUs mapped from wording, and email attachments that were listed but not supplied.

**Tolerances** (env-overridable): `GT_AMOUNT_ABS_TOLERANCE=2.00`, `GT_AMOUNT_PCT_TOLERANCE=0.01` (1 %), `GT_QUANTITY_TOLERANCE=0.0001`.

---

## 12. Configuration reference

All defined in `config/settings.py` (paths relative to project root unless overridden).

| Env var | Default | Purpose |
|---|---|---|
| `GT_INBOX_DIR` | `inbox/` | Inbox root |
| `GT_INPUT_DIR` | `inbox/pending/` | Where new files are dropped |
| `GT_GEMINI_DIR` | `gemini/` | Gemini folder |
| `GT_OUTPUT_DIR` | `output/` | Output root |
| `GT_ORDERS_DIR` | `output/python_orders/` | Python order JSON |
| `GT_REPORTS_DIR` | `output/reports/` | Reports |
| `GT_LOGS_DIR` | `output/logs/` | Logs |
| `GT_ATTACHMENTS_DIR` | `output/reports/attachments/` | Email attachments |
| `GT_SCHEMA_PATH` | `schemas/order_schema.json` | Schema |
| `GT_OCR_ENABLED` | `0` | Enable Tesseract OCR (`1/true/yes/on`) |
| `GT_OCR_LANGUAGE` | `eng` | OCR language |
| `GT_FORM_URL` | hard-coded Apps Script URL | GT Sales Order Form URL |
| `GT_BROWSER_PROFILE` | `output/browser_profile/` | Chrome profile dir |
| `GT_BROWSER_PORT` | `9333` | Chrome remote-debugging port |
| `GT_GEMINI_WORKERS` | `3` | Parallel Gemini calls in batch mode (`--workers` overrides) |
| `GT_VERIFY_WITH_GEMINI` | `1` | `1` = Gemini always checks Python's order (safe, default); `0/false/no/off` = fast mode, units whose Python order is complete skip Gemini (`--no-verify` does the same per run) |
| `GT_MASTERLIST` | `masterlist_products_skus.xlsx` | SKU master list used to verify/map SKUs (§4c) |
| `GT_PARTY_MODE` | `match` | `match` = pick the form party matching the order's customer; `test` = always the "Test Party Name" placeholder |
| `GT_PARTY_ALIASES` | `config/party_aliases.json` | Customer-name → form-party alias file |
| `GT_PARTY_LIST` | `config/party_list.json` | Offline cache of the form's party names (written when the form is read; used by Python to recognise customers in email text) |
| `GEMINI_FAILURE_LIMIT` | `3` | Calls in a row without an answer after which Gemini is skipped for the rest of a run (§8) |
| `GEMINI_*` | see §8 | Gemini key/model/fallbacks/effort |

Constants (not env-driven): currency `INR`, channel `GT`, schema version `1.0.0`.

---

## 13. Tests (`tests/`)

Run: `python -m pytest -q`

- `test_utils.py` — money/number/percent/GT/status/hash helpers.
- `test_pdf_extraction.py`, `test_email_extraction.py` — parser-level checks on the fixtures.
- `test_end_to_end.py` — runs `main()` with `--no-fill --no-gemini --no-move` against `tests/fixtures/` and asserts:
  - 2 orders: **Sri Globus Marketing** (MHTML) and **VIP Travel (Parel)** (PDF), each schema-valid.
  - MHTML: 12 messages, 9 evidence snapshots, 2 GTs (`GT161026A2R`, `GT161026A2T`), 4 lines, total qty **561**, total value **948,750**, status `Allocated`, no manual review.
  - PDF: `GT011126A3`, 2 lines, qty **4**, value **8,448**, no manual review.
- Fixtures: `tests/fixtures/emails/GT sample (Bhavya).mhtml`, `tests/fixtures/pdf/GT Order Created - GT011126A3 - VIP Travel (Parel).pdf`.

- `test_batch.py` — batch mode: one Gemini call per file, one file's Gemini failure isolated (Python fallback only for that file), `--combine`, all-Gemini-down fallback, per-file inbox filing, form queue (duplicate/review/partial-overlap handling, one tab per order, survives a browser failure), tab selection (`_acquire_tab` never re-uses a tab that may hold a preview), and `fill_orders` continuing after a failed order. Gemini is replaced by a stand-in that runs the Python extractor; the browser by fakes.

- `test_sku_catalog.py` — master-list resolution: 44L/76L/108L, cm, inch and (S/M/L) sizes, the 20-24 / 24-28 / S3 families, abbreviated colours, ambiguity/not-found never guessed, `_V` and spare parts not winning, `apply_catalog` on orders, validator errors/warnings, and the real workbook resolving the three forwarded emails (skipped if the workbook is absent).
- `test_no_gt_orders.py` — GT number optional (placeholders are not real GTs; new requests are not flagged for missing GT/status, but still for rejected/on-hold, missing party, unmatched SKUs), no-GT orders never deduplicated; party matching (`best_party`, never guesses on ties/unknown), selection from the form's full list, `config/party_aliases.json`, `GT_PARTY_MODE=test`; failure reason folders and refiling of form-fill failures from `processed/` to `failed/`; customer-code extraction/entry; the ship-to confirm answered Cancel; odd Gemini statuses normalised.
- `test_cross_check.py` — Gemini-vs-Python clash detection (identical, tolerance, quantity/price/SKU/order-level differences, no-GT orders, difference cap), Python-has-no-opinion, empty Gemini groups dropped, and end to end: a clashing file writes no order, is not filled and gets its reason in the `.error.txt`.
- `test_attachments.py` — attachment name/size parsing from Gmail pages, name matching, merging an email with its pending attachment into one unit (even when listed first), missing-attachment reporting, embedded `.eml` Excel saved for parsing, and the hint written to `.error.txt`.

- `test_python_readiness.py` — the failures of the 2026-12-04 run, each with a test: warehouse-split tables not double counted (and their exact prices refining rounded values), page-break continuation, other column names / totals rows / guessed columns flagged, new requests not flagged for their status, sentence orders, `S-3` / exact-description / `_REG` SKU resolution, attachment names from a Gmail PDF print and linking despite browser renames, customer recognition from email text (typos, ambiguity, common words), party-list cache, ledger/stock-transfer detection (and never flagging real orders), `not_an_order` filing, Python's own mistakes not held against Gemini, Gemini quota/overload retry rules and the circuit breaker, customer code from Gemini, missing-address detection and customer-code entry in the form, corrupt PDF → `parse_error`, console prints with characters the terminal lacks, unit-price rounding tolerance in the clash check.

- `test_accuracy_scoreboard.py` — the scoreboard's scoring rules and pipeline outcomes.
- `test_reading_and_safety.py` — free-text order lines in 27 phrasings (`@`, `/-`, `Rs.`, `x 5`, `qty`, dashes, numbering, header lines, revision sentences), cancellation / address-to-follow sentences, the cancelled-order and address-pending paths of the form step, and the form price read-back.
- `test_attachment_reading.py` — the 2026-12-07 findings: header row below a stray cell and a store-named quantity column (confirmed by the stated total, flagged when it disagrees), purchase-order rows printed as text with their totals, several documents without GT = no opinion, an order mentioning a ledger requisition not filed as paperwork, employees never the customer, Gemini's customer wording snapped to the form party (aliases left alone), the "still being checked" retry.

The tests never call Gemini or the browser (315 tests at the time of writing; the Gemini SDK and Chrome are faked). `tests/conftest.py` redirects the inbox/gemini/output folders to a throw-away temp directory, so running the suite never writes into the real project folders.

---

## 14. Known gaps / things to be aware of

1. **A customer that is not a party in the form cannot be filled.** Party selection is live-tested (Harris matched). A customer with no similar party (e.g. Amicus Technology Pvt Ltd: the form's list has no Amicus) fails with the closest parties listed. Fix it by adding the party in the form, or by mapping the name in `config/party_aliases.json`; `GT_PARTY_MODE=test` uses the test party. The extracted order JSON is kept, so after fixing run `python fill_form.py gemini/orders/<file>.json`.
2. **Secret handling.** `gemini/.env` holds a live API key and `output/browser_profile/` holds a logged-in Google session. Both are git-ignored — never commit, email or share them. The project is not under git right now, so `.gitignore` is not actively protecting anything.
3. **Gemini latency/availability.** Calls take ~1.5–2.5 min and can hit 503s; a file waits through retries and fallback models before falling back to Python. In batch mode calls run in parallel (default 3), so total time ≈ the slowest file in each group of 3, but many parallel calls can trigger 429 rate limits.
4. **Related files are separate by default** — except an email and the attachments it lists, which are grouped automatically by file name (§4b). Other related files (e.g. email thread + a "GT Order Created" PDF that the email does not list) are separate orders; the duplicate-GT guard then skips the second one from the form. Use `--combine` for such files.
5. **GT number is optional.** A new order request has no GT number (`N/A`): the form creates it after the human approves the preview. The validator does not require it (`checks.has_gt_number` is informational, `checks.new_order_request` is true) and ignores `Unknown`/`Pending approval` status for such orders; `Rejected`/`On hold`, a missing party, unmatched SKUs, bad quantities/prices and unresolved conflicts still flag review. Orders with a real GT number keep the old rules. Orders without a GT are never treated as duplicates of each other; the duplicate guard only compares real GT numbers. Prices stated "incl. GST (+ delivery)" are copied as-is into `Unit_Price`; the filler derives the discount from the form's CSP, so check the preview.
6. **Master-list load time.** Reading `masterlist_products_skus.xlsx` takes ~10 s per run (done in a background thread). If the workbook is missing or unreadable, SKU mapping is skipped with a log warning and the run continues.
7. **Form dependence.** The filler relies on the form's current element IDs/classes (`#previewBtn`, `.shipment-block`, `.sku-container`, `.sku-search-input`, `input[name=skuQty|skuCsp|skuDiscount]`, etc.). A form redesign will break it; failures dump HTML to `output/form_fill/debug/`.
8. **Fixed Chrome debug port 9333.** Two concurrent runs, or a leftover Chrome using that profile/port, will conflict.
9. **Past delivery dates are not filled** (the form's default is kept and a note is printed).
10. **OCR is off by default** — image-only evidence is not read by the Python path (Gemini can still read images directly).
11. **Dependency pins** in `requirements.txt` target very recent versions (e.g. `pandas==3.0.6`, `pymupdf==2.1`); `google-genai` and `python-dotenv` are unpinned.
12. `run_gt.bat` skips reinstalling after the first success — delete `.deps_installed` after changing `requirements.txt`.
13. **Amicus runs on the test party for now.** `config/party_aliases.json` maps `Amicus Technology Pvt Ltd` → `Test Party Name` because Amicus is not a party in the form. Remove that line once the real party exists. Amicus also needs 31 delivery addresses that are in an Excel that has not been supplied.
14. **Customer code is party-level.** The code the form asks for (e.g. 1004544 for Crossword Bookstores) comes from the form's own message and is the same for every store, so the script keeps the address from the email instead of the Vinculum ship-to. Store-specific codes, if needed, are not in the order files.
15. **A price above the form's CSP is entered as a negative discount** (superseded 2026-12-09; it used to be left at the form's own price: Nile on Harris 1750 vs 1550, Amicus 2300 vs 1925). It is a `CHECK:` line: it can also mean the form's CSP is stale.
16. **Form uploads are not automated** (multi-address file, GT order template, EBO, transfer-price SKUs, freebies). Lines are entered by hand in the form.
17. `processed_manifest.json` is written every run but never read.
18. **Inline email images** (logos/signatures, ~40) are saved under `output/reports/attachments`; they could be skipped.
19. Filenames in the real `inbox/processed/` folder have lost their " - " hyphens (cause is outside the code).
20. **Customers that are not parties in the form** (e.g. "Nexus" in the 2026-12-04 PO) are extracted correctly but cannot be filled: add the party in the form or an alias in `config/party_aliases.json`, then `python fill_form.py <json>`. Python never guesses a customer; it recognises only parties in `config/party_list.json`.
21. **`config/party_list.json` is a snapshot.** It is refreshed whenever the form filler reads the form (or `python fill_form.py --refresh-parties`); a party added to the form later is only recognised by Python after the next refresh.
22. **Orders without a delivery address** (e.g. "Badal will share the address") stop before Preview with `missing_information`; the tab is left filled for you to complete.
23. **Stock transfers / ledger papers are only recognised by wording** ("stock transfer", STO sheet headers; "ledger creation", "GST certificate", "cancelled cheque", "KYC"). A transfer worded differently still reaches the extractors and Gemini and ends in `needs_manual_review` or `no_order_found`.
24. **Customer code typed up front is unverified live** (it uses the same box the form-prompted retry fills); if the form rejects it, the retry path still applies.
26. **Python reads the items of a purchase-order PDF but not its Bill-To/Ship-To block.** The customer comes from the cached party list and the delivery address from Gemini (or a person); a Python-only Crossword order would stop with `missing_information`.
27. **Crossword-style units (a PO and an Excel per store) are decided by Gemini**: Python reads every document but gives no opinion (§7), because the documents can describe separate deliveries and disagree with each other.
25. **Sentence parsing is strict by design** (quantity + `nos/pcs/sets` + product): vaguer wording ("send me 5 of the blue ones") is left to Gemini.

---

## 15. Troubleshooting cheatsheet

| Symptom | Where to look / what to do |
|---|---|
| "No files in …/inbox/pending" | Put files in `inbox\pending\` (not `inbox\` or `input\`) |
| Something failed | `output\logs\errors.log` first, then `pipeline.log`, `output\reports\processing_report.txt` |
| Input file ended up in `inbox\failed\<reason>\<run>\` | The folder name is the reason (`missing_attachments`, `gemini_python_clash`, `not_an_order`, `stock_transfer`, `no_order_found`, `parse_error`, `unsupported_file`, `party_not_in_form`, `gemini_unavailable`, `needs_manual_review`, `missing_information`, `form_fill_error`); read the sibling `<file>.error.txt` for details |
| Gemini not used / "GEMINI_API_KEY is not set" | Create `gemini\.env` from `.env.example` and add at least one key (`GEMINI_API_KEY` or `GEMINI_API_KEY_1`); check `gemini\logs\gemini.log` |
| Order skipped from the form | Console says "needs manual review"; read `validation.errors/warnings` in the JSON, then re-run with `--fill-review` if acceptable |
| Form says "did not appear" / login loop | Run `python login.py`, sign in with the Nasher Miles Google account; close stray Chrome windows using the profile (port 9333) |
| SKU "did not appear in the suggestions" | SKU code not in the form's catalogue, or the order has a description instead of a code |
| Quantity mismatch warning | The filler re-types it twice; if still wrong, check the form's own validation messages (printed as "Form message:") |
| "No party in the form clearly matches …" | The customer is not in the form's party list (error lists the 5 closest). Add the party, or map the name in `config/party_aliases.json`, then `python fill_form.py <json>` |
| "Customer Code is required …" / "still being checked" | Handled automatically (code read from the form's message, retried). If it still fails, the error text is in `failed/form_fill_error/<run>/…error.txt` |
| "PRICE MISMATCH" / `failed/price_mismatch/` | The form's line total could not be made equal to the order's price (details in the .error.txt); the tab is left filled: correct it there and press Preview |
| `failed/missing_information/` ("Delivery address is missing") | The files give no delivery address and the form had none for the party. The Chrome tab was left filled: type the address and press Submit Order (Preview), or add the address to the order JSON and run `python fill_form.py <json>` |
| `failed/stock_transfer/` or `failed/not_an_order/` | Recognised before extraction: a site-to-site stock transfer (do it as a transfer in Vinculum) or customer paperwork (ledger / GST / cheque). If it really is an order, rename/reword it or process it with `--no-move` after removing the trigger wording |
| Python did not recognise the customer | `python fill_form.py --refresh-parties` to refresh `config/party_list.json`; a customer that is not a party in the form needs the party added or an alias |
| Run is slow / "Gemini skipped: N calls in a row got no answer" | Gemini is overloaded or out of quota (see `gemini\logs\gemini.log`); the rest of the run used Python's result unverified. Check the API plan/billing, run again later, or lower `--workers` |
| Email in `failed/missing_attachments/` | The email lists Excel/PDF files that were not supplied. Put them in `inbox/pending/` with the email and run again |
| Want to re-fill without re-extracting | `python fill_form.py --all` or pass specific JSON paths |
| Crashed mid-run | Just run again — stale `inbox/processing/` files are returned to `pending/` automatically |

---

## 16. State of the working folder (observed 2026-12-04)

**2026-12-04 run and fixes.** The run of 11 files (2 GT system PDFs, 3 Gmail-printed emails, 3 Excel, 1 `.eml`, 2 JPEGs) took ~14 minutes and produced no usable order from Python (two clashes caused by Python double counting, the rest unread). Causes and fixes are described in §7-§9 and §14; a re-run of the same files (Gemini live, temp output, no form fill) now gives: 2 files recognised as `not_an_order` / `stock_transfer` without any Gemini call, Sri Globus filled from **Python and verified by Gemini**, Sawanriya's 24 lines / 28 pcs / ₹26,737.20 identical in both extractors, Nexus (130 pcs, ₹751,625, all `S-3` SKUs resolved) and Ginza from Gemini, in ~1 minute. `config/party_list.json` (1,160 parties) was cached from the live form. Nexus is not a party in the form and Ginza has no delivery address, so those two still need a human (§14 items 20, 22). The files of that run are in `inbox/failed/<reason>/run_20261204_101946_47c982/` (their order JSONs in `gemini/orders/` and `output/python_orders/`); move them back to `inbox/pending/` to process them with the current code.

**As observed after the earlier live runs, 2026-11-13:**

- `inbox/pending/` is empty; `inbox/failed/` is empty. All inputs are under `inbox/processed/2026-11-13/`: the Harris email, the Amicus email, and the Crossword email together with its 4 attachments (2 Excel + 2 PDF), plus the earlier `GT sample (Bhavya).mhtml`.
- `gemini/orders/` holds the order JSON for Harris (2 SKUs), Amicus (`NMHPP0216FS` × 31) and Crossword (17 SKUs in 2 shipments). The form has previews open in Chrome for them (Harris, Amicus on the test party, Crossword); repeated test fills left extra Crossword/Harris tabs that should be closed.
- `output/form_fill/fill_log.jsonl` is the fill history; `output/browser_profile/` is the saved Google login (untouched).
- Earlier cleanup removed the tally feature and stale outputs; a backup of the removed generated files was kept outside the project.

---

## 17. Suggested next steps

1. Add Amicus as a party in the form (or alias it to the right existing party) and remove the temporary test-party line from `config/party_aliases.json`.
2. Supply Amicus's address Excel (31 delivery addresses) and the Harris `GT_Order_Template` Excel if they carry data not in the email.
3. Review the price lines where the form kept its own price (Nile, Amicus) and decide whether the email price should win.
4. Decide whether to automate the form's multi-address / order-template upload (needs a sample file).
5. Initialise git (the `.gitignore` is already correct) and commit the code.
6. Optionally pin `google-genai` / `python-dotenv` in `requirements.txt`, and add a unit test for the form's discount derivation.
7. Re-run the 2026-12-04 files (`inbox/failed/*/run_20261204_101946_47c982/`) from `inbox/pending/` and add the party / alias for Nexus; send Ginza's delivery address.
8. Decide whether stock transfers (Palladium) should get an automated flow of their own (Transfer Price / EBO upload in the form).

---

## 18. Walkthrough: how the current system works and decides things

A plain-language walkthrough of the current behaviour, written so you can decide what to change. Function names are as of the 2026-12-04 snapshot (after the Python-readiness fixes) (lines drift as the code changes; search by function name).

### 18.1 The big picture

Drop files into `inbox/pending/`, run `python main.py`. The system works out the order, fills the GT form **up to the preview, and stops**. A human presses Confirm or Cancel. The script never clicks Confirm & Submit.

Everything is built around a **unit**: one email together with the attachments it lists, or one single file. Each unit has its own extraction, its own Gemini call and its own browser tab, so one bad unit never affects another.

### 18.2 A run, step by step (`main()` in `main.py`)

1. **Stage the files.** Everything in `pending/` moves to `inbox/processing/<run_id>/`. Leftovers of a crashed run are moved back first (`_recover_stale_processing`, `_stage_pending_files`).
2. **Scan and parse.** Files are de-duplicated by SHA-256, classified and sent to one of five parsers (PDF, Word, Excel, email, image). A file that fails to parse does not stop the run.
3. **Pair emails with attachments** (`processing/attachments.py`). The email parser (or, for a Gmail email printed to PDF, `pdf_parser`) reads the attachment names the email lists; they are matched by file name against the other files in `pending/` and merged into the email's unit. Listed but not supplied data files (xlsx/xls/csv/pdf/docx/doc) are "missing attachments".
4. **Build units** (`_build_units`). One unit per email plus its attachments, or one per other file. `--combine` makes one unit for everything.
4b. **Not an order?** `classify_non_order` recognises ledger/GST/cheque paperwork (`not_an_order`) and site-to-site stock transfers (`stock_transfer`): no order is built, Gemini is not called, the files are filed under that reason. Otherwise the customer is looked up in the cached party list: per document from its own file name first (`_document_party_hint`: a retailer sends one sheet per store, e.g. "Saravana Padi PO.xlsx" and "Saravana T Nagar PO.xlsx", and each store is its own form party), then from the email text/subject (`_unit_party_hint`). Matching has two tiers in `processing/parties.py`: `find_party_in_text` (all words of the party present) and `find_party_partial` (idf-weighted distinctive words; needs a clear unique winner, gives nothing for "Saravana" alone or when the text names two stores). Employees are never customers: `staff_names` returns full names and the words of @nashermiles.com addresses (`<ramakanth@nashermiles.com>` with no name). Gemini's customer wording is snapped to the exact form party (`snap_to_form_party`, partial tier needs 66% of the name's words), Gemini may give each delivery group its own `customer` (prompt rules 18-19) and `_split_by_python_parties` splits an order Gemini merged under one name by matching groups to Python's per-sheet orders by quantity and value; the form filler also tries the partial tier before reporting `party_not_in_form`.
5. **Python extraction (primary).** `OrderExtractor` → typed evidence (system emails and allocation PDFs, and now also PO sheets with other column names, tables over a page break, warehouse-split duplicates removed, one-line sentence orders), `OrderReconciler` → final order. Python's order only counts as an opinion if it adds up on its own (`_self_consistent`).
6. **Gemini extraction (secondary: check + gap filler)** (`_run_gemini_step`), one call per unit, 3 in parallel by default. The rules Gemini follows are the `PROMPT` text in `processing/gemini_extractor.py`.
7. **Per order:** SKU master-list check (`apply_catalog`) → validation (`OrderValidator.validate`) → schema-checked JSON write (`output/python_orders/` for Python's order; `gemini/orders/` only when Gemini's order is the one used).
8. **Cross-check** (`processing/cross_check.py: find_clashes`). If both extractors produced an order and disagree, the unit is dropped and later filed as `gemini_python_clash`.
9. **File the inputs** (`_finalize_files`) into `processed/<date>/<run>/` or `failed/<reason>/<run>/`.
10. **Fill the form** (`_fill_forms`), one browser tab per order. Orders that fail are logged and their files move from `processed/` to `failed/<reason>/` (`_refile_fill_failures`).

### 18.3 Which extractor's data is used

Python is primary, Gemini secondary (check + gap filler). "Python complete" = at least one order, all written, none flagged for review, no missing attachment (`_python_complete`).

- Python complete and Gemini agrees → **Python's order** fills the form (`extractor: python`, `verified_by: gemini`). Gemini's own JSON is not written.
- Python found nothing, or is incomplete / flagged for review, and Gemini has an order → **Gemini's order** (`extractor: gemini`, JSON in `gemini/orders/`).
- Both have an order and they disagree → nothing is used (clash → `failed/gemini_python_clash`).
- Gemini call fails → Python's order, unverified (`extractor: python-fallback`).
- Fast mode (`--no-verify` / `GT_VERIFY_WITH_GEMINI=0`): Python-complete units make no Gemini call (`extractor: python`, no `verified_by`).
- A Python order that fails its own totals checks is discarded as an opinion (`units_python_discarded`) and Gemini's order is used.
- Clash fields and tolerances: SKU, quantity (0.0001), unit price (0.05, or 1.0 ÷ quantity if larger), line total (1.0).

### 18.4 Mapping product wording to SKU codes (`processing/sku_catalog.py`)

- The master list is read once per run in a background thread (~11 s, ~7,421 SKUs).
- A real SKU code in the text is accepted as is; an exact catalogue description (`NM_Shibuya_Black_S-3`) is looked up first, and `_REG`-style twins resolve to the plain code.
- Otherwise the size is detected (`detect_size`): 44L / 55 cm / 20" → Small (`_20`); 76L / 65 cm / 24" → Medium (`_24`); 108L / 75 cm / 28" → Large (`_28`). Sets use the families 20-24, 24-28 and S3.
- The remaining words (collection, colour) are matched against the catalogue (`Blk` → black etc.); spare parts and `_V` duplicates are ignored.
- Exactly one fit → mapped. Several fits or none → the line is flagged `ambiguous` / `not_found`. **Nothing is guessed.**
- Tables to edit: `COLOUR_ALIASES`, `NOISE_WORDS` and the size maps at the top of the file.

### 18.5 Validation (what blocks filling)

Blocking: no customer, SKU not in the master list, quantity ≤ 0, missing price, totals that do not add up, unresolved conflicts, an explicit `Rejected` / `On hold`. A GT number is not required; for orders without one, `Unknown` and `Pending approval` are ignored (also in the reconciler's review hint). Orders built from guessed columns or parsed sentences are always flagged for review. Tolerances are in `config/settings.py`.

### 18.6 Failure folders

`inbox/failed/<reason>/<run_id>/` holds the files plus an `.error.txt`. Reasons come from `FAILURE_REASONS` in `main.py`: `missing_attachments`, `gemini_python_clash`, `not_an_order`, `stock_transfer`, `no_order_found`, `parse_error`, `unsupported_file`, `party_not_in_form`, `gemini_unavailable`, `needs_manual_review`, `missing_information`, `form_fill_error`. Files of one unit always stay together.

### 18.7 The form filler (`automation/form_filler.py`, `_fill_in_tab`)

1. Open Chrome on port 9333 with the saved Google login; a tab is reused only if it is blank (`_acquire_tab`).
2. **Party**: alias from `config/party_aliases.json`, else `best_party` (score ≥ 0.6 with a clear lead over the runner-up) against the form's own ~1,160 names. No clear match → error listing the 5 closest. `GT_PARTY_MODE=test` forces "Test Party Name".
3. **Shipping blocks**: one per GT or delivery address.
4. **SKU cards** (`_fill_sku`): pick the SKU, verify via the hidden `skuCode` field (3 tries), enter the quantity, derive the discount so that CSP × (1 − d) equals the email price.
5. **Contact, delivery date, address and customer code** are entered last because the form overwrites them after the party is chosen.
6. **Verify quantities.** If a shipment still has no delivery address the filler stops (`missing_information`) and leaves the tab for you; otherwise click **Submit Order (Preview)**.
7. If the form refuses with "Customer Code is required (… = 1004544)", the code is read from the message, typed into each shipment's customer-code input, the filler waits while the form checks it, and clicks again. The `window.confirm` "Replace this Delivery Address" is answered Cancel so the email's address stays. A preview that does not open is reported as an error.
8. Price: the form's price includes GST; final = qty × CSP × (1 − discount). If the email price is above the form's CSP the form keeps its own price and a warning is printed.

### 18.8 If you want to change X, edit Y

| You want to… | Edit |
|---|---|
| Change what Gemini extracts or how it behaves | `PROMPT` and the schema classes `GLine` / `GGT` / `GOrder` in `processing/gemini_extractor.py` |
| Change Gemini model / effort | `gemini/.env` (`GEMINI_MODEL`, `GEMINI_FALLBACK_MODELS`, `GEMINI_EFFORT`) |
| Add column names a PO sheet may use | `HEADER_SYNONYMS` in `processing/order_extractor.py` |
| Change how one-line orders are read | `processing/text_orders.py` (`_UNIT`, `_QTY`, `_PRICE`) |
| Change when a customer is recognised from email text / file names | `processing/parties.py` (`find_party_in_text`, `find_party_partial`, `_GENERIC`, `_OFFICE_WORDS`, `staff_names`) and `config/party_list.json` |
| Change what is treated as ledger paperwork / stock transfer | `processing/non_orders.py` (`_LEDGER`, `_STOCK_TRANSFER`) |
| Change how many Gemini failures stop the run's Gemini calls | `GEMINI_FAILURE_LIMIT` env var / `FAILURE_LIMIT` in `processing/gemini_extractor.py` |
| Turn the Gemini check off/on (fast vs safe) | `GT_VERIFY_WITH_GEMINI` env var or `--no-verify`; default read in `_verify_default` in `main.py` |
| Change when Python's order counts as "complete" | `_python_complete` in `main.py` |
| Change which order is used per unit (Python / Gemini / fallback) | `_run_gemini_step` in `main.py` (section "2. Decide per unit") |
| Map a customer name to a form party | `config/party_aliases.json` (no code) |
| Make party matching stricter or looser | `PARTY_MIN_SCORE` in `automation/form_filler.py` |
| Use the test party for everything | env var `GT_PARTY_MODE=test` |
| Add colour abbreviations or size rules | top of `processing/sku_catalog.py` |
| Change what counts as a clash | `processing/cross_check.py` (tolerances and compared fields) |
| Change what blocks filling | `processing/order_validator.py` |
| Add or rename a failure folder | `FAILURE_REASONS` and the logic in `_finalize_files` / `_fill_forms` in `main.py` |
| Change which attachment types count | `DATA_EXTENSIONS` in `processing/attachments.py` |
| Change the form steps | `_fill_in_tab` and helpers in `automation/form_filler.py` |
| Change output fields | `processing/models.py` and `schemas/order_schema.json` together |

### 18.9 Things to keep in mind when changing it

- Keep the tests green (140). `tests/conftest.py` redirects every folder to a temp directory, so they never touch real data.
- The form filler depends on the form's page structure; when the form changes, `_fill_in_tab` is where it breaks and an HTML dump lands in `output/form_fill/debug/`.
- Python only understands system-format emails, so for plain request emails Gemini's order is the one used and the clash check cannot fire (nothing independent checks it). Python-primary mainly pays off for system-format inputs.
- In fast mode nothing independent checks a Python-complete order; the default (verify on) keeps that safety net.
- Amicus is aliased to the test party; remove that alias line when the real party exists.
