"""Fill the GT Sales Order Form from order JSON files that already exist.

    python fill_form.py gemini/orders/some_order.json [more.json ...]
    python fill_form.py --all            # every JSON in gemini/orders/ (orders Gemini produced)
    python fill_form.py --python         # every JSON in output/python_orders/ (Python's orders)
    python fill_form.py --refresh-parties  # read the form's party list into config/party_list.json

Python is the primary extractor, so most orders used by `python main.py` live in
output/python_orders/; gemini/orders/ holds the orders used when Python found nothing
usable. The run report (output/reports/processing_report.json -> units[].orders_filled_from)
lists exactly which file a run used. Do not use --all and --python together on the same
run's files, or the same order is filled twice.

The preview window is left open; you press Confirm or Cancel yourself.
(`python main.py` does this automatically for newly processed orders.)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from automation.form_filler import fill_orders
from config.settings import GEMINI_ORDERS_DIR, PYTHON_ORDERS_DIR


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, help="order JSON file(s)")
    parser.add_argument("--all", action="store_true", help="fill every JSON in gemini/orders/")
    parser.add_argument("--python", action="store_true", help="fill every JSON in output/python_orders/")
    parser.add_argument(
        "--refresh-parties",
        action="store_true",
        help="only read the form's party list into config/party_list.json (lets Python recognise customers)",
    )
    args = parser.parse_args()

    if args.refresh_parties:
        from automation.form_filler import refresh_party_list

        count = refresh_party_list()
        print(f"Cached {count} party name(s) in config/party_list.json")
        return 0 if count else 1

    paths = list(args.files)
    if args.all:
        paths += sorted(GEMINI_ORDERS_DIR.glob("*.json"))
    if args.python:
        paths += sorted(PYTHON_ORDERS_DIR.glob("*.json"))
    if not paths:
        parser.print_help()
        return 1

    failed = 0
    for result in fill_orders(paths):
        status = "OK    " if not result.error else "FAILED"
        print(f"{status} {Path(result.json_file).name} ({result.skus_filled} SKUs)"
              + (f" - {result.error}" if result.error else ""))
        failed += bool(result.error)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
