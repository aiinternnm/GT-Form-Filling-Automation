# GT Order Automation - Phase 1

Document-intelligence pipeline that turns mixed order evidence (PDFs, Word,
Excel, HTML/MHTML/EML email threads and images) into one schema-validated JSON
file per customer order, then fills the GT Sales Order Form with it (DrissionPage).
Each customer order contains a separate `GTOrder` object for every GT number
(or one group per delivery address when the order has no GT number yet).

The script stops at **Submit Order (Preview)**. A human reviews each preview and
presses Confirm or Cancel; the script never clicks Confirm & Submit.

## Folder structure (where everything is)

```text
inbox/                      EVERYTHING THAT COMES IN
  pending/                  <- YOU drop order files here (PDF, Word, Excel, mhtml/eml/html, images)
  processing/<run_id>/      temporary: files being processed right now
  processed/<date>/<run_id>/  files that were processed successfully
  failed/<reason>/<run_id>/ files that failed, sorted by WHY, each with a <file>.error.txt:
                              missing_attachments  the email lists Excel/PDF files that were not supplied
                              gemini_python_clash  Gemini and Python disagree about the order
                              not_an_order         customer paperwork (ledger, GST certificate, cheque): nothing ordered
                              stock_transfer       a site-to-site stock transfer (STO), not a customer GT order
                              no_order_found       nothing usable could be extracted
                              parse_error / unsupported_file   (a corrupt file now says so)
                              party_not_in_form    order extracted, customer is not a party in the GT form
                              needs_manual_review  validation blocks filling the form
                              missing_information  the form needs data the files lack (e.g. delivery address)
                              form_fill_error      the form could not be filled for another reason

gemini/                     EVERYTHING GEMINI (secondary extractor: check + gap filler)
  .env                      API key + model settings (SECRET - never share)
  orders/                   Gemini order JSON, only for files where Python found nothing usable
  raw_responses/            raw model answer per run (audit trail)
  logs/gemini.log           every Gemini call, retry, model used, error

output/                     EVERYTHING ELSE THAT GOES OUT
  python_orders/            Python rule-based order JSON (PRIMARY: fills the form when complete and Gemini agrees)
  reports/                  processing_report.txt/json (+ attachments from emails)
  logs/pipeline.log         full pipeline log
  logs/errors.log           ERRORS ONLY - look here first when something goes wrong
  logs/processed_manifest.json  files/orders seen so far
  form_fill/                fill_log.jsonl (one line per form fill) + debug page dumps
  browser_profile/          saved Google login for the form (private)

config/ processing/ automation/ schemas/ tests/     code (tests/fixtures = sample files)
config/party_aliases.json                           customer name -> exact party name in the GT form
config/party_list.json                              cached party names of the form (Python recognises customers with it)
masterlist_products_skus.xlsx                       SKU master list used to map product wording to SKU codes
main.py   login.py   fill_form.py                   entry points
```

## Workflow

1. Drop files in `inbox/pending/` (subfolders are fine).
2. Run `python main.py`.
3. The run moves every pending file to `inbox/processing/<run_id>/` (a crashed run's
   leftovers are put back into pending automatically), then:
   - Python parses the files and extracts orders (**primary**).
   - Every SKU is checked against the master list; the order is validated.
   - Gemini reads the same files and extracts orders too (**secondary**). By default it runs
     for every file as a check (`GT_VERIFY_WITH_GEMINI=1`).
   - If Python's order is complete and Gemini agrees, **Python's order is used**
     (`extractor: python`, `verified_by: gemini`).
   - If Python found nothing usable (typical for plain request emails) or its order is
     incomplete / flagged for review, **Gemini's order is used**.
   - If both found an order but **disagree** (SKUs, quantities or prices), the file is
     **not used**: it goes to `inbox/failed/gemini_python_clash/` and the differences are
     written into its `.error.txt`.
   - If the Gemini call fails, Python's order is used unverified (`python-fallback`).
   - Fast mode (`--no-verify` or `GT_VERIFY_WITH_GEMINI=0`): files whose Python order is
     complete skip Gemini entirely (`extractor: python`, unverified).
4. Files are filed into `inbox/processed/` or `inbox/failed/<reason>/`. If the form
   then cannot be filled for an order (e.g. its customer is not a party in the form),
   the problem is logged in `output/logs/errors.log` and that file is moved from
   `processed/` to `failed/<reason>/` with the reason in its `.error.txt`.
5. For each order the form filler opens the GT Sales Order Form, fills it from the
   chosen JSON (the report lists which file each run used; re-fill later with
   `fill_form.py --python` / `--all`) and clicks
   **Submit Order (Preview)**. A human then reviews the preview and presses
   **Confirm** or **Cancel** - the script never clicks Confirm & Submit.

**Several pending files (batch mode):** each file is processed independently - its own
extraction, its own Gemini call (several run in parallel) and its own Chrome tab. Every tab
is left on its preview waiting for you to press Confirm or Cancel; a summary at the end lists
each tab. A failure in one file never affects the others, and tabs left open from an earlier
run are never overwritten. If two files are parts of ONE order, run `python main.py --combine`.
Tune parallelism with `--workers N` (or `GT_GEMINI_WORKERS`). See `PROJECT_CONTEXT.md` §4a.

**Emails with attachments:** if an email (`.mhtml`/`.eml`) lists Excel/PDF attachments, drop those
files in `inbox/pending/` next to it - they are matched by file name and read **together with the
email** (one order source, one tab). Attachments listed but not supplied are reported as warnings.
See `PROJECT_CONTEXT.md` §4b.

**SKU master list:** every order line is checked against `masterlist_products_skus.xlsx`.
Product wording such as "Salzburg 44L Cabin Bags (Black & Orange)" is mapped to the Vinculum SKU
(44L = 20 inch = 55 cm = Small, 76L = 24 inch = 65 cm = Medium, 108L = 28 inch = 75 cm = Large;
families 20-24, 24-28 and S3). Anything ambiguous is flagged for review, never guessed.
See `PROJECT_CONTEXT.md` §4c.

**GT number is optional.** A new order has no GT number; the form creates it after you approve the
preview. What the pipeline needs is the party name, SKU, quantity, price and product name. The party
is picked from the form's own party list by matching the order's customer name (tolerates
"Pvt Ltd" / "Private Limited"). If a name differs a lot, add it to `config/party_aliases.json`.
A customer that is not a party in the form cannot be filled: it is logged and the file goes to
`inbox/failed/party_not_in_form/`. `GT_PARTY_MODE=test` makes every order use the "Test Party Name"
placeholder (Amicus is mapped to it temporarily in the alias file).

**What the form filler handles by itself:** it checks that each SKU was really accepted and
re-picks if not; when the form demands a Customer Code (e.g. Crossword) it reads the code from the
form's message, enters it and retries; it keeps the delivery address taken from the email instead
of the Vinculum ship-to; a preview that does not open is reported as a failure with the form's own
message. Prices: the form's price (CSP) is GST-inclusive; the email's net price is entered as the discount that
reproduces it (a price above the CSP becomes a negative discount, a free / token-price item is typed as the CSP)
and every line total is read back from the form before Preview. Unusual lines are listed as CHECK lines.
See GT_Order_Automation_Guide.pdf (Part 9).

**Failures are sorted:** every failed file lands in `inbox/failed/<reason>/<run_id>/` with a
`.error.txt` saying what to fix, and the problem is logged in `output/logs/errors.log`.

Other commands: `python login.py` (one-time Google login), `python fill_form.py
<json> | --all | --python` (re-fill existing JSON), `python main.py --no-fill` (extract only),
`--no-gemini` (Python only, no check), `--no-verify` (fast: skip the Gemini check when Python's
order is complete), `--no-move` (leave files where they are).

## Features

- Recursively scans `inbox/pending/`, classifies files by extension and content, and
  skips duplicates using SHA-256 hashes.
- Parses PDF text/tables (pdfplumber + PyMuPDF fallback), Word documents,
  Excel workbooks, HTML/MHTML/EML email threads, and images.
- Splits MHTML threads into individual messages and extracts only real leaf
  tables, avoiding quoted-thread wrapper tables.
- Builds an evidence snapshot for every message/document:
  `request`, `revised_request`, `system_gt_creation`, `allocation_record`,
  `available_inventory`, or `instruction`.
- Reconciles evidence by authority, chronology and conversation context. The
  final system allocation record always outranks earlier requests and
  GT-creation emails; the newest timestamp alone is never used.
- Handles HOLD/REVISE instructions, pending-approval GTs, changed quantities,
  changed prices, and requested SKUs that are absent from the final record.
- Preserves complete quantity/price history and resolved conflicts in the
  output for auditing.
- Validates the result (quantities, prices, totals, status, conflicts) and
  writes JSON validated against `schemas/order_schema.json`.
- Reads an email together with its Excel/PDF attachments (matched by file name) and reports
  attachments that were listed but not supplied.
- Maps product wording to Vinculum SKU codes from the master list (never guesses).
- Cross-checks Gemini against Python; a disagreement sends the file to `failed/` (a Python order that does not add up on its own is not counted as an opinion).
- Python reads system emails, retailer purchase-order PDFs printed as text rows, PO sheets whose header is not on the first row or whose quantity column is headed with a store name, PO sheets with other column names (Model / Qty / Rate / Value), tables over a page break and one-line orders ("Ginza pro Blue 65 nos @3250"), without double counting the per-warehouse tables; it recognises the customer in the email text from the cached party list (`python fill_form.py --refresh-parties`).
- Ledger paperwork and stock transfers are recognised up front (`not_an_order`, `stock_transfer`): no Gemini call is spent on them.
- Gemini quota/overload no longer stalls a run: quota errors are not retried on the same model and, after 3 calls in a row without an answer, the rest of the run skips Gemini.
- A shipment without a delivery address is not sent to the form: the tab is left filled for you to complete (`missing_information`).
- Fills the GT Sales Order Form up to its preview, one Chrome tab per order.
- Produces processing reports, logs and a processed-file manifest.

## Requirements

Python 3.11+ (developed against Python 3.14).

```powershell
python -m pip install -r requirements.txt
```

OCR is optional and disabled by default. If Tesseract is installed and on
`PATH`, enable it with `GT_OCR_ENABLED=1`. Without OCR, image files are still
ingested and recorded as evidence errors rather than failing the run.

## Usage

See "Workflow" above. Useful options: `--no-fill`, `--no-gemini`, `--no-verify`, `--no-move`,
`--include "C:\\path\\extra.pdf"`, `--no-ocr`, `--log-level DEBUG`,
`--fail-on-review`, `--fill-review` (also fill orders flagged for manual review).

## Output

Each order is written as `{customer}__{GTs}__{sourcetype}-{sourcename}__{order_id}.json` to
`gemini/orders/` (Gemini) and `output/python_orders/` (Python).
Important fields:

- `order_id`, `customer`, `channel`, `total_quantity`, `total_order_value`,
  `order_status`
- `gt_orders[]`: one object per GT number, each with `order_lines[]`
  (`SKU`, `Quantity`, `Unit_Price`, `Total_Cost_Price`, `Line_Status`,
  `GT_Number`, `SKU_Description`, `MRP`, `CSP`, `Discount_Percent`,
  `Source_Reference`, `Order_Number`) and GT totals
- `validation`: verification flags, errors, warnings and checks
- `reconciliation`: authority ranking, snapshots, instructions, quantity and
  price history, unfulfilled requested lines and resolved conflicts
- `source_files`, `generated_at`, `schema_version`

Reports go to `output/reports/`, logs to `output/logs/` (and `gemini/logs/`).

## Reconciliation rules

1. The final system allocation record is authoritative for quantities, prices
   and statuses.
2. If no allocation record exists, system GT creation outranks the request.
3. HOLD/REVISE instructions are kept as conversation evidence but do not
   override a later system record.
4. Available-inventory numbers are informational and never substitute for
   requested or confirmed quantities.
5. Requested SKUs missing from the final record are reported as unfulfilled.
6. `Value` stated by the source is used as `Total_Cost_Price`; otherwise it is
   calculated from `CSP x (1 - Discount%)` or `Unit_Price x Quantity`.

## Tests

```powershell
python -m pytest -q
```

315 tests; they use a temporary folder and never touch Gemini, the browser or your real inbox.

The end-to-end tests use the samples in `tests/fixtures/` (with `--no-gemini --no-move --no-fill`) and assert:

- MHTML: 12 messages, 9 evidence snapshots, 2 GTs, 4 lines, total quantity 561,
  total value 948750, no manual review.
- PDF: GT011126A3, 2 lines, quantity 4, value 8448, no manual review.

## Scope

In scope: file ingestion, parsing, evidence extraction, reconciliation,
validation, SKU master-list mapping, JSON generation, reporting, and filling the
form up to its preview.

Out of scope: confirming/submitting the order, web UI, database, LMS/e-commerce
integration, and live email fetching.

Full technical notes: `PROJECT_CONTEXT.md`.
#   G T - F o r m - F i l l i n g - A u t o m a t i o n 
 
 #   G T - F o r m - F i l l i n g - A u t o m a t i o n 
 
 